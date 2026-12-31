"""Kernel-isolated Python stdio verification with an external oracle."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import platform
import signal
import stat
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from .spec import MAX_CASE_BYTES, Refused, canonical, digest, preparation_output, remaining

BWRAP = "/usr/bin/bwrap"
PRLIMIT = "/usr/bin/prlimit"
PYTHON = "/usr/bin/python3"
HOST_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}
CASE_SECONDS = 5
PROCESS_BYTES = 256 * 1024 * 1024
OUTPUT_BYTES = 2 * MAX_CASE_BYTES
RUNNER = (
    "import pathlib,runpy,sys;"
    "leaf=sys.argv[1];sys.argv=[leaf];"
    "sys.path[:0]=[str(pathlib.Path(leaf).parent),'/candidate'];"
    "runpy.run_path(leaf,run_name='__main__')"
)
# Linux x86_64 numbers. Deny networking, process/thread creation, namespace
# changes, tracing and io_uring. Reject alternate syscall ABIs.
BLOCK_SYSCALLS = (41, 53, 56, 57, 58, 101, 272, 308, 425, 435)
AUDIT_ARCH_X86_64 = 0xC000003E
SECCOMP_KILL_PROCESS = 0x80000000
SECCOMP_ERRNO = 0x00050000
SECCOMP_ALLOW = 0x7FFF0000


class VerifierUnavailable(Refused):
    """The configured kernel boundary or verifier could not run."""


def _time_left(deadline, cancel, message):
    left = remaining(deadline, cancel, operation="verifier")
    if left <= 0:
        raise VerifierUnavailable(message)
    return left


def _seccomp() -> bytes:
    # struct sock_filter: opcode, jump-if-true, jump-if-false, operand.
    insns = [
        (0x20, 0, 0, 4),
        (0x15, 1, 0, AUDIT_ARCH_X86_64),
        (0x06, 0, 0, SECCOMP_KILL_PROCESS),
        (0x20, 0, 0, 0),
        (0x35, 0, 1, 0x40000000),
        (0x06, 0, 0, SECCOMP_KILL_PROCESS),
    ]
    for syscall in BLOCK_SYSCALLS:
        insns.extend([(0x15, 0, 1, syscall), (0x06, 0, 0, SECCOMP_ERRNO | errno.EPERM)])
    insns.append((0x06, 0, 0, SECCOMP_ALLOW))
    return b"".join(struct.pack("=HBBI", *insn) for insn in insns)


def mount_identity(paths, deadline, cancel) -> str:
    """Fingerprint trusted system mounts, including in-place package changes."""
    checksum = hashlib.sha256()
    message = "verifier deadline exceeded during mount inspection"
    try:
        for original in paths:
            root = Path(original).resolve(strict=True)
            checksum.update(canonical([str(original), str(root)]) + b"\n")
            pending = [root]
            while pending:
                _time_left(deadline, cancel, message)
                path = pending.pop()
                info = path.lstat()
                link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
                checksum.update(canonical([
                    path.relative_to(root).as_posix(), info.st_mode, info.st_dev, info.st_ino,
                    info.st_size, info.st_mtime_ns, info.st_ctime_ns, link,
                ]) + b"\n")
                if stat.S_ISDIR(info.st_mode):
                    pending.extend(sorted(path.iterdir(), reverse=True))
    except OSError as exc:
        raise VerifierUnavailable("could not inspect the verifier mounts") from exc
    _time_left(deadline, cancel, message)
    return checksum.hexdigest()


class Sandbox:
    """No host fallback and no candidate process sharing the trusted oracle."""

    def __init__(self, scratch: Path, *, deadline=None, cancel=None):
        _time_left(deadline, cancel, "verifier preparation deadline exceeded")
        if platform.system() != "Linux" or platform.machine() != "x86_64" or os.getuid() == 0:
            raise VerifierUnavailable("requires unprivileged x86_64 Linux")
        if not all(os.access(path, os.X_OK) for path in (BWRAP, PRLIMIT, PYTHON)):
            raise VerifierUnavailable("requires system Bubblewrap, prlimit and Python 3")
        try:
            version = preparation_output(
                [PYTHON, "-IS", "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
                env=HOST_ENV, deadline=deadline, cancel=cancel, timeout=CASE_SECONDS, operation="verifier",
            ).decode("ascii").strip()
        except subprocess.TimeoutExpired as exc:
            _time_left(deadline, cancel, "verifier preparation deadline exceeded")
            raise VerifierUnavailable("unable to inspect verifier Python") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise VerifierUnavailable("unable to inspect verifier Python") from exc
        self.stdlib = f"/usr/lib/python{version}"
        self.scratch = scratch
        if not all(Path(path).is_dir() for path in self.library_mounts):
            raise VerifierUnavailable("unsupported Python system library layout")
        _time_left(deadline, cancel, "verifier preparation deadline exceeded")

    @property
    def library_mounts(self):
        return self.stdlib, "/usr/lib/x86_64-linux-gnu", "/lib64"

    def _command(self, tree, policy, status, code, args):
        return [
            PRLIMIT, "--cpu=2:3", f"--as={PROCESS_BYTES}:{PROCESS_BYTES}",
            f"--fsize={OUTPUT_BYTES}:{OUTPUT_BYTES}", "--nofile=64:64", "--core=0:0", "--",
            BWRAP, "--unshare-all", "--unshare-user", "--unshare-pid", "--unshare-net",
            "--disable-userns", "--die-with-parent", "--new-session", "--as-pid-1", "--cap-drop", "ALL",
            "--clearenv", "--setenv", "LC_ALL", "C.UTF-8",
            "--setenv", "HOME", "/nonexistent", "--setenv", "PATH", "",
            "--ro-bind", PYTHON, PYTHON,
            *(argument for mount in self.library_mounts for argument in ("--ro-bind", mount, mount)),
            "--symlink", "usr/lib", "/lib",
            "--dev", "/dev", "--dir", "/tmp", "--ro-bind", str(tree), "/candidate",
            "--chdir", "/candidate", "--remount-ro", "/",
            "--seccomp", str(policy), "--json-status-fd", str(status),
            PYTHON, "-IBS", "-c", code, *args,
        ]

    def _run(self, tree, code, args, stdin, deadline, cancel):
        until = min(deadline, time.monotonic() + CASE_SECONDS)
        _time_left(until, cancel, "verifier deadline exceeded before execution")
        try:
            with (
                tempfile.TemporaryFile(dir=self.scratch) as input_file,
                tempfile.TemporaryFile(dir=self.scratch) as output,
                tempfile.TemporaryFile(dir=self.scratch) as policy,
                tempfile.TemporaryFile(dir=self.scratch) as status,
            ):
                input_file.write(stdin)
                input_file.seek(0)
                policy.write(_seccomp())
                policy.seek(0)
                _time_left(until, cancel, "verifier deadline exceeded before execution")
                proc = subprocess.Popen(
                    self._command(tree, policy.fileno(), status.fileno(), code, args),
                    env=HOST_ENV, stdin=input_file, stdout=output, stderr=subprocess.DEVNULL,
                    pass_fds=(policy.fileno(), status.fileno()), start_new_session=True,
                )
                try:
                    while proc.poll() is None:
                        left = _time_left(until, cancel, "verifier wall time exceeded")
                        time.sleep(min(0.015, left))
                finally:
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait(timeout=2)
                _time_left(until, cancel, "verifier wall time exceeded")
                status.seek(0)
                records = [json.loads(line) for line in status.read(4096).splitlines()]
                if (len(records) != 2 or "net-namespace" not in records[0]
                        or "pid-namespace" not in records[0] or "exit-code" not in records[1]):
                    raise VerifierUnavailable("Bubblewrap did not attest sandbox and child exit")
                for name in ("net", "pid"):
                    if records[0][f"{name}-namespace"] == os.stat(f"/proc/self/ns/{name}").st_ino:
                        raise VerifierUnavailable("required sandbox namespace was not isolated")
                code = records[1]["exit-code"]
                if type(code) is not int or code != proc.returncode or not 0 <= code < 128:
                    raise VerifierUnavailable("sandboxed process terminated by a resource limit or signal")
                output.seek(0)
                raw = output.read(OUTPUT_BYTES + 1)
                if len(raw) >= OUTPUT_BYTES:
                    raise VerifierUnavailable("verifier produced excessive output")
                _time_left(until, cancel, "verifier wall time exceeded")
                return code, raw
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise VerifierUnavailable("sandbox setup or attestation failed") from exc

    def probe(self, *, deadline=None, cancel=None):
        code = """import os, socket
from pathlib import Path
assert not Path('/home').exists()
assert not Path('/proc').exists()
for p in ('/tmp/write', '/candidate/write'):
    try:
        with open(p, 'w'):
            pass
    except OSError:
        continue
    raise SystemExit(3)
for denied in (socket.socket, os.fork):
    try:
        denied()
    except PermissionError:
        continue
    raise SystemExit(4)
print('sandbox-ready')
"""
        if deadline is None:
            deadline = time.monotonic() + CASE_SECONDS
        _time_left(deadline, cancel, "verifier deadline exceeded before probe")
        with tempfile.TemporaryDirectory(dir=self.scratch) as blank:
            status, raw = self._run(Path(blank), code, [], b"", deadline, cancel)
        _time_left(deadline, cancel, "verifier deadline exceeded during probe")
        if status or raw != b"sandbox-ready\n":
            raise VerifierUnavailable("sandbox negative controls failed")

    def environment_identity(self, deadline, cancel):
        return mount_identity(self.library_mounts, deadline, cancel)

    def verify(self, tree, oracle, deadline, cancel):
        cases = []
        for index, (stdin, expected) in enumerate(oracle.cases):
            status, stdout = self._run(tree, RUNNER, [f"/candidate/{oracle.entrypoint}"],
                                       stdin, deadline, cancel)
            cases.append({"case": index, "green": status == 0 and stdout == expected,
                          "exit": status, "stdout_sha256": digest(stdout)})
        return {"recipe": "python-stdio-v1", "oracle_sha256": oracle.sha256,
                "green": all(case["green"] for case in cases), "cases": cases}

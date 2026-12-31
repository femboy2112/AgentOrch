#!/usr/bin/env python3
"""Local, offline RESURRECTIO readiness checks. Prints one JSON report."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import platform
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from agy_orchestrator.resurrectio.sandbox import BWRAP, Sandbox, VerifierUnavailable

MIB = 1024**2
LOCAL_FILESYSTEMS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "zfs"}
MOUNT_ESCAPE = re.compile(r"\\([0-7]{3})")
CGROUP_ROOT = Path("/sys/fs/cgroup")
SERVICE_MEMORY = 768 * MIB
SERVICE_TASKS = 64


def linux_mount(path: Path, mountinfo: str) -> tuple[str, str, bool]:
    """Return the most specific visible mount's path, filesystem and rw flag."""
    matches = []
    for line in mountinfo.splitlines():
        mount, filesystem = line.split(" - ", 1)
        fields = mount.split()
        target = MOUNT_ESCAPE.sub(lambda match: chr(int(match[1], 8)), fields[4])
        if path == Path(target) or Path(target) in path.parents:
            matches.append((target, filesystem.split()[0], "rw" in fields[5].split(",")))
    return max(reversed(matches), key=lambda entry: len(entry[0]))


def state_roundtrip(path: Path) -> None:
    """Exercise the private volume's lock, write, rename and fsync operations."""
    with tempfile.TemporaryDirectory(prefix=".preflight-", dir=path) as temporary:
        directory = Path(temporary)
        pending = directory / "pending"
        with pending.open("xb") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pending.open("rb") as competing_reader:
                try:
                    fcntl.flock(competing_reader, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise OSError("exclusive filesystem lock was not enforced")
            writer.write(b"resurrectio-state\n")
            writer.flush()
            os.fsync(writer.fileno())
        result = directory / "committed"
        os.replace(pending, result)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if result.read_bytes() != b"resurrectio-state\n":
            raise OSError("state checksum roundtrip failed")


def check_state(path: Path, confirm_durable: bool) -> dict:
    path = Path(os.path.abspath(path))
    if not confirm_durable:
        raise ValueError("operator confirmation of durable backing is required")
    if path.resolve(strict=True) != path:
        raise ValueError("state directory and its parents must use canonical paths")
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("state directory must be private and owned by the controller identity")
    mount, filesystem, writable = linux_mount(path, Path("/proc/self/mountinfo").read_text())
    if filesystem not in LOCAL_FILESYSTEMS or not writable:
        raise ValueError(f"state volume has unsupported filesystem or mount flags ({filesystem})")
    free = shutil.disk_usage(path).free
    if free < 512 * MIB:
        raise ValueError("state volume needs at least 512 MiB available for the initial rollout")
    state_roundtrip(path)
    return {"mount": mount, "filesystem": filesystem, "available_bytes": free}


def check_sandbox() -> dict:
    mode = Path(BWRAP).stat()
    if mode.st_uid != 0 or mode.st_mode & (stat.S_ISUID | stat.S_ISGID | 0o022):
        raise ValueError("Bubblewrap must be root-owned, non-setuid and non-writable by other users")
    with tempfile.TemporaryDirectory(prefix="resurrectio-sandbox-") as scratch:
        Sandbox(Path(scratch)).probe()
    return {"private_network_namespace": True, "runtime_probe": "passed"}


def check_cgroup(require_service_caps: bool) -> dict:
    if not (CGROUP_ROOT / "cgroup.controllers").is_file():
        raise ValueError("cgroup v2 required")
    if not require_service_caps:
        return {"v2": True, "service_caps": "NOT_RUN"}
    scope = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                 if line.startswith("0::"))
    root = CGROUP_ROOT / scope.lstrip("/")
    memory = (root / "memory.max").read_text().strip()
    swap = (root / "memory.swap.max").read_text().strip()
    tasks = (root / "pids.max").read_text().strip()
    quota, period = (root / "cpu.max").read_text().split()
    if not (memory.isdecimal() and 0 < int(memory) <= SERVICE_MEMORY and swap == "0"
            and tasks.isdecimal() and 0 < int(tasks) <= SERVICE_TASKS
            and quota.isdecimal() and 0 < int(quota) <= int(period)):
        raise ValueError("service CPU, memory, swap or process limits are missing or above rollout caps")
    return {"v2": True, "memory_max_bytes": int(memory), "swap_max_bytes": 0,
            "tasks_max": int(tasks), "cpu_quota_fraction": int(quota) / int(period)}


def check_platform() -> dict:
    if os.geteuid() == 0:
        raise ValueError("run readiness checks as the unprivileged controller identity")
    if platform.machine() != "x86_64" or sys.version_info < (3, 10):
        raise ValueError("x86_64 Linux and Python 3.10 or newer required")
    cpuinfo = Path("/proc/cpuinfo").read_text()
    flags = next(line.split(":", 1)[1].split() for line in cpuinfo.splitlines()
                 if line.startswith("flags"))
    if not {"sse4_2", "avx"}.issubset(flags):
        raise ValueError("SSE4.2 and AVX required for the targeted R420 baseline")
    memory = Path("/proc/meminfo").read_text()
    available = next(int(line.split()[1]) * 1024 for line in memory.splitlines()
                     if line.startswith("MemAvailable:"))
    if available < 2 * 1024 * MIB:
        raise ValueError("at least 2 GiB of available RAM required for the initial rollout")
    release = platform.freedesktop_os_release()
    return {"machine": "x86_64", "sse4_2": True, "avx": True, "avx2": "avx2" in flags,
            "os": release.get("PRETTY_NAME", "unknown"), "kernel": platform.release(),
            "python": platform.python_version(), "memory_available_bytes": available}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--confirm-durable", action="store_true",
                        help="attest that the volume survives host restart")
    parser.add_argument("--require-service-caps", action="store_true")
    args = parser.parse_args(argv)
    checks = {
        "platform": check_platform,
        "state": lambda: check_state(args.state_dir, args.confirm_durable),
        "sandbox": check_sandbox,
        "cgroup": lambda: check_cgroup(args.require_service_caps),
    }
    report = {"version": 1, "ready": True, "checks": {},
              "live": {"ollama_flash": "NOT_RUN", "furnace_r420": "NOT_RUN"}}
    for name, check in checks.items():
        try:
            report["checks"][name] = {"ok": True, "details": check()}
        except (OSError, ValueError, StopIteration, VerifierUnavailable) as exc:
            report["checks"][name] = {"ok": False, "error": str(exc)[:250]}
            report["ready"] = False
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

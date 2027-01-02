"""Operator-only client for the reviewed ToadstoolOS Furnace catalog."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path


@dataclass(frozen=True)
class ClientPin:
    """One reviewed ToadstoolOS client: its commit, the digest of its files (client_digest), the catalog it
    carries and whether it holds a submit to an admission cutoff."""

    commit: str
    files_sha256: str
    catalog_sha256: str
    admission_cutoff: bool


CLIENT_PIN = ClientPin(
    commit="ef6c3395c725ed146de6e5d46144a1dfeabd8288",
    files_sha256="c365486bc8a8a228245f362ce92a02fd598e2c0e23f55f940ec3d753f20e6a9e",
    catalog_sha256="a863e1d007cdec28e7e5bc87f3afa6663cfd5de4bd99570a3821a7f1886e6f42",
    admission_cutoff=False,
)
# CANDIDATE, NOT ADOPTED. Nothing runs from this: ToadRemote accepts CLIENT_PIN alone. The offline wire tests
# drive it. Adopting it is one reviewed edit, CLIENT_PIN taking this value whole, and only when
# docs/resurrectio/FURNACE_ADAPTER.md says so.
CANDIDATE_CLIENT_PIN = ClientPin(
    commit="8df5b858087fd7959137038cfc69556049b7048f",
    files_sha256="2ffd045469bac2f74b278846e45b20fe46adb0ec527bc4b47fbb30fedbcbc43f",
    catalog_sha256="a863e1d007cdec28e7e5bc87f3afa6663cfd5de4bd99570a3821a7f1886e6f42",
    admission_cutoff=True,
)
TOADSTOOL_COMMIT, CATALOG_SHA256 = CLIENT_PIN.commit, CLIENT_PIN.catalog_sha256
CLIENT_FILES = "scripts/mycelium"
RECIPES = {
    "smoke-c": ({}, 600, "build/smoke"),
    "python-unittest": ({"testdir": ("tests", "test", ".")}, 1500, None),
    "cmake-build": ({"target": ("llama-cli", "llama-server", "llama-bench", "llama-quantize", "all")},
                    1500, "build/bin/*"),
}
OP_FIELDS = {"schema", "client_checkout", "state_dir", "repo", "commit", "job_id", "recipe",
             "params", "wall_seconds", "required_outputs"}
MAX_SOURCE = 128 * 1024**2
MAX_OUTPUT = 256 * 1024**2
MAX_LOG = 8 * 1024**2 + 4096
MAX_JSON = 1024**2
LIVE_STATES = {"STAGED": "admitted", "ADMITTED": "admitted", "QUEUED": "queued", "RUNNING": "running"}
REMOTE_STATES = {*LIVE_STATES, "SUCCEEDED", "FAILED", "CANCELED", "INTERRUPTED", "UNKNOWN"}
STATUS_LINE = re.compile(r"([A-Z]+)(?: \(([A-Z0-9_]+)\))?  ([0-9a-f]{32})")
# She has no record of the job since a restart, and the client tells how it once saw it end. It may say SUCCEEDED
# and exit 0. The result is not with her any more, so it is no live verdict.
LAST_SEEN = re.compile(r"[A-Z]+(?: \([A-Z0-9_]+\))?  ([0-9a-f]{32})  last seen; she has restarted since; "
                       r"(?:its result was collected here|what she held of it in RAM is gone, and no collect of it "
                       r"is on record here)")
# Words the server answers a submit with before it has saved a job. The word alone proves nothing: after_refusal().
SERVER_REFUSALS = ("ADMISSION_CUTOFF", "BAD_HEADER", "BAD_SPEC", "BUSY", "LOW_RAM", "NEEDS_FETCH",
                   "NO_PRINCIPAL", "NOT_IN_SCOPE", "RETENTION", "SAFE_MODE")
# What a status says when it could not show a job. Anything else means the server holds one.
NO_ANSWER_TO_SEND = ("remote_reply_unavailable", "no_authoritative_remote_status")
NO_JOB_SHOWN = ("unknown_effect", "blocked", "busy", "unavailable", "collection_mismatch")


class FurnaceError(ValueError):
    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def require(condition: bool, reason: str, status: str = "blocked") -> None:
    if not condition:
        raise FurnaceError(status, reason)


def decode(data: bytes) -> dict:
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate_json_key")
        return result

    def reject_constant(_):
        raise FurnaceError("blocked", "nonfinite_json_value")

    value = json.loads(data, object_pairs_hook=unique, parse_constant=reject_constant)
    require(isinstance(value, dict), "expected_json_object")
    return value


def encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def hex_value(value, digits: int) -> bool:
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{digits}}}", value) is not None


def safe_path(name) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= 240 and "\\" not in name
            and name.isprintable()
            and all(part.casefold() not in ("", ".", "..", ".git") for part in name.split("/")))


def output_matches(name: str, pattern: str | None) -> bool:
    if pattern is None:
        return False
    directory, _, leaf = name.rpartition("/")
    expected_directory, _, expected_leaf = pattern.rpartition("/")
    return directory == expected_directory and fnmatchcase(leaf, expected_leaf)


@dataclass(frozen=True)
class Operation:
    client_checkout: Path
    state_dir: Path
    repo: Path
    commit: str
    job_id: str
    recipe: str
    params: tuple[tuple[str, str], ...]
    wall_seconds: int
    required_outputs: tuple[str, ...]

    @classmethod
    def load(cls, config: dict) -> Operation:
        require(set(config) == OP_FIELDS and type(config["schema"]) is int and config["schema"] == 1,
                "unknown_operation_schema")
        roots = []
        for name in ("client_checkout", "state_dir", "repo"):
            value = config[name]
            require(isinstance(value, str) and Path(value).is_absolute(), f"absolute_{name}_required")
            path = Path(value)
            require(path == path.resolve(), f"canonical_{name}_required")
            roots.append(path)
        for left_index, left in enumerate(roots):
            for right in roots[left_index + 1:]:
                require(not left.is_relative_to(right) and not right.is_relative_to(left),
                        "operation_roots_must_be_separate")
        commit, job_id, recipe = (config[key] for key in ("commit", "job_id", "recipe"))
        require(hex_value(commit, 40) and hex_value(job_id, 32), "invalid_commit_or_job_id")
        require(isinstance(recipe, str) and recipe in RECIPES, "unapproved_catalog_recipe")
        choices, max_wall, output_pattern = RECIPES[recipe]
        params = config["params"]
        require(isinstance(params, dict) and set(params) == set(choices)
                and all(params[key] in values for key, values in choices.items()), "unapproved_recipe_parameters")
        wall = config["wall_seconds"]
        require(type(wall) is int and 1 <= wall <= max_wall, "unapproved_wall_limit")
        outputs = config["required_outputs"]
        require(isinstance(outputs, list) and len(outputs) <= 2000
                and all(safe_path(name) and output_matches(name, output_pattern) for name in outputs)
                and len(set(outputs)) == len(outputs) and bool(outputs) == bool(output_pattern),
                "invalid_required_outputs")
        return cls(*roots, commit, job_id, recipe, tuple(sorted(params.items())), wall, tuple(sorted(outputs)))

    def intent(self) -> str:
        fields = {key: str(value) if isinstance(value, Path) else value for key, value in vars(self).items()}
        return hashlib.sha256(encode({**fields, "schema": 1, "client_commit": TOADSTOOL_COMMIT,
                                      "catalog_sha256": CATALOG_SHA256})).hexdigest()

    def spec(self, source: dict) -> dict:
        return {"schema": 1, "job_id": self.job_id, "recipe": self.recipe, "params": dict(self.params),
                "source": source, "wall_seconds": self.wall_seconds}


@dataclass(frozen=True)
class SubmissionBinding:
    """Pins from the independent broker's prepared operation."""

    handoff_sha256: str
    operation_pin: str
    archive_sha256: str
    principal: str
    expires_at: int

    def __post_init__(self) -> None:
        require(hex_value(self.handoff_sha256, 64) and hex_value(self.operation_pin, 64)
                and hex_value(self.archive_sha256, 64)
                and hex_value(self.principal, 16) and type(self.expires_at) is int
                and self.expires_at > 0, "invalid_submission_binding")


@dataclass(frozen=True)
class CancelPermit:
    """An operator's separate permission to cancel one sent operation. It carries no right to submit."""

    handoff_sha256: str
    job_id: str
    principal: str
    expires_at: int

    def __post_init__(self) -> None:
        require(hex_value(self.handoff_sha256, 64) and hex_value(self.job_id, 32)
                and hex_value(self.principal, 16) and type(self.expires_at) is int
                and self.expires_at > 0, "invalid_cancel_permit")

    def record(self) -> dict:
        return {"schema": 1, "kind": "furnace-cancel", "status": "permitted", "operation_id": self.job_id,
                "handoff_sha256": self.handoff_sha256, "furnace_principal": self.principal,
                "expires_at": self.expires_at}


def cancel_permit_path(op: Operation) -> Path:
    return op.state_dir / "cancel-permits" / f"{op.job_id}.json"


def private_directory(path: Path) -> None:
    # Never make the parents: on a disk that is not mounted that would start an empty state, and an empty state
    # says that nothing was sent, counted or revoked.
    require(path.parent.is_dir(), "state_parent_directory_missing")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "private_state_directory_required")


def file_bytes(path: Path, maximum: int, *, digest: bool = False) -> bytes:
    """Read bounded regular single-link files. Open nonblocking to reject devices and FIFOs."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= maximum,
                "unsafe_or_oversized_file", "collection_mismatch")
        if not digest:
            data = handle.read(maximum + 1)
            require(len(data) == info.st_size, "file_size_changed", "collection_mismatch")
            return data
        sha = hashlib.sha256()
        remaining = info.st_size
        while remaining:
            chunk = handle.read(min(remaining, 1024**2))
            require(bool(chunk), "file_size_changed", "collection_mismatch")
            remaining -= len(chunk)
            sha.update(chunk)
        require(not handle.read(1), "file_size_changed", "collection_mismatch")
        return sha.hexdigest().encode()


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_record(path: Path, record: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(encode(record))
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def git(repo: Path, *args: str, stdout=subprocess.PIPE) -> bytes:
    result = subprocess.run(
        ("/usr/bin/git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args),
        stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.DEVNULL, timeout=120,
        env={"PATH": "/usr/bin:/bin", "HOME": "/dev/null", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"},
        check=False,
    )
    require(result.returncode == 0, "local_git_command_failed")
    return result.stdout


def seal_source(op: Operation, work: Path) -> tuple[Path, dict]:
    """Send from a private checkout of the approved hash, with no inherited Git configuration."""
    require(op.repo.is_dir() and git(op.repo, "rev-parse", "--show-toplevel").decode().strip() == str(op.repo),
            "source_repository_root_required")
    listing = git(op.repo, "ls-tree", "-r", "-l", "-z", "--full-tree", op.commit)
    files = {}
    total = 0
    for entry in listing.split(b"\0")[:-1]:
        metadata, name = entry.split(b"\t", 1)
        mode, kind, blob, size = metadata.split()
        path = name.decode("utf-8")
        require(kind == b"blob" and mode in (b"100644", b"100755") and safe_path(path), "unsafe_source_tree")
        total += int(size)
        require(total <= MAX_SOURCE, "source_tree_size_outside_limit")
        files[path] = (mode, blob)
    require(0 < len(files) <= 20_000, "source_file_count_outside_limit")
    repo = work / "source"
    repo.mkdir(mode=0o700)
    git(repo, "init", "--object-format=sha1", "--template=")
    git(repo, "-c", "protocol.file.allow=always", "fetch", "--no-tags", "--depth=1", str(op.repo), op.commit)
    require(git(repo, "rev-parse", "FETCH_HEAD").decode().strip() == op.commit, "source_commit_mismatch")
    # Archive before checkout to refuse secret names and attributes that omit or rewrite files.
    archive = work / "source.tar"
    with archive.open("xb") as handle:
        git(repo, "archive", "--format=tar", op.commit, "--", ":(top)", stdout=handle)
    size = archive.stat().st_size
    require(0 < size <= MAX_SOURCE, "source_archive_size_outside_limit")
    with tarfile.open(archive, "r:") as packaged:
        for count, item in enumerate(packaged, start=1):
            require(count <= 20_000 and safe_path(item.name), "unsafe_source_archive")
            if item.isdir():
                continue
            require(item.isfile() and not item.issparse() and item.name in files, "unsafe_source_archive")
            mode, blob = files.pop(item.name)
            require(bool(item.mode & 0o111) == (mode == b"100755"), "source_archive_mode_mismatch")
            parts = item.name.casefold().split("/")
            leaf = parts[-1]
            require(not (any(part == "secrets" or part.startswith(".env") for part in parts)
                         or leaf in (".netrc", ".git-credentials", "credentials")
                         or leaf.startswith(("credentials.", "id_rsa", "id_ed25519", "id_ecdsa"))
                         or leaf.endswith((".pem", ".key", ".gguf"))), "disallowed_source_material")
            # Git's blob ID checks this independently of the tar digest reported by Furnace.
            archive_blob = hashlib.sha1(f"blob {item.size}\0".encode())
            marker, tail = b"PRIVATE " b"KEY-----", b""
            with packaged.extractfile(item) as handle:
                while chunk := handle.read(1024**2):
                    require(marker not in tail + chunk, "disallowed_source_material")
                    tail = chunk[-len(marker):]
                    archive_blob.update(chunk)
            require(archive_blob.hexdigest().encode() == blob, "source_archive_transformed_file")
    require(not files, "source_archive_omitted_file")
    sha = file_bytes(archive, MAX_SOURCE, digest=True).decode()
    git(repo, "checkout", "--detach", op.commit)
    require(not git(repo, "status", "--porcelain"), "sealed_checkout_dirty")
    return repo, {"kind": "git-commit", "commit": op.commit, "archive_sha256": sha, "archive_bytes": size}


def client_digest(checkout: Path) -> str:
    """One digest over the name and bytes of every file in the client's folder. Git's status can be told to
    overlook a changed file and does not name an ignored one. Python's own __pycache__ is left out: the
    client is started so that it reads none (ToadRemote)."""
    root = checkout / CLIENT_FILES
    files = {}
    for current, folders, names in os.walk(root, followlinks=False):
        folders[:] = [name for name in folders if name != "__pycache__"]
        linked = [name for name in folders if (Path(current) / name).is_symlink()]  # refused as no regular file
        for path in (Path(current) / name for name in names + linked):
            files[path.relative_to(root).as_posix()] = file_bytes(path, MAX_SOURCE, digest=True).decode()
    return hashlib.sha256(encode(files)).hexdigest()


class ToadRemote:
    """Invoke only the pinned client, through its documented job-only route."""

    supports_admission_cutoff = CLIENT_PIN.admission_cutoff

    def __init__(self, op: Operation):
        require(git(op.client_checkout, "rev-parse", "--show-toplevel").decode().strip() == str(op.client_checkout)
                and git(op.client_checkout, "rev-parse", "HEAD").decode().strip() == CLIENT_PIN.commit
                and not git(op.client_checkout, "status", "--porcelain", "--untracked-files=all"),
                "reviewed_toadstool_checkout_required")
        require(client_digest(op.client_checkout) == CLIENT_PIN.files_sha256, "reviewed_client_files_changed")
        # -B stops Python writing bytecode, not reading it: a planted __pycache__ beside the reviewed files would run
        # in their place. This folder is looked in instead. Nothing makes it, so there is no bytecode to find.
        bytecode = op.state_dir / "no-bytecode"
        require(not os.path.lexists(bytecode), "client_bytecode_folder_present")
        ssh = Path.home() / ".ssh"
        self.command = ("/usr/bin/python3", "-IB", "-X", f"pycache_prefix={bytecode}",
                        str(op.client_checkout / CLIENT_FILES / "toad-remote"),
                        "--key", str(ssh / "toadstool-furnace/id_ed25519"),
                        "--known-hosts", str(ssh / "toadstool-r420/pinned_hosts"))
        self.cwd = op.client_checkout
        self.state = op.state_dir
        self.environment = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "HOME": str(self.state / "client-home"),
                            "XDG_STATE_HOME": str(self.state / "client-state"),
                            "XDG_CONFIG_HOME": str(self.state / "client-config"),
                            "XDG_DATA_HOME": str(self.state / "client-data")}

    def __call__(self, args: tuple[str, ...]) -> tuple[int, bytes]:
        with tempfile.TemporaryFile(dir=self.state) as capture:
            process = subprocess.Popen(
                (*self.command, *args), cwd=self.cwd, env=self.environment, stdin=subprocess.DEVNULL,
                stdout=capture, stderr=subprocess.STDOUT, start_new_session=True,
            )
            try:
                code = process.wait(timeout=600)
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise
            capture.seek(0)
            data = capture.read(MAX_JSON + 1)
            require(len(data) <= MAX_JSON, "client_output_exceeded_limit", "infrastructure_failed")
            return code, data


def scoped_principal(client) -> str:
    code, data = client(("doctor",))
    require(code == 0, "doctor_refused", client_failure(code))
    doctor = decode(data)
    caller = doctor.get("caller")
    require(isinstance(caller, dict) and caller.get("role") == "job"
            and hex_value(caller.get("principal"), 16) and doctor.get("enforce") is True,
            "job_only_ownership_required")
    require(doctor.get("catalog_sha256") == CATALOG_SHA256, "server_catalog_mismatch")
    return caller["principal"]


def preflight(client) -> str:
    principal = scoped_principal(client)
    code, data = client(("ready", "--for", "catalog"))
    require(code == 0 and b"ANSWER  YES  for catalog" in data.splitlines(), "catalog_unready", client_failure(code))
    return principal


def client_failure(code: int) -> str:
    return {65: "collection_mismatch", 69: "unavailable", 75: "busy"}.get(code, "blocked")


def remote_state(client, args: tuple[str, ...], job_id: str) -> tuple[str, str | None]:
    code, data = client(args)
    if code == 69 and args[0] in ("submit", "cancel"):
        return "unknown_effect", "remote_reply_unavailable"
    lines = data.decode("utf-8", "replace").splitlines()
    matches = [match for line in lines
               if (match := STATUS_LINE.fullmatch(line)) and match[3] == job_id and match[1] in REMOTE_STATES]
    # The client prints JOB once it has something to send, and one word when the server turns it away.
    if args[0] == "submit" and code in (1, 75) and not matches and lines.count(f"JOB  {job_id}") == 1:
        words = [word for word in SERVER_REFUSALS if any(line.startswith(f"{word}  ") for line in lines)]
        if len(words) == 1:
            return "refused", words[0]
    if code in (65, 69, 75):
        return client_failure(code), "client_refused"
    if args[0] == "submit" and "--admit-before" in args and code == 1 and not matches:
        cutoff = (f"SEND_CUTOFF  {job_id}: this attempt stopped before writing any job bytes. "
                  f"Check status {job_id} for an earlier attempt.")
        if lines.count(cutoff) == 1:
            return "blocked", "handoff_transport_cutoff"
    if args[0] == "status" and not matches:
        seen = [match[1] for line in lines if (match := LAST_SEEN.fullmatch(line))]
        if seen == [job_id]:
            return "interrupted", "ended_before_restart"
    if len(matches) != 1:
        return "unknown_effect", "no_authoritative_remote_status"
    state, reason, _ = matches[0].groups()
    if state == "FAILED":
        return ("task_failed" if reason == "EXIT" else "infrastructure_failed"), reason
    return {**LIVE_STATES, "SUCCEEDED": "awaiting_collection", "CANCELED": "cancelled",
            "INTERRUPTED": "interrupted", "UNKNOWN": "unknown_effect"}[state], reason


def after_refusal(client, job_id: str, word: str) -> dict:
    """A refusal shows that nothing was saved only when the server then has no job under the ID."""
    try:
        _, seen = remote_state(client, ("status", job_id), job_id)
    except KeyboardInterrupt:  # somebody said stop in the middle of the send
        return {"status": "unknown_effect", "reason": "server_refusal_unverified", "send_cut_off": True}
    except (OSError, FurnaceError, subprocess.SubprocessError):
        seen = None
    if seen != "NO_RECORD":
        return {"status": "unknown_effect", "reason": "server_refusal_unverified"}
    verdict = ["busy" if word in ("BUSY", "LOW_RAM") else "blocked",
               "handoff_server_admission_cutoff" if word == "ADMISSION_CUTOFF" else "server_refused_nothing_placed"]
    return {"status": verdict[0], "reason": verdict[1], "refusal": verdict}


def observed(record: dict, status: str, reason: str | None) -> dict:
    """What to keep of a later reply. An attempt known to have placed nothing keeps its verdict while the
    server has no job under the ID."""
    refusal = record.get("refusal")
    if refusal and reason in ("NO_RECORD", "REBOOT"):
        return {"status": refusal[0], "reason": refusal[1]}
    shown = status not in NO_JOB_SHOWN or reason == "UNIT_GONE"  # UNKNOWN (UNIT_GONE) is her record of a job
    return {"status": status, "reason": reason, **({"refusal": None} if shown else {})}


def verify_result(op: Operation, record: dict, folder: Path) -> tuple[str, str]:
    """Independently check collected bytes and their association with the approved spec."""
    require(stat.S_ISDIR(folder.lstat().st_mode), "unsafe_result_folder", "collection_mismatch")
    require(set(os.listdir(folder)) in ({"receipt.json", "job.log", "outputs"},
                                       {"receipt.json", "job.log", "outputs", "client.json"}),
            "unexpected_result_files", "collection_mismatch")
    data = file_bytes(folder / "receipt.json", MAX_JSON)
    receipt = decode(data)
    spec = op.spec(record["source"])
    spec_sha = hashlib.sha256(encode(spec)).hexdigest()
    work_sha = hashlib.sha256(encode({key: value for key, value in spec.items() if key != "job_id"})).hexdigest()
    expected = {"schema": 1, "job_id": op.job_id, "recipe": op.recipe, "params": dict(op.params),
                "source": record["source"], "catalog_sha256": CATALOG_SHA256, "spec_sha256": spec_sha,
                "work_sha256": work_sha, "role": "job", "principal": record["principal"]}
    require(all(receipt.get(key) == value for key, value in expected.items()), "receipt_identity_mismatch",
            "collection_mismatch")
    log = file_bytes(folder / "job.log", MAX_LOG)
    require(receipt.get("log_sha256") == hashlib.sha256(log).hexdigest()
            and hex_value(receipt.get("outputs_tar_sha256"), 64), "receipt_content_digest_mismatch",
            "collection_mismatch")
    outputs = receipt.get("outputs")
    require(isinstance(outputs, list) and len(outputs) <= 2000, "invalid_output_list", "collection_mismatch")
    names, total = set(), 0
    root = folder / "outputs"
    require(stat.S_ISDIR(root.lstat().st_mode), "unsafe_output_root", "collection_mismatch")
    for item in outputs:
        require(isinstance(item, dict) and set(item) == {"path", "bytes", "sha256"}, "invalid_output_item",
                "collection_mismatch")
        name, size, digest = item["path"], item["bytes"], item["sha256"]
        require(safe_path(name) and output_matches(name, RECIPES[op.recipe][2]) and name not in names
                and type(size) is int and 0 <= size <= MAX_OUTPUT and hex_value(digest, 64), "invalid_output_item",
                "collection_mismatch")
        names.add(name)
        total += size
        require(total <= MAX_OUTPUT, "outputs_over_limit", "collection_mismatch")
        path = root / name
        for parent in path.relative_to(root).parents:
            require(stat.S_ISDIR((root / parent).lstat().st_mode), "unsafe_output_parent", "collection_mismatch")
        require(path.lstat().st_size == size and file_bytes(path, size, digest=True).decode() == digest,
                "output_digest_mismatch", "collection_mismatch")
    actual = set()
    expected_dirs = {parent.as_posix() for name in names for parent in Path(name).parents if parent != Path(".")}
    for current, dirs, files in os.walk(root, followlinks=False):
        parent = Path(current)
        require(all((parent / name).relative_to(root).as_posix() in expected_dirs
                    and stat.S_ISDIR((parent / name).lstat().st_mode) for name in dirs),
                "unexpected_output_directory", "collection_mismatch")
        actual.update((parent / name).relative_to(root).as_posix() for name in files)
    require(actual == names, "unexpected_output_files", "collection_mismatch")
    state = receipt.get("state")
    if state == "SUCCEEDED":
        require(type(receipt.get("exit_code")) is int and receipt["exit_code"] == 0
                and receipt.get("reason") is None and receipt.get("log_truncated") is False
                and receipt.get("skipped") == [] and set(op.required_outputs) <= names,
                "incomplete_successful_result", "collection_mismatch")
        if op.recipe == "python-unittest":
            summary = re.search(rb"(?m)^Ran ([1-9][0-9]*) tests? in [0-9.]+s\r?$", log)
            verdict = re.search(rb"(?m)^OK(?: \(skipped=([0-9]+)\))?\r?$", log)
            require(bool(summary and verdict and int(summary[1]) > int(verdict[1] or b"0")),
                    "no_observed_passing_unittest", "collection_mismatch")
        if op.recipe == "smoke-c":
            require("build/smoke" in names, "missing_smoke_artifact", "collection_mismatch")
        status = "collected_review_required"
    else:
        require(state in ("FAILED", "CANCELED", "INTERRUPTED"), "invalid_receipt_state", "collection_mismatch")
        status = {"FAILED": "task_failed" if receipt.get("reason") == "EXIT" else "infrastructure_failed",
                  "CANCELED": "cancelled", "INTERRUPTED": "interrupted"}[state]
    return status, hashlib.sha256(data).hexdigest()


def check_prepared_binding(op: Operation, binding: SubmissionBinding | None) -> None:
    path = op.state_dir / "handoffs" / f"{op.job_id}.json"
    if binding is None:
        require(not os.path.lexists(path), "operation_requires_prepared_binding")
        return
    require(binding.operation_pin == op.intent(), "operation_handoff_scope_changed")
    try:
        prepared = decode(file_bytes(path, MAX_JSON))
    except FileNotFoundError as exc:
        raise FurnaceError("blocked", "missing_prepared_handoff") from exc
    scope = prepared.get("proposal")
    require(isinstance(scope, dict) and prepared.get("status") == "prepared"
            and prepared.get("proposal_sha256") == binding.handoff_sha256
            and prepared.get("operation_pin") == binding.operation_pin
            and hashlib.sha256(encode(scope)).hexdigest() == binding.handoff_sha256
            and scope.get("source_sha256") == binding.archive_sha256
            and encode(prepared.get("furnace") or {}) == encode({
                "principal": binding.principal, "expires_at": binding.expires_at,
            }), "prepared_handoff_pin_changed")


def check_cancel_permit(op: Operation, binding: SubmissionBinding, permit: CancelPermit) -> None:
    require((permit.job_id, permit.handoff_sha256, permit.principal)
            == (op.job_id, binding.handoff_sha256, binding.principal), "cancel_permit_for_another_operation")
    require(time.time() < permit.expires_at, "cancel_permit_expired")
    try:
        saved = file_bytes(cancel_permit_path(op), MAX_JSON)
    except FileNotFoundError as exc:
        raise FurnaceError("blocked", "missing_cancel_permit") from exc
    require(saved == encode(permit.record()), "cancel_permit_revoked_or_changed")


def run(op: Operation, action: str, client=None, *, binding: SubmissionBinding | None = None,
        cancel_permit: CancelPermit | None = None) -> dict:
    require(action in ("preflight", "submit", "status", "collect", "cancel"), "unsupported_action")
    require(cancel_permit is None or (action == "cancel" and binding is not None), "cancel_permit_only_cancels")
    private_directory(op.state_dir)
    lock = os.open(op.state_dir / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, "rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FurnaceError("busy", "adapter_operation_in_progress") from None
        check_prepared_binding(op, binding)
        state_file = op.state_dir / f"{op.job_id}.json"
        try:
            record = decode(file_bytes(state_file, MAX_JSON))
        except FileNotFoundError:
            record = None
        if record is not None:
            require(record.get("intent_sha256") == op.intent(), "operation_pin_changed")
            require(record.get("handoff_sha256") == (binding.handoff_sha256 if binding else None),
                    "operation_handoff_changed")
            if binding is not None:
                require(record["source"]["archive_sha256"] == binding.archive_sha256
                        and record["principal"] == binding.principal, "saved_binding_mismatch")

        def store(**updates) -> dict:
            result = {**record, **updates}
            save_record(state_file, result)
            return result

        if action == "preflight":
            principal = preflight(client or ToadRemote(op))
            if binding is not None:
                require(principal == binding.principal, "furnace_principal_changed")
            return {"status": "ready", "job_id": op.job_id}
        if action == "submit":
            # First: an operation with a send record may be running, whatever the clock says now.
            require(record is None, "existing_intent_resume_with_status", "unknown_effect")
            if binding is not None:
                require(time.time() < binding.expires_at, "handoff_expired_before_send")
            with tempfile.TemporaryDirectory(prefix="seal-", dir=op.state_dir) as scratch:
                repo, source = seal_source(op, Path(scratch))
                if binding is not None:
                    require(source["archive_sha256"] == binding.archive_sha256, "sealed_archive_mismatch")
                client = client or ToadRemote(op)
                cutoff_args = ()
                if binding is not None:
                    require(getattr(client, "supports_admission_cutoff", False) is True,
                            "reviewed_admission_cutoff_required")
                    try:
                        cutoff = datetime.fromtimestamp(binding.expires_at, timezone.utc)
                    except (OverflowError, OSError, ValueError) as exc:
                        raise FurnaceError("blocked", "handoff_expiry_outside_client_range") from exc
                    cutoff_args = ("--admit-before", cutoff.isoformat(timespec="seconds").removesuffix("+00:00") + "Z")
                principal = preflight(client)
                if binding is not None:
                    require(principal == binding.principal, "furnace_principal_changed")
                    require(time.time() < binding.expires_at, "handoff_expired_before_send")
                record = {"schema": 1, "job_id": op.job_id, "intent_sha256": op.intent(), "source": source,
                          "principal": principal, "status": "unknown_effect", "reason": "send_intent_persisted"}
                if binding is not None:
                    record["handoff_sha256"] = binding.handoff_sha256
                save_record(state_file, record)
                parameters = tuple(part for pair in op.params for part in ("--param", "=".join(pair)))
                args = ("submit", op.recipe, "--repo", str(repo), "--job-id", op.job_id,
                        "--wall", str(op.wall_seconds), *parameters, *cutoff_args)
                if binding is not None and time.time() >= binding.expires_at:
                    return store(status="blocked", reason="handoff_expired_before_send",
                                 refusal=["blocked", "handoff_expired_before_send"])
                try:
                    status, reason = remote_state(client, args, op.job_id)
                except (OSError, FurnaceError, subprocess.SubprocessError, KeyboardInterrupt):
                    # send_cut_off stays in the record when a later look finds the job: somebody may have said stop.
                    return store(status="unknown_effect", reason="client_disconnected_after_durable_intent",
                                 send_cut_off=True)
                if status == "refused":
                    return store(**after_refusal(client, op.job_id, reason))
                # A client that was killed or lost her does not raise, it ends without an answer about the job.
                extra = ({"refusal": [status, reason]} if reason == "handoff_transport_cutoff" else
                         {"send_cut_off": True} if reason in NO_ANSWER_TO_SEND else {})
                return store(status=status, reason=reason, **extra)
        require(record is not None, "no_persisted_send_intent")
        results = op.state_dir / "results"
        private_directory(results)
        folder = results / op.job_id
        if os.path.lexists(folder):
            return recheck(op, record, folder, store)
        client = client or ToadRemote(op)
        if binding is not None:
            require(scoped_principal(client) == binding.principal, "furnace_principal_changed")
        if action in ("status", "cancel"):
            if cancel_permit is not None:
                check_cancel_permit(op, binding, cancel_permit)
            elif action == "cancel" and binding is not None:
                require(time.time() < binding.expires_at, "handoff_expired_before_cancel")
            status, reason = remote_state(client, (action, op.job_id), op.job_id)
            return store(**observed(record, status, reason))
        status, reason = remote_state(client, ("status", op.job_id), op.job_id)
        if status not in ("awaiting_collection", "task_failed", "infrastructure_failed", "cancelled", "interrupted"):
            return store(**observed(record, status, reason))
        if record.get("refusal") and "refusal" in observed(record, status, reason):
            record = store(refusal=None)  # she shows a job after all
        code, _ = client(("collect", op.job_id, "--out", str(results), "--keep"))
        if code in (65, 69, 75):
            return store(status=client_failure(code), reason="checked_collect_failed",
                         collection_refused=os.path.lexists(folder))
        if not os.path.lexists(folder):
            return store(status=status, reason="no_collected_receipt")
        return recheck(op, record, folder, store, collect_code=code)


def recheck(op: Operation, record: dict, folder: Path, store, *, collect_code: int | None = None) -> dict:
    try:
        status, digest = verify_result(op, record, folder)
        require(record.get("receipt_sha256") in (None, digest), "collected_receipt_changed", "collection_mismatch")
        require(status != "collected_review_required"
                or (collect_code in (None, 0) and not record.get("collection_refused")),
                "collect_did_not_confirm_success", "collection_mismatch")
    except FurnaceError as exc:
        return store(status="collection_mismatch", reason=exc.reason,
                     collection_refused=bool(record.get("collection_refused") or collect_code not in (None, 0)))
    except (ValueError, TypeError, OSError, RecursionError):
        return store(status="collection_mismatch", reason="invalid_local_result")
    return store(status=status, reason=None, receipt_sha256=digest)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("action", choices=("preflight", "submit", "status", "collect", "cancel"))
    args = parser.parse_args(argv)

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        result = run(Operation.load(decode(file_bytes(args.config, MAX_JSON))), args.action)
    except FurnaceError as exc:
        result = {"status": exc.status, "reason": exc.reason}
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError, tarfile.TarError, KeyboardInterrupt):
        result = {"status": "unavailable", "reason": "local_operation_interrupted_or_unreadable"}
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(result["status"] not in {"ready", "queued", "admitted", "running", "collected_review_required", "cancelled"})


if __name__ == "__main__":
    raise SystemExit(main())

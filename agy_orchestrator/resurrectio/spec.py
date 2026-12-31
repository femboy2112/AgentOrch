"""Operator-owned task scope and independently pinned verification vectors."""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from agy_orchestrator.core.agents.ollama_worker import DIRECT_ROUTE, MAX_FILE, WorkerError, _parts

if TYPE_CHECKING:
    from .graph import Node

MAX_FILES = 64
MAX_SOURCE_BYTES = 512 * 1024
MAX_CASE_BYTES = 16 * 1024
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
RELATIVE = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
COMMIT = re.compile(r"[0-9a-f]{40}\Z")
GIT = "/usr/bin/git"
PREPARATION_POLL_SECONDS = 0.015
GIT_SECONDS = 5


class Refused(RuntimeError):
    """An operator input or invariant prevents safe execution."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def load_json(raw: bytes) -> dict:
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise Refused("duplicate JSON field")
            value[key] = item
        return value

    def invalid(_):
        raise Refused("non-finite JSON value")

    try:
        obj = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, RecursionError) as exc:
        raise Refused("invalid JSON") from exc
    if not isinstance(obj, dict):
        raise Refused("expected a JSON object")
    return obj


def regular_bytes(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise Refused("expected a bounded, single-link regular file")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Refused("file exceeds byte budget")
        return data


def checked_path(value) -> str:
    if not isinstance(value, str) or not RELATIVE.fullmatch(value):
        raise Refused("invalid scoped relative path")
    try:
        _parts(value)
    except WorkerError as exc:
        raise Refused("path refused by the file policy") from exc
    return value


def _paths(values) -> frozenset[str]:
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_FILES:
        raise Refused("scope must list between 1 and 64 exact paths")
    paths = frozenset(checked_path(value) for value in values)
    if len(paths) != len(values):
        raise Refused("duplicate paths")
    return paths


def _absolute(value) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise Refused("operator paths must be absolute")
    path = Path(value)
    if path.resolve() != path:
        raise Refused("operator paths must be canonical and free of symlinks")
    return path


@dataclass(frozen=True)
class Oracle:
    path: Path
    sha256: str
    entrypoint: str
    cases: tuple[tuple[bytes, bytes], ...]


@dataclass(frozen=True)
class Task:
    id: str
    repository: Path
    commit: str
    objective: str
    reads: frozenset[str]
    writes: frozenset[str]
    oracle: Oracle
    mode: str
    port: int
    manifest_digest: str
    graph: tuple[Node, ...] = ()
    critique: bool = False
    route: str | None = None  # None is the loopback daemon

    @property
    def paths(self) -> frozenset[str]:
        return self.reads | self.writes

    @classmethod
    def parse(cls, raw: bytes) -> Task:
        data = load_json(raw)
        required = {"version", "id", "repository", "commit", "objective", "read_paths",
                    "write_paths", "allow_cloud_source", "oracle"}
        if not required <= data.keys() or data.keys() - required - {"mode", "port", "graph", "critique",
                                                                    "route"}:
            raise Refused("invalid task manifest fields")
        if type(data["version"]) is not int or data["version"] != 1:
            raise Refused("unsupported task manifest version")
        if data["allow_cloud_source"] is not True:
            raise Refused("explicit approval for source disclosure is required")
        run_id, commit = data["id"], data["commit"]
        if not isinstance(run_id, str) or not NAME.fullmatch(run_id):
            raise Refused("invalid run ID")
        if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
            raise Refused("repository commit must be a full lowercase Git SHA")
        objective = data["objective"]
        if not isinstance(objective, str) or not objective.strip() or len(objective.encode()) > 16384:
            raise Refused("missing or oversized objective")
        repository = _absolute(data["repository"])
        reads, writes = _paths(data["read_paths"]), _paths(data["write_paths"])
        paths = reads | writes
        if len(paths) > MAX_FILES or any(
            parent.as_posix() in paths for path in paths for parent in Path(path).parents
        ):
            raise Refused("invalid scope size or overlapping file paths")
        mode = data.get("mode", "direct")
        port = data.get("port", 11434)
        critique = data.get("critique", False)
        if type(critique) is not bool:
            raise Refused("critique must be a boolean")
        if mode not in ("direct", "feedback", "vote", "master") or type(port) is not int or not 1 <= port <= 65535:
            raise Refused("invalid mode or Ollama loopback port")
        route = data.get("route")
        if "route" in data and (route != DIRECT_ROUTE or "port" in data):
            raise Refused(f"route can only be {DIRECT_ROUTE}, which takes no loopback port")
        oracle = _oracle(data["oracle"], repository, paths)
        graph = ()
        if mode == "master":
            from .graph import parse_graph

            graph = parse_graph(data.get("graph"), reads, writes,
                                lambda spec: _oracle(spec, repository, paths))
        elif "graph" in data:
            raise Refused("graph is only supported in master mode")
        return cls(run_id, repository, commit, objective, reads, writes, oracle, mode, port,
                   digest(canonical(data)), graph, critique, route)


def _oracle(spec, repository: Path, paths: frozenset[str]) -> Oracle:
    if not isinstance(spec, dict) or spec.keys() != {"path", "sha256"}:
        raise Refused("invalid oracle reference")
    path = _absolute(spec["path"])
    sha256 = spec["sha256"]
    if path.is_relative_to(repository) or not isinstance(sha256, str) or not SHA256.fullmatch(sha256):
        raise Refused("oracle must be pinned outside the source repository")
    raw = regular_bytes(path, 256 * 1024)
    if digest(raw) != sha256:
        raise Refused("oracle digest mismatch")
    data = load_json(raw)
    if data.keys() != {"version", "entrypoint", "cases"} or type(data["version"]) is not int or data["version"] != 1:
        raise Refused("invalid python-stdio-v1 oracle")
    entrypoint = checked_path(data["entrypoint"])
    if entrypoint not in paths or not entrypoint.endswith(".py"):
        raise Refused("entrypoint must be a scoped Python file")
    if not isinstance(data["cases"], list) or not 2 <= len(data["cases"]) <= 8:
        raise Refused("oracle must have two to eight vectors")
    cases = []
    for case in data["cases"]:
        if (not isinstance(case, dict) or case.keys() != {"stdin", "stdout"}
                or any(not isinstance(v, str) or len(v.encode()) > MAX_CASE_BYTES for v in case.values())):
            raise Refused("invalid or oversized oracle vector")
        cases.append((case["stdin"].encode(), case["stdout"].encode()))
    if len({stdin for stdin, _ in cases}) != len(cases):
        raise Refused("oracle inputs must be distinct")
    return Oracle(path, sha256, entrypoint, tuple(cases))


def remaining(deadline, cancel, *, operation):
    """Check cancellation, then measure time against an optional absolute monotonic deadline."""
    if cancel is not None and cancel():
        from .state import Cancelled

        raise Cancelled(f"{operation} cancelled")
    return float("inf") if deadline is None else deadline - time.monotonic()


def preparation_output(command, *, env, deadline, cancel, timeout, operation):
    """Capture a trusted preparation subprocess within both its local cap and the run's deadline."""
    limit = time.monotonic() + timeout
    if deadline is not None:
        limit = min(limit, deadline)

    def time_left():
        left = remaining(limit, cancel, operation=operation)
        if left <= 0:
            raise subprocess.TimeoutExpired(command, timeout)
        return left

    time_left()
    process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        while True:
            left = time_left()
            try:
                stdout, _ = process.communicate(timeout=min(PREPARATION_POLL_SECONDS, left)
                                                if cancel is not None else left)
            except subprocess.TimeoutExpired:
                continue
            time_left()
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command)
            return stdout
    finally:
        try:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=2)
        finally:
            process.stdout.close()


def _git(repository: Path, *args: str, deadline=None, cancel=None) -> bytes:
    # Git plumbing reads pinned objects without checkout filters, hooks or remote access.
    env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
           "GIT_LITERAL_PATHSPECS": "1", "GIT_ALLOW_PROTOCOL": ""}
    try:
        return preparation_output([GIT, "-C", str(repository), *args], env=env, deadline=deadline,
                                  cancel=cancel, timeout=GIT_SECONDS, operation="source preparation")
    except subprocess.TimeoutExpired as exc:
        if deadline is not None and time.monotonic() >= deadline:
            raise Refused("source preparation deadline exceeded") from exc
        raise Refused("unable to read pinned Git objects") from exc
    except (subprocess.SubprocessError, OSError) as exc:
        raise Refused("unable to read pinned Git objects") from exc


def source_files(task: Task, *, deadline=None, cancel=None) -> dict[str, bytes]:
    def git(*args):
        return _git(task.repository, *args, deadline=deadline, cancel=cancel)

    if git("cat-file", "-t", task.commit) != b"commit\n":
        raise Refused("requested Git object is not a commit")
    tree = git("ls-tree", "-z", task.commit, "--", *sorted(task.paths))
    files = {}
    total = 0
    for item in tree.rstrip(b"\0").split(b"\0") if tree else ():
        header, name = item.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        path = name.decode("ascii")
        if path not in task.paths or kind != "blob" or mode not in ("100644", "100755"):
            raise Refused("scope includes a symlink, submodule, directory or special node")
        size = int(git("cat-file", "-s", oid))
        total += size
        if size > MAX_FILE or total > MAX_SOURCE_BYTES:
            raise Refused("Git source exceeds the file or tree byte budget")
        content = git("cat-file", "blob", oid)
        try:
            content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise Refused("scope includes a non-UTF-8 file") from exc
        files[path] = content
    if not task.reads <= files.keys():
        raise Refused("read grant does not exist at the pinned source commit")
    if any(oracle.entrypoint not in files for oracle in (task.oracle, *(n.oracle for n in task.graph))):
        raise Refused("oracle entrypoint must exist in the pinned source")
    if remaining(deadline, cancel, operation="source preparation") <= 0:
        raise Refused("source preparation deadline exceeded")
    return files


def tree_digest(files: dict[str, bytes]) -> str:
    return digest(canonical({path: digest(content) for path, content in files.items()}))

"""Private durable run journals and shared, crash-conservative admission."""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .spec import NAME, Refused, canonical, load_json

TERMINAL = {"review_required", "failed", "cancelled"}
ACTIVE = {"admitted", "running", "verifying"}
WAITERS = 8


class Cancelled(RuntimeError):
    """The operator or supervisor cancelled the local operation."""


class Backpressure(RuntimeError):
    """The shared resource could not be acquired within the policy budget."""


class Uncertain(RuntimeError):
    """An incomplete external or filesystem effect requires reconciliation."""


def private_dir(path: Path) -> Path:
    if not path.is_absolute() or path.resolve() != path:
        raise Refused("state directory must be an absolute canonical path")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Refused("state directory must belong to the runtime user and be private")
    return path


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, raw: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".agentorch-", delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, path)
            sync_dir(path.parent)
        finally:
            temp.unlink(missing_ok=True)


@contextmanager
def lock(path: Path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise Refused("unsafe state lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def wait_step(deadline, cancel):
    if cancel():
        raise Cancelled("cancelled")
    left = deadline - time.monotonic()
    if left <= 0:
        raise Backpressure("resource deadline exceeded")
    time.sleep(min(0.075, left))


class Journal:
    def __init__(self, state: Path, run_id: str, *, create: bool = False):
        if not NAME.fullmatch(run_id):
            raise Refused("invalid run ID")
        self.directory = state / run_id
        if not create and not (self.directory / "journal.sqlite3").is_file():
            raise Refused("unknown run ID")
        private_dir(self.directory)
        path = self.directory / "journal.sqlite3"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise Refused("unsafe journal file")
        finally:
            os.close(fd)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.execute("PRAGMA synchronous=FULL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self.db.close()
            raise Refused("unsupported journal schema")
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY, "
                            "at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS checkpoints (key TEXT PRIMARY KEY, "
                            "value TEXT NOT NULL)")
            self.db.execute("PRAGMA user_version=1")
        sync_dir(self.directory)
        sync_dir(state)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM checkpoints WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def record(self, kind, event_detail=None, **checkpoints):
        with self.db:
            self._record(kind, event_detail, checkpoints)

    def _record(self, kind, event_detail, checkpoints):
        self.db.execute("INSERT INTO events(at,kind,detail) VALUES(?,?,?)",
                        (time.time(), kind, canonical(event_detail or {}).decode()))
        self.db.executemany("INSERT OR REPLACE INTO checkpoints(key,value) VALUES(?,?)",
                            [(key, canonical(value).decode()) for key, value in checkpoints.items()])

    def promote(self, artifact):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.cancelled():
                raise Cancelled("cancelled before artifact promotion")
            self._record("promotion", artifact, {"artifact": artifact, "status": "review_required",
                                                  "detail": {}})

    def status(self, status, **detail):
        self.record("status", {"status": status, **detail}, status=status, detail=detail)

    def inspect(self, *, events=False, check_owner=False):
        out = self._snapshot(events)
        if check_owner and out["status"] in ACTIVE:
            with lock(self.directory / "run.lock") as available:
                if available:
                    # The owner could have finished since the initial snapshot.
                    out = self._snapshot(events)
                    if out["status"] in ACTIVE:
                        out["status"] = "interrupted"
        return out

    def _snapshot(self, events):
        # Pin checkpoint and event reads to one SQLite view even during promotion.
        self.db.execute("SAVEPOINT inspection")
        try:
            out = {"id": self.directory.name, "schema": 1, "status": self.get("status", "queued"),
                   "detail": self.get("detail", {}), "artifact": self.get("artifact"),
                   "cancel_requested": self.cancelled()}
            if events:
                rows = self.db.execute("SELECT seq,at,kind,detail FROM events ORDER BY seq")
                out["events"] = [{"seq": seq, "at": at, "kind": kind, "detail": json.loads(detail)}
                                 for seq, at, kind, detail in rows]
            return out
        finally:
            self.db.execute("RELEASE inspection")

    def cancelled(self):
        return (self.directory / "cancel.request").exists()

    def cancel(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.get("status") in TERMINAL:
                return
            if not self.cancelled():
                atomic_write(self.directory / "cancel.request", b"cancel\n")
                self._record("cancel_requested", {}, {})
        with lock(self.directory / "run.lock") as held:
            if held and self.get("status") not in TERMINAL:
                self.status("cancelled")

    def owner_status(self):
        return self.inspect(check_owner=True)["status"]


def queued_jobs(state: Path):
    """List durable pending work in submission order."""
    pending = []
    for directory in state.iterdir():
        if NAME.fullmatch(directory.name) is None or not (directory / "journal.sqlite3").is_file():
            continue
        with Journal(state, directory.name) as journal:
            created = journal.get("created")
            if created is not None and journal.owner_status() == "queued" and not journal.cancelled():
                pending.append((created, directory.name))
    return [run_id for _, run_id in sorted(pending)]


class Admission:
    """One request and one verifier per runtime account, with bounded waiters."""

    def __init__(self, root: Path):
        self.root = private_dir(root)

    @contextmanager
    def _permit(self, name, deadline, cancel):
        if cancel():
            raise Cancelled("cancelled")
        if time.monotonic() >= deadline:
            raise Backpressure("resource deadline exceeded")
        # The lock is kernel-owned, so a dead waiter cannot exhaust the queue.
        for slot in range(WAITERS):
            with lock(self.root / f"{name}.wait-{slot}") as reserved:
                if not reserved:
                    continue
                ticket = self.root / f"{name}.ticket-{slot}"
                atomic_write(ticket, str(time.monotonic_ns()).encode())
                try:
                    while True:
                        with lock(self.root / f"{name}.lock") as held:
                            if held and self._oldest(name, slot, ticket):
                                if cancel():
                                    raise Cancelled("cancelled")
                                if time.monotonic() >= deadline:
                                    raise Backpressure("resource deadline exceeded")
                                yield
                                return
                        wait_step(deadline, cancel)
                finally:
                    ticket.unlink(missing_ok=True)
        raise Backpressure("shared resource queue is full")

    def _oldest(self, name, slot, ticket):
        own = (int(ticket.read_text()), slot)
        for other in range(WAITERS):
            if other == slot:
                continue
            with lock(self.root / f"{name}.wait-{other}") as unoccupied:
                if unoccupied:
                    continue
                try:
                    previous = int((self.root / f"{name}.ticket-{other}").read_text())
                except FileNotFoundError:
                    continue
                if (previous, other) < own:
                    return False
        return True

    @contextmanager
    def request(self, deadline, cancel):
        marker = self.root / "inference.pending"
        cooldown = self.root / "inference.cooldown"
        with self._permit("inference", deadline, cancel):
            if marker.exists():
                raise Uncertain("previous inference may still be running")
            if cooldown.exists():
                until = load_json(cooldown.read_bytes())["until"]
                if time.time() < until:
                    raise Backpressure("provider cooldown is active")
            atomic_write(marker, b"possible in-flight inference\n")
            release = False
            try:
                yield
                release = True
            except Exception as exc:
                # Unclassified exceptions can only be released by the operator.
                release = getattr(exc, "remote_uncertain", True) is False
                retry = getattr(exc, "retry_after", None)
                kind = getattr(exc, "kind", "")
                if kind in {"rate_limited", "overload", "overloaded", "provider_busy"}:
                    seconds = max(1, min(retry if isinstance(retry, (int, float)) else 30, 300))
                    atomic_write(cooldown, canonical({"until": time.time() + seconds}))
                raise
            finally:
                if release:
                    marker.unlink()
                    sync_dir(self.root)

    def verifier(self, deadline, cancel):
        return self._permit("verifier", deadline, cancel)

    def job(self, deadline, cancel):
        return self._permit("job", deadline, cancel)

    def clear(self):
        with lock(self.root / "inference.lock") as held:
            if not held:
                raise Backpressure("inference is still admitted")
            (self.root / "inference.pending").unlink(missing_ok=True)
            sync_dir(self.root)

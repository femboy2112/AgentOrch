"""Execute scoped tasks and promote exclusively verifier-checked artifacts."""
from __future__ import annotations

import difflib
import hashlib
import io
import os
import re
import stat
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from agy_orchestrator.core.agents.ollama_worker import (
    DEFAULT_MODEL,
    MAX_FILE,
    OllamaClient,
    SessionLimits,
    WorkerError,
    Workspace,
    load_cloud_key,
    run_session,
    tool_specs,
)

from .sandbox import BWRAP, PRLIMIT, PYTHON, Sandbox, VerifierUnavailable
from .spec import (
    MAX_SOURCE_BYTES,
    SHA256,
    Refused,
    Task,
    canonical,
    checked_path,
    digest,
    load_json,
    regular_bytes,
    source_files,
    tree_digest,
)
from .state import (
    TERMINAL,
    Backpressure,
    Cancelled,
    Uncertain,
    atomic_write,
    lock,
    sync_dir,
)

MAX_PATCH_BYTES = 4 * MAX_SOURCE_BYTES + 65536
MAX_RUN_SECONDS = 600
MAX_SESSIONS = 4
MAX_TOOL_EFFECTS = 64
POLICY = 1
MAX_CRITIQUE_BYTES = 16384
WORKER_LIMITS = SessionLimits(max_turns=8, max_calls=16, max_repairs=1,
                              max_output_tokens_per_turn=2048, max_requested_output_tokens=16384,
                              max_reported_tokens=98304, timeout=150)
STAGING_PREFIX = ".agentorch-"
WRITE_TEMP = re.compile(r"\.agentorch-[0-9a-f]{32}\Z")


def runtime_identity() -> str:
    """Fingerprint the strict implementation and the local verifier executables."""
    runtime = Path(__file__).resolve().parent
    package = runtime.parent
    paths = {
        name: runtime / f"{name}.py"
        for name in ("cli", "graph", "joined", "runtime", "sandbox", "spec", "state")
    }
    paths.update({
        "furnace": package / "execution" / "furnace.py",
        "entry": package.parent / "harness" / "__main__.py",
        "ollama": package / "core" / "agents" / "ollama_worker.py",
        "controller_python": Path(sys.executable),
        "verifier_python": Path(PYTHON),
        "bubblewrap": Path(BWRAP),
        "prlimit": Path(PRLIMIT),
    })
    files = {}
    for name, path in paths.items():
        checksum = hashlib.sha256()
        with path.open("rb") as stream:
            for data in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(data)
        files[name] = checksum.hexdigest()
    return digest(canonical({"files": files, "kernel": os.uname().release, "policy": POLICY}))


def snapshot(parent: Path, name: str, files: dict[str, bytes], paths) -> Path:
    target = parent / name
    if target.exists():
        raise Uncertain("snapshot already exists")
    with tempfile.TemporaryDirectory(dir=parent, prefix=STAGING_PREFIX) as staging:
        root = Path(staging) / "tree"
        root.mkdir(mode=0o700)
        for path in sorted(paths):
            leaf = root / path
            leaf.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path in files:
                atomic_write(leaf, files[path])
        for directory, _, _ in os.walk(root, topdown=False):
            sync_dir(Path(directory))
        os.rename(root, target)
        sync_dir(parent)
    return target


def inspect_tree(root: Path, paths) -> dict[str, bytes]:
    if not stat.S_ISDIR(root.lstat().st_mode):
        raise Uncertain("snapshot root changed")
    dirs = {parent.as_posix() for path in paths for parent in Path(path).parents}
    found = {}
    total = 0
    for directory, children, files in os.walk(root, followlinks=False):
        for child in children:
            leaf = Path(directory) / child
            if not stat.S_ISDIR(leaf.lstat().st_mode) or leaf.relative_to(root).as_posix() not in dirs:
                raise Uncertain("unexpected directory or symlink in snapshot")
        for file in files:
            leaf = Path(directory) / file
            path = leaf.relative_to(root).as_posix()
            if path not in paths:
                raise Uncertain("unexpected file in snapshot")
            raw = regular_bytes(leaf, MAX_FILE)
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Uncertain("snapshot contains invalid UTF-8") from exc
            total += len(raw)
            if total > MAX_SOURCE_BYTES:
                raise Refused("candidate exceeds tree byte budget")
            found[path] = raw
    return found


def _fingerprint(path: Path) -> str | None:
    try:
        return digest(regular_bytes(path, MAX_FILE))
    except FileNotFoundError:
        return None


class Router:
    """Exact path grants plus durable prepare/commit receipts for writes."""

    def __init__(self, journal, task, candidate, session, *, writable=True):
        self.journal = journal
        self.task = task
        self.candidate = candidate
        self.session = session
        self.root = journal.directory / candidate
        self.writable = writable

    def _save(self, effect, entry):
        effects = self.journal.get("effects", {})
        effects[effect] = entry
        self.journal.record("effect", {"effect_id": effect, **entry}, effects=effects)

    def _settle(self, effect, entry):
        after = _fingerprint(self.root / entry["path"])
        if after == entry["post_digest"]:
            sync_dir((self.root / entry["path"]).parent)
            state = "committed"
        elif after == entry["pre_digest"]:
            state = "aborted"
        else:
            raise Uncertain("write intent cannot be reconciled with candidate")
        self._save(effect, {**entry, "state": state})
        return state

    def recover(self):
        if not stat.S_ISDIR(self.root.lstat().st_mode):
            raise Uncertain("candidate directory changed")
        # The workspace is private and exclusively locked. A worker crash can
        # leave its known temp files, including the second link of a create.
        dirs = {self.root / Path(path).parent for path in self.task.writes}
        for directory in dirs:
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise Uncertain("candidate write directory changed")
            for leaf in directory.iterdir():
                if WRITE_TEMP.fullmatch(leaf.name) and stat.S_ISREG(leaf.lstat().st_mode):
                    leaf.unlink()
                    sync_dir(directory)
        for effect, entry in self.journal.get("effects", {}).items():
            if entry["candidate"] == self.candidate and entry["state"] == "prepared":
                self._settle(effect, entry)

    def __call__(self, call):
        name, args = call.name, call.arguments
        try:
            path = "." if name == "list_files" and args.get("path") == "." else checked_path(args.get("path"))
        except Refused:
            return {"ok": False, "error": "invalid scoped path"}
        with_root = Workspace(str(self.root), writable=self.writable)
        try:
            if name == "list_files":
                allowed = {parent.as_posix() for path in self.task.paths for parent in Path(path).parents}
                if path not in allowed:
                    return {"ok": False, "error": "directory is outside scope"}
                try:
                    return {"ok": True, "result": with_root.list_files(path)}
                except (OSError, WorkerError):
                    return {"ok": False, "error": "scoped directory unavailable"}
            if name == "read_file" and path in self.task.reads:
                try:
                    result = with_root.read_file(path)
                except (OSError, WorkerError, UnicodeError):
                    return {"ok": False, "error": "scoped file unavailable"}
                return {"ok": True, "result": result, "post_digest": result["sha256"]}
            if name == "write_file" and self.writable and path in self.task.writes:
                return self._write(with_root, call, path)
            return {"ok": False, "error": "capability denied for this role or path"}
        finally:
            with_root.close()

    def _write(self, workspace, call, path):
        content = call.arguments.get("content")
        before = call.arguments.get("expected_sha256")
        if (not isinstance(content, str) or "expected_sha256" not in call.arguments
                or (before is not None and (not isinstance(before, str) or not SHA256.fullmatch(before)))):
            return {"ok": False, "error": "invalid content or preimage"}
        raw = content.encode()
        if len(raw) > MAX_FILE:
            return {"ok": False, "error": "write exceeds file byte budget"}
        after = digest(raw)
        effect = digest(canonical([self.candidate, self.session, call.call_id]))
        receipts = self.journal.get("effects", {})
        previous = receipts.get(effect)
        entry = {"candidate": self.candidate, "path": path, "pre_digest": before,
                 "post_digest": after, "state": "prepared", "call_id": call.call_id,
                 "ordinal": previous["ordinal"] if previous else len(receipts)}
        if previous:
            if previous != {**entry, "state": previous["state"]}:
                raise Uncertain("a durable effect ID was reused for a different operation")
            state = self._settle(effect, entry) if previous["state"] == "prepared" else previous["state"]
            if state != "committed":
                return {"ok": False, "error": "previous write was aborted", "effect_id": effect}
        else:
            if len(receipts) >= MAX_TOOL_EFFECTS:
                return {"ok": False, "error": "job write budget exhausted"}
            if _fingerprint(self.root / path) != before:
                return {"ok": False, "error": "stale preimage", "pre_digest": before}
            if after == before:
                return {"ok": True, "result": {"sha256": after, "bytes": len(raw), "unchanged": True},
                        "pre_digest": before, "post_digest": after}
            files = inspect_tree(self.root, self.task.paths)
            if sum(len(content) for name, content in files.items() if name != path) + len(raw) > MAX_SOURCE_BYTES:
                return {"ok": False, "error": "candidate tree byte budget exhausted"}
            self._save(effect, entry)
            try:
                workspace.write_file(path, content, before)
            except (OSError, WorkerError):
                if self._settle(effect, entry) != "committed":
                    return {"ok": False, "error": "workspace rejected the operation", "effect_id": effect}
            else:
                if self._settle(effect, entry) != "committed":
                    raise Uncertain("completed write did not persist")
        return {"ok": True, "result": {"sha256": after, "bytes": len(raw)},
                "effect_id": effect, "pre_digest": before, "post_digest": after}


def _patch(base, result) -> bytes:
    output = []
    for path, new in sorted(result.items()):
        old = base.get(path)
        if old == new:
            continue
        output.append(f"diff --git a/{path} b/{path}\n".encode())
        if old is None:
            output.append(b"new file mode 100644\n")
            if not new:
                continue  # An empty addition has no unified diff hunks.
        output.extend(difflib.diff_bytes(
            difflib.unified_diff,
            [] if old is None else io.BytesIO(old).readlines(),
            io.BytesIO(new).readlines(),
            fromfile=b"/dev/null" if old is None else f"a/{path}".encode(),
            tofile=f"b/{path}".encode(),
        ))
    return b"".join(line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n"
                    for line in output)


def check_artifact(journal, info=None):
    info = journal.inspect() if info is None else info
    artifact = info["artifact"]
    if artifact is None:
        if info["status"] == "review_required":
            raise Uncertain("verification receipt is missing")
        return
    root = journal.directory
    try:
        raw = regular_bytes(root / "receipt.json", MAX_FILE)
        if digest(raw) != artifact["receipt_sha256"]:
            raise Uncertain("verification receipt changed")
        receipt = load_json(raw)
        scope = frozenset(checked_path(path) for path in receipt["scope"])
        actual = inspect_tree(root / "artifact", scope)
        if (tree_digest(actual) != artifact["tree_sha256"]
                or digest(regular_bytes(root / "artifact.diff", MAX_PATCH_BYTES)) != artifact["diff_sha256"]):
            raise Uncertain("artifact no longer matches its verification receipt")
        note = receipt.get("critique_sha256")
        if note is not None and digest(regular_bytes(root / "critique.txt", MAX_CRITIQUE_BYTES)) != note:
            raise Uncertain("critique note no longer matches its receipt")
    except (OSError, KeyError, Refused) as exc:
        raise Uncertain("artifact integrity could not be verified") from exc


class Run:
    def __init__(self, journal, admission, cancel, *, key_file=None):
        self.journal = journal
        self.key_file = key_file
        self.cloud_key = None
        self.admission = admission
        self.stop = lambda: cancel() or journal.cancelled()
        self.root = journal.directory

    def prepare(self, manifest):
        with lock(self.root / "run.lock") as held:
            if not held:
                raise Backpressure("run already has an active owner")
            self._open(manifest, start=False)
            return self.journal.inspect()

    def execute(self, manifest=None):
        with lock(self.root / "run.lock") as held:
            if not held:
                raise Backpressure("run already has an active owner")
            task, deadline = self._open(manifest)
            if self.journal.get("status") in TERMINAL:
                check_artifact(self.journal)
                return self.journal.inspect()
            previous = self.journal.get("status")
            if previous in {"admitted", "running", "verifying"}:
                self.journal.status("interrupted", previous=previous)
            try:
                if task.route is not None:
                    self.cloud_key = self._load_key(task)
                with self.admission.job(deadline, self.stop):
                    self.journal.status("admitted")
                    self._work(task, deadline)
            except Cancelled:
                if self.journal.cancelled():
                    self.journal.status("cancelled")
                else:
                    self.journal.status("interrupted", error="local_shutdown")
            except Backpressure:
                self.journal.status("waiting_for_provider", error="admission_or_cooldown")
            except Uncertain:
                self.journal.status("unknown_effect", error="effect_reconciliation_required")
            except VerifierUnavailable as exc:
                self.journal.status("blocked", error=str(exc))
            except Refused as exc:
                self.journal.status("blocked", error=str(exc))
            except WorkerError as exc:
                if self.journal.cancelled():
                    self.journal.status("cancelled", remote_uncertain=exc.remote_uncertain)
                elif self.stop():
                    self.journal.status("interrupted", remote_uncertain=exc.remote_uncertain)
                elif exc.remote_uncertain:
                    self.journal.status("unknown_effect", error=exc.kind)
                elif exc.kind in {"rate_limited", "overloaded", "unavailable"}:
                    self.journal.status("waiting_for_provider", error=exc.kind)
                elif exc.kind in {"authorization", "discovery", "model_unavailable", "capability", "tls"}:
                    self.journal.status("blocked", error=exc.kind)
                else:
                    self.journal.status("failed", error=exc.kind)
            return self.journal.inspect()

    def _open(self, manifest, *, start=True):
        pinned = self.journal.get("pins")
        path = self.root / "manifest.json"
        if manifest is None:
            if pinned is None and not path.exists():
                raise Refused("run has no durable manifest")
            manifest = regular_bytes(path, 65536)
        task = Task.parse(manifest)
        if task.id != self.root.name or self.root.is_relative_to(task.repository):
            raise Refused("run identity differs or state is inside the source checkout")
        if any(self.root.parent in oracle.path.parents
               for oracle in (task.oracle, *(node.oracle for node in task.graph))):
            raise Refused("oracle may not live in the state workspace")
        pins = {"manifest": task.manifest_digest, "oracle": task.oracle.sha256,
                "commit": task.commit, "policy": POLICY, "model": DEFAULT_MODEL,
                "runtime_sha256": runtime_identity()}
        if pinned is None:
            atomic_write(path, manifest)
            self.journal.record("created", pins, pins=pins, status="queued", created=time.time())
        elif pinned != pins:
            raise Refused("task source, oracle, model or verifier runtime changed")
        expires = self.journal.get("expires")
        if expires is None and start and self.journal.get("status") not in TERMINAL:
            expires = time.time() + MAX_RUN_SECONDS
            self.journal.record("started", {"expires": expires}, expires=expires)
        remaining = MAX_RUN_SECONDS if expires is None else expires - time.time()
        return task, time.monotonic() + max(0, min(MAX_RUN_SECONDS, remaining))

    def _load_key(self, task):
        if self.key_file is not None:
            where = Path(self.key_file).resolve()
            if where.is_relative_to(task.repository) or where.is_relative_to(self.root.parent):
                raise Refused("the cloud key file may not be inside the source checkout or run state")
        return load_cloud_key(self.key_file)

    def _check_verifier_environment(self, sandbox, deadline):
        identity = sandbox.environment_identity(deadline, self.stop)
        before = self.journal.get("verifier_mount_sha256")
        if before is None:
            if self.journal.get("baseline") is not None:
                raise Uncertain("verification checkpoint has no system mount identity")
            self.journal.record("verifier_environment", {"verifier_mount_sha256": identity},
                                verifier_mount_sha256=identity)
        elif before != identity:
            raise Refused("verifier system mounts changed since the first check")

    def _verify(self, name, task, sandbox, deadline, *, checkpoint):
        tree = self.root / name
        before = tree_digest(inspect_tree(tree, task.paths))
        runtime_sha256 = self.journal.get("pins")["runtime_sha256"]
        mount_sha256 = self.journal.get("verifier_mount_sha256")
        previous = self.journal.get(checkpoint)
        if previous is not None:
            if (previous.get("runtime_sha256") != runtime_sha256
                    or previous.get("verifier_mount_sha256") != mount_sha256
                    or previous.get("oracle_sha256") != task.oracle.sha256
                    or previous["tree_sha256"] != before):
                raise Uncertain("verification checkpoint no longer matches the snapshot")
            return previous
        self.journal.status("verifying", phase=name)
        started = time.monotonic()
        with self.admission.verifier(deadline, self.stop):
            receipt = sandbox.verify(tree, task.oracle, deadline, self.stop)
        if tree_digest(inspect_tree(tree, task.paths)) != before:
            raise Uncertain("verified snapshot changed during the verifier")
        receipt.update(tree_sha256=before, phase=name, runtime_sha256=runtime_sha256,
                       verifier_mount_sha256=mount_sha256,
                       elapsed_ms=int((time.monotonic() - started) * 1000))
        self.journal.record("verification", receipt, **{checkpoint: receipt})
        return receipt

    def _session(self, task, candidate, deadline, *, repair=False, writable=True, objective=None,
                 completion_checkpoint, retain_answer=False, recovery=None):
        pending = self.journal.get("pending_session")
        if pending is not None:
            if (not writable or recovery is None or pending["candidate"] != candidate
                    or pending["checkpoint"] != completion_checkpoint):
                raise Uncertain("previous session needs operator reconciliation")
            if (self.admission.root / "inference.pending").exists():
                raise Uncertain("previous inference may still be running")
            base, sandbox, verification_checkpoint = recovery
            Router(self.journal, task, candidate, pending["attempt"]).recover()
            actual = self._validate_candidate(task, candidate, base)
            if actual == base:
                raise Uncertain("interrupted session has no verified effect")
            verdict = self._verify(candidate, task, sandbox, deadline, checkpoint=verification_checkpoint)
            if not verdict["green"]:
                raise Uncertain("interrupted session did not produce a verified effect")
            self.journal.record("session_reconciled", pending, pending_session=None,
                                **{completion_checkpoint: True})
            return None
        attempt = self.journal.get("sessions", 0) + 1
        if attempt > MAX_SESSIONS:
            raise Refused("durable session budget exhausted")
        router = Router(self.journal, task, candidate, attempt, writable=writable)
        if writable:
            router.recover()
        if (self.admission.root / "inference.pending").exists():
            raise Uncertain("previous inference may still be running")
        self.journal.record("session_started", {"attempt": attempt, "candidate": candidate},
                            sessions=attempt)
        self.journal.status("running", candidate=candidate, attempt=attempt)

        def on_event(kind, detail):
            if kind == "capability":
                pinned = self.journal.get("capability")
                if pinned is not None and detail != pinned:
                    raise Refused("daemon/model capabilities changed since admission")
                self.journal.record("capability", detail, capability=detail)
            elif kind == "turn_intent":
                pending = {"candidate": candidate, "checkpoint": completion_checkpoint,
                           "attempt": attempt, "turn": detail["number"]}
                self.journal.record(kind, pending, pending_session=pending)
            else:
                self.journal.record(kind, {"attempt": attempt, **detail})

        prompt = (objective or task.objective) + "\n\nScoped workspace files: "
        prompt += ", ".join(sorted(task.paths))
        if writable:
            prompt += ". Writable files: " + ", ".join(sorted(task.writes))
        if repair:
            prompt += "\nThe independent oracle stayed red. Reinspect the current files and repair the task."
        client = OllamaClient(task.port, cancel=self.stop, admission=self.admission.request,
                              cloud_key=self.cloud_key)
        validator = (lambda answer: len(answer.encode()) <= MAX_CRITIQUE_BYTES) if retain_answer else None
        result = run_session(prompt, router, client=client, tools=tool_specs(writable),
                             limits=WORKER_LIMITS, deadline=deadline, on_event=on_event,
                             final_validator=validator)
        completion = result.answer if retain_answer else True
        self.journal.record("session_completed", {"attempt": attempt, "candidate": candidate,
                                                  "usage": result.usage, "turns": result.turns},
                            pending_session=None, **{completion_checkpoint: completion})
        return result.answer

    def _validate_candidate(self, task, name, base):
        actual = inspect_tree(self.root / name, task.paths)
        expected = {path: digest(raw) for path, raw in base.items()}
        entries = sorted(self.journal.get("effects", {}).values(), key=lambda e: e["ordinal"])
        for entry in entries:
            if entry["candidate"] == name and entry["state"] == "committed":
                expected[entry["path"]] = entry["post_digest"]
        if expected != {path: digest(raw) for path, raw in actual.items()}:
            raise Uncertain("candidate differs from the base and committed effects")
        return actual

    def _work(self, task, deadline):
        base = source_files(task, deadline=deadline, cancel=self.stop)
        baseline = self.journal.get("baseline")
        if baseline is not None and baseline["tree_sha256"] != tree_digest(base):
            raise Uncertain("pinned source tree changed")
        sandbox = Sandbox(self.root, deadline=deadline, cancel=self.stop)
        self._check_verifier_environment(sandbox, deadline)
        sandbox.probe(deadline=deadline, cancel=self.stop)
        if baseline is None and not (self.root / "baseline").exists():
            snapshot(self.root, "baseline", base, task.paths)
        if inspect_tree(self.root / "baseline", task.paths) != base:
            raise Uncertain("baseline snapshot differs from the pinned Git objects")
        baseline = self._verify("baseline", task, sandbox, deadline, checkpoint="baseline")
        if baseline["green"]:
            self.journal.status("failed", error="oracle_green_on_baseline")
            return
        if task.graph:
            from .graph import run_graph

            run_graph(self, task, base, sandbox, deadline)
            return
        results = self.journal.get("candidates", {})
        for i in range(2 if task.mode == "vote" else 1):
            name = f"candidate-{i}"
            if name in results:
                continue
            if not (self.root / name).exists():
                snapshot(self.root, name, base, task.paths)
            for attempt in range(2 if task.mode == "feedback" else 1):
                checkpoint = f"worked-{name}-{attempt}"
                if not self.journal.get(checkpoint):
                    Router(self.journal, task, name, 0).recover()
                    self._validate_candidate(task, name, base)
                    self._session(task, name, deadline, repair=attempt > 0,
                                  completion_checkpoint=checkpoint,
                                  recovery=(base, sandbox, f"verified-{checkpoint}"))
                actual = self._validate_candidate(task, name, base)
                if actual != base:
                    verdict = self._verify(name, task, sandbox, deadline, checkpoint=f"verified-{checkpoint}")
                else:
                    verdict = {"green": False, "tree_sha256": tree_digest(actual), "error": "no_change"}
                if verdict["green"]:
                    break
            results[name] = verdict
            self.journal.record("candidate", {"name": name, **verdict}, candidates=results)
        winners = sorted(name for name, verdict in results.items() if verdict["green"])
        if not winners:
            self.journal.status("failed", error="no_independently_verified_candidate")
            return
        self._promote(task, base, winners[0], results[winners[0]], sandbox, deadline)

    def _promote(self, task, base, candidate, selected, sandbox, deadline):
        actual = self._validate_candidate(task, candidate, base)
        if tree_digest(actual) != selected["tree_sha256"]:
            raise Uncertain("selected candidate no longer matches verification receipt")
        self._finalize(task, base, actual, selected, sandbox, deadline)

    def _promote_graph(self, task, base, merged, sandbox, deadline, *, nodes):
        self._finalize(task, base, merged, {"nodes": nodes, "tree_sha256": tree_digest(merged)},
                       sandbox, deadline)

    def _finalize(self, task, base, actual, selected, sandbox, deadline):
        if not (self.root / "artifact").exists():
            snapshot(self.root, "artifact", actual, task.paths)
        if inspect_tree(self.root / "artifact", task.paths) != actual:
            raise Uncertain("promotion snapshot differs from the selected candidate")
        final = self._verify("artifact", task, sandbox, deadline, checkpoint="verified-artifact")
        if not final["green"]:
            self.journal.status("failed", error="final_tree_verification_failed")
            return
        node_checks = {}
        for node in task.graph:
            node_task = replace(task, oracle=node.oracle)
            check = self._verify("artifact", node_task, sandbox, deadline, checkpoint=f"joined-{node.id}")
            if not check["green"]:
                self.journal.status("failed", error="joined_node_verification_failed", node=node.id)
                return
            node_checks[node.id] = check
        critique_sha256 = None
        if task.critique:
            note = self.journal.get("critique")
            if note is None:
                note = self._session(
                    task, "artifact", deadline, writable=False, retain_answer=True,
                    completion_checkpoint="critique",
                    objective=("Review the independently checked workspace for correctness and "
                               "explain any residual concerns. Give observations only. Task: " + task.objective),
                )
            raw_note = note.encode()
            atomic_write(self.root / "critique.txt", raw_note)
            critique_sha256 = digest(raw_note)
        if self.stop():
            raise Cancelled("cancelled before artifact promotion")
        if tree_digest(inspect_tree(self.root / "artifact", task.paths)) != final["tree_sha256"]:
            raise Uncertain("final tree changed after verification")
        self._check_verifier_environment(sandbox, deadline)
        if runtime_identity() != self.journal.get("pins")["runtime_sha256"]:
            raise Refused("verifier executable or runtime changed before artifact promotion")
        patch = _patch(base, actual)
        atomic_write(self.root / "artifact.diff", patch)
        receipt = {"schema": 1, "id": task.id, "status": "review_required", "commit": task.commit,
                   "model": self.journal.get("capability"), "manifest_sha256": task.manifest_digest,
                   "runtime_sha256": self.journal.get("pins")["runtime_sha256"],
                   "verifier_mount_sha256": self.journal.get("verifier_mount_sha256"),
                   "baseline": self.journal.get("baseline"), "candidate": selected,
                   "final": final, "joined_nodes": node_checks, "diff_sha256": digest(patch),
                   "critique_sha256": critique_sha256,
                   "scope": sorted(task.paths),
                   "files": {path: digest(raw) for path, raw in sorted(actual.items())},
                   "changed": sorted(path for path in actual if actual[path] != base.get(path))}
        raw = canonical(receipt) + b"\n"
        atomic_write(self.root / "receipt.json", raw)
        artifact = {"tree_sha256": final["tree_sha256"], "receipt_sha256": digest(raw),
                    "diff_sha256": digest(patch)}
        self.journal.promote(artifact)

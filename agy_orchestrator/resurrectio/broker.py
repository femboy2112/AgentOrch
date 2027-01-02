"""The scoped broker: one pending graph proposal, checked against an operator grant and sent once.

One command makes one step through the existing handoff and FurnaceAdapter, and exits. It keeps no
queue and waits for nothing: the operator runs it again while the job runs."""
from __future__ import annotations

import contextlib
import os
import pwd
import signal
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from agy_orchestrator.execution import furnace
from agy_orchestrator.execution.furnace_handoff import (
    LABEL,
    Grant,
    operation_id,
    permit_cancel,
    recover_binding,
    submission_binding,
)

from .joined import (
    INTENT,
    MAX_ATTEMPTS,
    PENDING,
    PROFILES,
    PROPOSAL,
    SETTLED,
    WAITING,
    candidate_commit,
    checked_tree,
)
from .spec import COMMIT, Refused, Task, digest, load_json, regular_bytes, source_files
from .state import Backpressure, Journal, Uncertain, lock, private_dir

GRANT_FIELDS = {"schema", "grant_id", "principal", "campaign", "furnace_principal", "client_checkout",
                "state_dir", "repository", "commit", "profile", "count", "expires_at"}
MAX_COUNT = 8
CANCEL_SECONDS = 600
ENDED = {"collected_review_required", "task_failed", "infrastructure_failed", "cancelled", "interrupted",
         "collection_mismatch"}


@dataclass(frozen=True)
class JobGrant:
    """What the operator allows: jobs for one repository at one base commit, under one profile."""

    grant_id: str
    principal: str
    campaign: str
    furnace_principal: str
    client_checkout: Path
    state_dir: Path
    repository: Path
    commit: str
    profile: str
    count: int
    expires_at: int
    sha256: str

    @classmethod
    def parse(cls, raw: bytes) -> JobGrant:
        data = load_json(raw)
        if set(data) != GRANT_FIELDS or data["schema"] != 1:
            raise Refused("invalid job grant fields")
        labels = [data[name] for name in ("grant_id", "principal", "campaign")]
        roots = [data[name] for name in ("client_checkout", "state_dir", "repository")]
        if not all(isinstance(value, str) and LABEL.fullmatch(value) for value in labels):
            raise Refused("invalid job grant identity")
        if not all(isinstance(value, str) and Path(value).is_absolute() and str(Path(value).resolve()) == value
                   for value in roots):
            raise Refused("job grant paths must be absolute and canonical")
        if (not furnace.hex_value(data["furnace_principal"], 16)
                or not isinstance(data["commit"], str) or not COMMIT.fullmatch(data["commit"])
                or not isinstance(data["profile"], str) or data["profile"] not in PROFILES
                or type(data["count"]) is not int or not 1 <= data["count"] <= MAX_COUNT
                or type(data["expires_at"]) is not int or data["expires_at"] <= 0):
            raise Refused("invalid job grant scope")
        client, state, repository = (Path(value) for value in roots)
        return cls(data["grant_id"], data["principal"], data["campaign"], data["furnace_principal"],
                   client, state, repository, data["commit"], data["profile"], data["count"],
                   data["expires_at"], digest(raw))


def load_grant(path: Path) -> JobGrant:
    info = path.lstat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Refused("the job grant must be private to the operator")
    return JobGrant.parse(regular_bytes(path, 16384))


def principal_name() -> str:
    """The caller is the operating system account, never a word from a file or a flag."""
    return pwd.getpwuid(os.getuid()).pw_name


def _revocation(grant: JobGrant) -> Path:
    return grant.state_dir / "revoked" / grant.grant_id


def revoke(grant: JobGrant, *, principal: str) -> dict:
    """No further send under this grant ID. It takes no lock, so it works while a step is waiting."""
    if principal != grant.principal:
        raise Refused("wrong principal for this grant")
    furnace.private_directory(grant.state_dir)
    path = _revocation(grant)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    furnace.save_record(path, {"revoked": True})
    furnace.sync_directory(grant.state_dir)
    return {"status": "revoked", "grant_id": grant.grant_id}


def _consume(grant: JobGrant, operation: str) -> None:
    """Count an operation before it is prepared. Trying the same one again costs nothing."""
    path = grant.state_dir / "grants" / f"{grant.grant_id}.json"
    private_dir(path.parent)
    try:
        ledger = furnace.decode(furnace.file_bytes(path, furnace.MAX_JSON))
    except FileNotFoundError:
        ledger = {"grant_sha256": grant.sha256, "used": []}
    if ledger["grant_sha256"] != grant.sha256:
        raise Refused("a different grant already used this grant ID")
    if operation not in ledger["used"]:
        if len(ledger["used"]) >= grant.count:
            raise Refused("job grant count is exhausted")
        ledger["used"].append(operation)
        furnace.save_record(path, ledger)
        furnace.sync_directory(grant.state_dir)


@contextlib.contextmanager
def _held(state: Path, run_id: str, grant: JobGrant, principal: str):
    """The run and the grant's state, each under its lock, so no graph or second broker moves them."""
    if principal != grant.principal:
        raise Refused("wrong principal for this grant")
    furnace.private_directory(grant.state_dir)
    for other in (state, grant.repository):
        if grant.state_dir.is_relative_to(other) or other.is_relative_to(grant.state_dir):
            raise Refused("broker state must be separate from run state and source")
    with Journal(state, run_id) as journal, lock(journal.directory / "run.lock") as run_held, \
            lock(grant.state_dir / "broker.lock") as broker_held:
        if not run_held or not broker_held:
            raise Backpressure("the run or the grant state is in use")
        yield journal


def _pending(journal, grant: JobGrant):
    """The proposal the graph waits on, checked against the manifest and then the grant."""
    pending = journal.get(PENDING)
    if pending is None:
        return None
    task = Task.parse(regular_bytes(journal.directory / "manifest.json", 65536))
    pins = journal.get("pins")
    if task.id != journal.directory.name or pins is None or task.manifest_digest != pins["manifest"]:
        raise Refused("run manifest differs from the pinned task")
    node = next((entry for entry in task.graph if entry.id == pending["node"]), None)
    if node is None or node.furnace is None:
        raise Refused("pending proposal names no Furnace node")
    record = journal.get(PROPOSAL.format(node.id, pending["attempt"]))
    tree = checked_tree(task, node, record, source_files(task))
    if grant.repository != task.repository:
        raise Refused("job grant is for another repository")
    if grant.commit != task.commit:
        raise Refused("job grant is for another commit")
    if grant.profile != node.furnace:
        raise Refused("job grant is for another profile")
    return task, node, record, tree


def _candidate_repository(journal, task, node, record) -> tuple[Path, str]:
    target = journal.directory / f"candidate-{node.id}-{record['attempt']}"
    files = {path: text.encode() for path, text in record["files"].items()}
    with tempfile.TemporaryDirectory(dir=journal.directory, prefix=".agentorch-") as scratch:
        built = Path(scratch) / "repo"
        commit = candidate_commit(built, task.repository, task.commit, files)
        if not target.exists():
            os.rename(built, target)
            furnace.sync_directory(journal.directory)
    if furnace.git(target, "rev-parse", "refs/heads/candidate").decode().strip() != commit:
        raise Uncertain("the candidate repository changed")
    return target, commit


def _handoff_grant(intent: dict) -> Grant:
    """The one-operation grant of the existing handoff, rebuilt from the durable intent."""
    return Grant(furnace.Operation.load(intent["operation"]), intent["campaign"], intent["task"],
                 intent["node"], intent["attempt"], intent["principal"], intent["furnace_principal"],
                 intent["repository_id"], intent["source_sha256"], intent["verifier_sha256"],
                 intent["expires_at"])


def _new_intent(journal, grant: JobGrant, task, node, record) -> dict:
    """Authorize one new operation and make it durable before anything is prepared or sent."""
    repository, commit = _candidate_repository(journal, task, node, record)
    labels = {"campaign": grant.campaign, "task": "t" + digest(task.id.encode())[:32],
              "node": "n" + digest(node.id.encode())[:32], "attempt": record["attempt"],
              "principal": grant.principal}
    profile = PROFILES[grant.profile]
    job_id = operation_id(labels["principal"], labels["campaign"], labels["task"], labels["node"],
                          labels["attempt"])
    config = {"schema": 1, "client_checkout": str(grant.client_checkout), "state_dir": str(grant.state_dir),
              "repo": str(repository), "commit": commit, "job_id": job_id, **profile}
    with tempfile.TemporaryDirectory(dir=grant.state_dir, prefix="seal-") as scratch:
        _, source = furnace.seal_source(furnace.Operation.load(config), Path(scratch))
    intent = {**labels, "operation": config, "furnace_principal": grant.furnace_principal,
              "repository_id": "r" + digest(str(task.repository).encode())[:32],
              "source_sha256": source["archive_sha256"], "verifier_sha256": node.oracle.sha256,
              "expires_at": grant.expires_at, "grant_id": grant.grant_id, "grant_sha256": grant.sha256}
    _consume(grant, job_id)
    journal.record("furnace_intent", {"node": node.id, "attempt": record["attempt"], "operation_id": job_id,
                                      "commit": commit, "grant_id": grant.grant_id},
                   **{INTENT.format(node.id, record["attempt"]): intent})
    return intent


def _may_send(journal, grant: JobGrant) -> None:
    """Everything that can stop a send. The same checks run again after the client says ready."""
    if journal.cancelled() or journal.get("status") != WAITING:
        raise Refused("the graph is not waiting for this job: cancelled, finished or interrupted")
    if os.path.lexists(_revocation(grant)):
        raise Refused("job grant is revoked")
    if not time.time() < grant.expires_at:
        raise Refused("job grant has expired")
    expires = journal.get("expires")
    if expires is None or not time.time() < expires:
        raise Refused("run deadline has passed: its result could no longer be judged")


class _LastCheck:
    """The client, with the send checks repeated right before the adapter records its send intent."""

    def __init__(self, client, check):
        self.client, self.check = client, check
        self.supports_admission_cutoff = getattr(client, "supports_admission_cutoff", False)

    def __call__(self, args):
        reply = self.client(args)
        if args[0] == "ready":
            self.check()
        return reply


def _require_counted(state_dir: Path, intent: dict) -> None:
    """The grant counts an operation before the journal records it. So a folder whose count lacks a recorded one
    is not the folder that counted it, or not all of it: emptied, moved or unmounted. It says nothing of what was
    sent, counted or revoked."""
    ledger = state_dir / "grants" / f"{intent['grant_id']}.json"
    try:
        counted = intent["operation"]["job_id"] in furnace.decode(furnace.file_bytes(ledger, furnace.MAX_JSON))["used"]
    except FileNotFoundError:
        counted = False
    if not counted:
        raise Uncertain("the grant state does not hold an operation this run recorded: is its disk mounted? "
                        "It may have been sent")


def _require_whole_state(journal, grant: JobGrant, task) -> None:
    """Before a send: every operation this run recorded under this grant, not only the one in hand."""
    for node in task.graph:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            intent = journal.get(INTENT.format(node.id, attempt))
            if intent is not None and intent["grant_id"] == grant.grant_id:
                _require_counted(grant.state_dir, intent)


def _sent(intent: dict) -> bool:
    """The adapter writes this record before it launches a send, so without it nothing was sent. That holds only
    in the folder that counted the operation."""
    op = furnace.Operation.load(intent["operation"])
    if os.path.lexists(op.state_dir / f"{op.job_id}.json"):
        return True
    _require_counted(op.state_dir, intent)
    return False


def _settle(journal, node_id: str, attempt: int, intent: dict | None, result: dict) -> dict:
    settlement = {"status": result["status"], "reason": result.get("reason"),
                  "receipt_sha256": result.get("receipt_sha256")}
    if intent is not None:
        settlement.update(operation=intent["operation"], operation_id=intent["operation"]["job_id"],
                          commit=intent["operation"]["commit"])
    else:  # cancelled before there was anything to send: the graph still wants the commit
        settlement["commit"] = result["commit"]
    journal.record("furnace_settled", {"node": node_id, "attempt": attempt, "status": settlement["status"],
                                       "reason": settlement["reason"],
                                       "receipt_sha256": settlement["receipt_sha256"]},
                   **{SETTLED.format(node_id, attempt): settlement})
    return {"status": "settled", "job": settlement["status"], "reason": settlement["reason"]}


def _reconcile(journal, node_id, attempt, intent, client, binding) -> dict:
    """Read back the one operation sent: status, then a checked collect once it has ended."""
    op = furnace.Operation.load(intent["operation"])
    result = furnace.run(op, "collect", client, binding=binding)
    # A receipt that did not come down is asked for again. For a failed job it decides whether a repair
    # may follow; a job that is not judged needs none.
    again = result.get("reason") == "checked_collect_failed" or (
        result["status"] == "task_failed" and result.get("reason") == "no_collected_receipt")
    if result.get("refusal") or (result["status"] in ENDED and not again):
        return _settle(journal, node_id, attempt, intent, result)
    return {"status": "waiting", "job": result["status"], "reason": result.get("reason"),
            "operation_id": op.job_id}


def step(state: Path, run_id: str, grant: JobGrant, *, principal: str, client=None) -> dict:
    with _held(state, run_id, grant, principal) as journal:
        found = _pending(journal, grant)
        if found is None:
            return {"status": "idle"}
        task, node, record, _tree = found
        attempt = record["attempt"]
        settled = journal.get(SETTLED.format(node.id, attempt))
        if settled is not None:
            return {"status": "settled", "job": settled["status"], "reason": settled["reason"]}
        intent = journal.get(INTENT.format(node.id, attempt))
        if intent is not None and _sent(intent):
            # Reconciliation needs no live grant: revoking or expiry stops sends, not reading back.
            handoff = _handoff_grant(intent)
            client = client or furnace.ToadRemote(handoff.operation)
            return _reconcile(journal, node.id, attempt, intent, client,
                              recover_binding(handoff, principal=principal))
        _require_whole_state(journal, grant, task)
        _may_send(journal, grant)
        # A client that cannot send is refused before anything is counted or recorded for it.
        client = client or furnace.ToadRemote(grant)
        furnace.require(getattr(client, "supports_admission_cutoff", False) is True,
                        "reviewed_admission_cutoff_required")
        if intent is None:
            intent = _new_intent(journal, grant, task, node, record)
        elif intent["grant_sha256"] != grant.sha256:
            raise Refused("the grant changed after this operation was recorded")
        handoff = _handoff_grant(intent)
        binding = submission_binding(furnace.encode(handoff.proposal_fields()), handoff,
                                     principal=principal, now=int(time.time()))
        furnace.run(handoff.operation, "submit", _LastCheck(client, lambda: _may_send(journal, grant)),
                    binding=binding)
        return _reconcile(journal, node.id, attempt, intent, client, binding)


def cancel(state: Path, run_id: str, grant: JobGrant, *, principal: str, client=None) -> dict:
    """Stop the pending job: settle one never sent, or cancel the one that was, under its own ID."""
    with _held(state, run_id, grant, principal) as journal:
        found = _pending(journal, grant)
        if found is None:
            return {"status": "idle"}
        task, node, record, _tree = found
        attempt = record["attempt"]
        if journal.get(SETTLED.format(node.id, attempt)) is not None:
            return {"status": "idle"}
        intent = journal.get(INTENT.format(node.id, attempt))
        if intent is None or not _sent(intent):
            _, commit = _candidate_repository(journal, task, node, record)
            return _settle(journal, node.id, attempt, None,
                           {"status": "cancelled", "reason": "cancelled_before_send", "commit": commit})
        handoff = _handoff_grant(intent)
        binding = recover_binding(handoff, principal=principal)
        now = int(time.time())
        permit = (None if now < handoff.expires_at else
                  permit_cancel(handoff, principal=principal, now=now, expires_at=now + CANCEL_SECONDS))
        client = client or furnace.ToadRemote(handoff.operation)
        furnace.run(handoff.operation, "cancel", client, binding=binding, cancel_permit=permit)
        return _reconcile(journal, node.id, attempt, intent, client, binding)


@contextlib.contextmanager
def _interruptible():
    """A kill or a closed terminal reaches the adapter as an interrupt, so it kills its client. That client
    has its own session: left running, it could place the job after the broker and its locks are gone."""
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    previous = {number: signal.signal(number, interrupt) for number in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def command(state: Path, action: str, grant_path: Path, run_id: str | None) -> tuple[int, dict]:
    """The operator's command line. The client is always the pinned adapter client."""
    try:
        with _interruptible():
            grant = load_grant(grant_path)
            if action == "revoke":
                return 0, revoke(grant, principal=principal_name())
            result = (step if action == "step" else cancel)(state, run_id, grant, principal=principal_name())
    except furnace.FurnaceError as exc:
        return 1, {"status": exc.status, "reason": exc.reason}
    except (subprocess.SubprocessError, tarfile.TarError, KeyboardInterrupt):
        return 1, {"status": "unavailable", "reason": "local_operation_interrupted_or_unreadable"}
    return int(result["status"] not in {"idle", "settled", "waiting"}), result

"""Record an operator-approved Furnace proposal without sending it."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
from dataclasses import dataclass

from .furnace import (
    CATALOG_SHA256,
    MAX_JSON,
    TOADSTOOL_COMMIT,
    CancelPermit,
    FurnaceError,
    Operation,
    SubmissionBinding,
    cancel_permit_path,
    decode,
    encode,
    file_bytes,
    hex_value,
    private_directory,
    require,
    save_record,
    sync_directory,
)

MAX_PROPOSAL_BYTES = 16_384
LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
# A job may wait two hours in line and then run half an hour. A cancel permit does not need to live longer.
MAX_CANCEL_SECONDS = 4 * 3600


def digest(fields: dict) -> str:
    return hashlib.sha256(encode(fields)).hexdigest()


def operation_id(principal: str, campaign: str, task: str, node: str, attempt: int) -> str:
    """Bind one Furnace ID to one controller task attempt."""
    return digest({
        "namespace": "furnace-handoff-v1",
        "principal": principal,
        "campaign": campaign,
        "task": task,
        "node": node,
        "attempt": attempt,
    })[:32]


@dataclass(frozen=True)
class Grant:
    """Trusted controller inputs held outside the proposal and worker process."""

    operation: Operation
    campaign: str
    task: str
    node: str
    attempt: int
    principal: str
    furnace_principal: str
    repository_id: str
    source_sha256: str
    verifier_sha256: str
    expires_at: int

    def __post_init__(self) -> None:
        labels = (self.campaign, self.task, self.node, self.principal, self.repository_id)
        require(all(isinstance(label, str) and LABEL.fullmatch(label) for label in labels),
                "invalid_handoff_identity")
        require(type(self.attempt) is int and 1 <= self.attempt <= 100, "invalid_attempt")
        require(type(self.expires_at) is int and self.expires_at > 0, "invalid_expiration")
        require(self.operation.job_id == operation_id(
            self.principal, self.campaign, self.task, self.node, self.attempt,
        ), "operation_id_does_not_match_attempt")
        require(hex_value(self.furnace_principal, 16), "invalid_furnace_principal")
        require(hex_value(self.source_sha256, 64) and hex_value(self.verifier_sha256, 64),
                "invalid_handoff_digest")

    def proposal_fields(self) -> dict:
        op = self.operation
        scope = {
            "schema": 1,
            "campaign": self.campaign,
            "task": self.task,
            "node": self.node,
            "attempt": self.attempt,
            "operation_id": op.job_id,
            "repository_id": self.repository_id,
            "commit": op.commit,
            "source_sha256": self.source_sha256,
            "client_commit": TOADSTOOL_COMMIT,
            "catalog_sha256": CATALOG_SHA256,
            "recipe": op.recipe,
            "params": dict(op.params),
            "wall_seconds": op.wall_seconds,
            "required_outputs": list(op.required_outputs),
            "verifier_sha256": self.verifier_sha256,
            "custody": "verified_nas",
        }
        return {
            **scope,
            "grant_sha256": digest({
                "scope": scope,
                "principal": self.principal,
                "furnace_principal": self.furnace_principal,
                "expires_at": self.expires_at,
                "operation_pin": op.intent(),
            }),
        }


@contextlib.contextmanager
def record_lock(op: Operation):
    """The adapter's own lock: no record changes while it sends or reconciles this state folder."""
    lock_fd = os.open(op.state_dir / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise FurnaceError("busy", "handoff_record_in_progress") from None
        yield


def prepare_handoff(raw: bytes, grant: Grant, *, principal: str, now: int) -> dict:
    """Persist the approved binding. A later broker rechecks authority and sealed source."""
    require(type(now) is int and 0 <= now < grant.expires_at, "expired_handoff_grant")
    require(principal == grant.principal, "wrong_handoff_principal")
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_PROPOSAL_BYTES,
            "proposal_size_outside_limit")
    expected = grant.proposal_fields()
    try:
        matches = encode(decode(raw)) == encode(expected)
    except FurnaceError:
        raise
    except (ValueError, RecursionError) as exc:
        raise FurnaceError("blocked", "invalid_handoff_json") from exc
    require(matches, "proposal_conflicts_with_grant")
    record = prepared_record(grant, expected)

    op = grant.operation
    require(op.state_dir.is_dir() and op.state_dir.resolve() == op.state_dir,
            "existing_canonical_state_directory_required")
    private_directory(op.state_dir)
    handoffs = op.state_dir / "handoffs"
    private_directory(handoffs)
    sync_directory(op.state_dir)
    with record_lock(op):
        intent_path = op.state_dir / f"{op.job_id}.json"
        try:
            intent = decode(file_bytes(intent_path, MAX_PROPOSAL_BYTES))
        except FileNotFoundError:
            pass
        else:
            require(intent.get("handoff_sha256") == record["proposal_sha256"]
                    and intent.get("intent_sha256") == op.intent(), "operation_already_in_use")
        path = handoffs / f"{op.job_id}.json"
        try:
            saved = file_bytes(path, MAX_PROPOSAL_BYTES + 512)
        except FileNotFoundError:
            save_record(path, record)
        else:
            require(saved == encode(record), "handoff_identity_collision")
    return record


def prepared_record(grant: Grant, scope: dict) -> dict:
    return {
        "status": "prepared",
        "proposal": scope,
        "proposal_sha256": digest(scope),
        "operation_pin": grant.operation.intent(),
        "furnace": {"principal": grant.furnace_principal, "expires_at": grant.expires_at},
    }


def recover_binding(grant: Grant, *, principal: str) -> SubmissionBinding:
    """Load the original binding for reconciliation, including after send authority expires."""
    require(principal == grant.principal, "wrong_handoff_principal")
    op = grant.operation
    record = prepared_record(grant, grant.proposal_fields())
    try:
        saved = file_bytes(op.state_dir / "handoffs" / f"{op.job_id}.json", MAX_PROPOSAL_BYTES + 512)
    except FileNotFoundError as exc:
        raise FurnaceError("blocked", "missing_prepared_handoff") from exc
    require(saved == encode(record), "handoff_identity_collision")
    return SubmissionBinding(record["proposal_sha256"], op.intent(), grant.source_sha256,
                             grant.furnace_principal, grant.expires_at)


def submission_binding(raw: bytes, grant: Grant, *, principal: str, now: int) -> SubmissionBinding:
    """Recheck an operator grant and return the exact adapter's independent pins."""
    prepare_handoff(raw, grant, principal=principal, now=now)
    return recover_binding(grant, principal=principal)


def permit_cancel(grant: Grant, *, principal: str, now: int, expires_at: int) -> CancelPermit:
    """Record the operator's permission to cancel the one job this grant sent, also after the grant expired.
    It needs a send record that does not say nothing was placed.

    It names that job and its Furnace principal, has its own expiry and gives no right to submit. The server
    does not know of it: there the job key's ownership of the job is what counts."""
    require(principal == grant.principal, "wrong_handoff_principal")
    require(type(now) is int and type(expires_at) is int and 0 <= now < expires_at <= now + MAX_CANCEL_SECONDS,
            "invalid_cancel_permit_expiry")
    op = grant.operation
    binding = recover_binding(grant, principal=principal)
    permit = CancelPermit(binding.handoff_sha256, op.job_id, binding.principal, expires_at)
    with record_lock(op):
        try:
            intent = decode(file_bytes(op.state_dir / f"{op.job_id}.json", MAX_JSON))
        except FileNotFoundError as exc:
            raise FurnaceError("blocked", "no_sent_operation_to_cancel") from exc
        require(intent.get("handoff_sha256") == binding.handoff_sha256, "operation_already_in_use")
        require(not intent.get("refusal"), "no_sent_operation_to_cancel")
        path = cancel_permit_path(op)
        try:
            require(decode(file_bytes(path, MAX_JSON)).get("status") == "permitted", "cancel_permit_revoked")
        except FileNotFoundError:
            private_directory(path.parent)
            sync_directory(op.state_dir)
        save_record(path, permit.record())
    return permit


def revoke_cancel_permit(grant: Grant, *, principal: str) -> None:
    """Withdraw the permit for this job, for good. It also bars one not yet recorded."""
    require(principal == grant.principal, "wrong_handoff_principal")
    op = grant.operation
    binding = recover_binding(grant, principal=principal)
    with record_lock(op):
        path = cancel_permit_path(op)
        private_directory(path.parent)
        sync_directory(op.state_dir)
        save_record(path, {"schema": 1, "kind": "furnace-cancel", "status": "revoked", "operation_id": op.job_id,
                           "handoff_sha256": binding.handoff_sha256})

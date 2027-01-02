"""Offline contract evidence for the operator-only Furnace adapter."""

import contextlib
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from unittest.mock import patch

from agy_orchestrator.execution import furnace
from agy_orchestrator.execution.furnace_handoff import (
    MAX_CANCEL_SECONDS, Grant, operation_id, permit_cancel, recover_binding, revoke_cancel_permit,
    submission_binding,
)

JOB_ID = "672359cc1ce79889dac1dd696e4ef5ac"
PRINCIPAL = "bd751c37ecaaaf1e"


@contextlib.contextmanager
def upstream_loopback(checkout):
    """ToadstoolOS's own fake transport, from one checkout. Its modules go in and out again: the pinned and the
    candidate client share module names, and one must not run on the other's."""
    def forget():
        for name, module in list(sys.modules.items()):
            if f"/{furnace.CLIENT_FILES}/" in (getattr(module, "__file__", None) or ""):
                del sys.modules[name]

    path = list(sys.path)
    forget()
    try:
        spec = importlib.util.spec_from_file_location("furnace_upstream_loopback",
                                                      checkout / "tests/test_furnace_loopback.py")
        upstream = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(upstream)
        yield upstream
    finally:
        sys.path[:] = path
        forget()


class FakeRemote:
    def __init__(self, op):
        self.op = op
        self.calls = []
        self.role = "job"
        self.catalog = furnace.CATALOG_SHA256
        self.enforce = True
        self.state = "RUNNING"
        self.reason = None
        self.disconnected = False
        self.supports_admission_cutoff = True
        self.submit_reply = None
        self.lose_cancel = False
        self.collect_code = 0
        self.log = b"\nRan 1 test in 0.001s\n\nOK\n"
        self.outputs = {}
        self.mutation = {}
        self.sealed_tracked_content = None
        self.record_path = op.state_dir / f"{self.op.job_id}.json"

    def __call__(self, args):
        self.calls.append(args)
        action = args[0]
        if action == "doctor":
            return 0, furnace.encode({"caller": {"principal": PRINCIPAL, "role": self.role},
                                     "catalog_sha256": self.catalog, "enforce": self.enforce})
        if action == "ready":
            assert args == ("ready", "--for", "catalog")
            return 0, b"catalog  READY\nANSWER  YES  for catalog\n"
        if action == "submit":
            assert args[1] == self.op.recipe and "--job-id" in args and self.op.job_id in args
            assert "--admin-key" not in args and "--snapshot" not in args and "--queue" not in args
            repo = Path(args[args.index("--repo") + 1])
            assert repo != self.op.repo and self.record_path.is_file()
            self.sealed_tracked_content = (repo / "source.txt").read_text()
            if self.disconnected:
                raise subprocess.TimeoutExpired("fake scoped send", 1)
            if self.submit_reply is not None:
                return self.submit_reply
        if action == "cancel":
            self.state = "CANCELED"
            if self.lose_cancel:
                return 69, b"UNREACHABLE  The server sent no reply.\n"
        if action == "collect":
            assert args == ("collect", self.op.job_id, "--out", str(self.op.state_dir / "results"), "--keep")
            self.write_receipt(Path(args[3]) / self.op.job_id)
            return self.collect_code, b"COLLECTED\n"
        reason = f" ({self.reason})" if self.reason else ""
        return int(self.state in ("FAILED", "INTERRUPTED", "UNKNOWN")), f"{self.state}{reason}  {self.op.job_id}\n".encode()

    def write_receipt(self, folder):
        record = json.loads(self.record_path.read_text())
        spec = self.op.spec(record["source"])
        work = {key: value for key, value in spec.items() if key != "job_id"}
        outputs = []
        (folder / "outputs").mkdir(parents=True)
        for name, data in self.outputs.items():
            file = folder / "outputs" / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
            outputs.append({"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        receipt = {"schema": 1, "job_id": self.op.job_id, "role": self.role, "principal": PRINCIPAL,
                   "spec_sha256": hashlib.sha256(furnace.encode(spec)).hexdigest(),
                   "work_sha256": hashlib.sha256(furnace.encode(work)).hexdigest(),
                   "source": record["source"], "catalog_sha256": self.catalog, "recipe": self.op.recipe,
                   "params": dict(self.op.params), "state": self.state, "reason": self.reason,
                   "exit_code": int(self.state != "SUCCEEDED"), "log_sha256": hashlib.sha256(self.log).hexdigest(),
                   "outputs_tar_sha256": "a" * 64, "outputs": outputs, "skipped": [], "log_truncated": False}
        (folder / "receipt.json").write_bytes(furnace.encode({**receipt, **self.mutation}))
        (folder / "job.log").write_bytes(self.log)


class FurnaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "source.txt").write_text("reviewed commit\n")
        self.commit = self.commit_all()
        self.config = {"schema": 1, "client_checkout": str(root / "toadstool"), "state_dir": str(root / "state"),
                       "repo": str(self.repo), "commit": self.commit, "job_id": JOB_ID, "recipe": "python-unittest",
                       "params": {"testdir": "tests"}, "wall_seconds": 45, "required_outputs": []}

    def git(self, *args):
        return subprocess.run(("git", "-C", str(self.repo), *args), check=True, capture_output=True, text=True).stdout

    def commit_all(self):
        self.git("add", ".")
        self.git("-c", "user.name=Furnace fixture", "-c", "user.email=fixture@invalid", "commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD").strip()

    def bound_fixture(self, *, principal=PRINCIPAL, archive_sha256=None, attempt=1):
        op = furnace.Operation.load({
            **self.config, "job_id": operation_id("controller", "campaign", "task", "verify", attempt),
        })
        op.state_dir.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory() as scratch:
            _, source = furnace.seal_source(op, Path(scratch))
        grant = Grant(op, "campaign", "task", "verify", attempt, "controller", principal, "synthetic",
                      archive_sha256 or source["archive_sha256"], "d" * 64, int(time.time()) + 90)
        return grant, FakeRemote(op)

    def bind(self, grant):
        return submission_binding(furnace.encode(grant.proposal_fields()), grant,
                                  principal="controller", now=int(time.time()))

    def test_bound_archive_is_checked_before_client_contact(self):
        grant, fake = self.bound_fixture(archive_sha256="a" * 64)
        with self.assertRaisesRegex(furnace.FurnaceError, "sealed_archive_mismatch"):
            furnace.run(grant.operation, "submit", fake, binding=self.bind(grant))
        self.assertEqual(fake.calls, [])
        self.assertFalse(fake.record_path.exists())

    def test_bound_principal_is_checked_before_send(self):
        grant, fake = self.bound_fixture(principal="0" * 16)
        with self.assertRaisesRegex(furnace.FurnaceError, "furnace_principal_changed"):
            furnace.run(grant.operation, "submit", fake, binding=self.bind(grant))
        self.assertEqual([call[0] for call in fake.calls], ["doctor", "ready"])
        self.assertFalse(fake.record_path.exists())

    def test_bound_grant_refuses_legacy_transport_without_contact(self):
        grant, fake = self.bound_fixture()
        fake.supports_admission_cutoff = False
        with self.assertRaisesRegex(furnace.FurnaceError, "reviewed_admission_cutoff_required"):
            furnace.run(grant.operation, "submit", fake, binding=self.bind(grant))
        self.assertEqual(fake.calls, [])
        self.assertFalse(fake.record_path.exists())

    def test_cannot_use_prepared_binding_with_a_different_operation(self):
        grant, fake = self.bound_fixture()
        binding = self.bind(grant)
        op = replace(grant.operation, wall_seconds=grant.operation.wall_seconds + 1)
        with self.assertRaisesRegex(furnace.FurnaceError, "operation_handoff_scope_changed"):
            furnace.run(op, "submit", fake, binding=binding)
        with self.assertRaisesRegex(furnace.FurnaceError, "operation_requires_prepared_binding"):
            furnace.run(grant.operation, "submit", fake)
        self.assertEqual(fake.calls, [])

    def test_cannot_prepare_a_previously_sent_unbound_operation(self):
        grant, fake = self.bound_fixture()
        self.assertEqual(furnace.run(grant.operation, "submit", fake)["status"], "running")
        with self.assertRaisesRegex(furnace.FurnaceError, "operation_already_in_use"):
            self.bind(grant)
        self.assertFalse((grant.operation.state_dir / "handoffs" / f"{grant.operation.job_id}.json").exists())

    def test_bound_send_reconciles_original_id_after_expiry(self):
        grant, fake = self.bound_fixture()
        op = grant.operation
        fake.disconnected = True
        sent = furnace.run(op, "submit", fake, binding=self.bind(grant))
        self.assertEqual(sent["status"], "unknown_effect")
        submission = next(args for args in fake.calls if args[0] == "submit")
        self.assertEqual(submission[-2], "--admit-before")
        self.assertEqual(datetime.fromisoformat(submission[-1]).timestamp(), grant.expires_at)
        fake.state = "SUCCEEDED"
        with self.assertRaisesRegex(furnace.FurnaceError, "operation_requires_prepared_binding"):
            furnace.run(op, "collect", fake)
        with patch.object(furnace.time, "time", return_value=grant.expires_at):
            recovered = recover_binding(grant, principal="controller")
            self.assertEqual(sent["handoff_sha256"], recovered.handoff_sha256)
            self.assertEqual(furnace.run(op, "collect", fake, binding=recovered)["status"],
                             "collected_review_required")
        self.assertEqual([call[0] for call in fake.calls].count("submit"), 1)
        self.assertEqual([call[0] for call in fake.calls].count("collect"), 1)

    def test_bound_grant_that_expires_after_intent_does_not_send(self):
        grant, fake = self.bound_fixture()
        binding = self.bind(grant)
        clock = [binding.expires_at - 1]
        save_record = furnace.save_record

        def expire_after_intent(path, record):
            save_record(path, record)
            clock[0] = binding.expires_at

        with (patch.object(furnace, "save_record", side_effect=expire_after_intent),
              patch.object(furnace.time, "time", side_effect=lambda: clock[0])):
            result = furnace.run(grant.operation, "submit", fake, binding=binding)
        self.assertEqual(result["reason"], "handoff_expired_before_send")
        self.assertNotIn("submit", [call[0] for call in fake.calls])
        self.assertEqual(furnace.decode(fake.record_path.read_bytes())["status"], "blocked")

    def test_only_exact_local_cutoff_refusal_proves_this_attempt_did_not_send(self):
        for attempt, matching in enumerate((True, False), start=1):
            with self.subTest(matching=matching):
                grant, fake = self.bound_fixture(attempt=attempt)
                op = grant.operation
                reported = op.job_id if matching else "0" * 32
                fake.submit_reply = (1, (
                    f"SEND_CUTOFF  {reported}: this attempt stopped before writing any job bytes. "
                    f"Check status {reported} for an earlier attempt.\n"
                ).encode())
                binding = self.bind(grant)
                sent = furnace.run(op, "submit", fake, binding=binding)
                expected = ("blocked", "handoff_transport_cutoff") if matching else (
                    "unknown_effect", "no_authoritative_remote_status")
                self.assertEqual((sent["status"], sent["reason"]), expected)
                with self.assertRaisesRegex(furnace.FurnaceError, "existing_intent_resume_with_status"):
                    furnace.run(op, "submit", fake, binding=binding)
                self.assertEqual([call[0] for call in fake.calls].count("submit"), 1)

    def refused_send(self, attempt, word, code, status=("UNKNOWN", "NO_RECORD")):
        grant, fake = self.bound_fixture(attempt=attempt)
        fake.submit_reply = (code, f"JOB  {grant.operation.job_id}\n{word}  fixture words\n".encode())
        fake.state, fake.reason = status
        binding = self.bind(grant)
        return grant, fake, binding, furnace.run(grant.operation, "submit", fake, binding=binding)

    def test_a_server_refusal_counts_once_a_status_finds_no_job(self):
        cases = (("ADMISSION_CUTOFF", 1, "blocked", "handoff_server_admission_cutoff"),
                 ("BAD_SPEC", 1, "blocked", "server_refused_nothing_placed"),  # a server that lacks the header
                 ("BUSY", 75, "busy", "server_refused_nothing_placed"))
        for attempt, (word, code, status, reason) in enumerate(cases, start=1):
            with self.subTest(word=word):
                grant, fake, binding, sent = self.refused_send(attempt, word, code)
                self.assertEqual((sent["status"], sent["reason"]), (status, reason))
                self.assertEqual([call[0] for call in fake.calls][-2:], ["submit", "status"])
                with patch.object(furnace.time, "time", return_value=grant.expires_at + 1):
                    for action in ("status", "collect"):  # the server still has no job: the verdict stays
                        later = furnace.run(grant.operation, action, fake, binding=binding)
                        self.assertEqual((later["status"], later["reason"]), (status, reason))
                    fake.state, fake.reason = "INTERRUPTED", "REBOOT"  # no record of it after a restart either
                    later = furnace.run(grant.operation, "status", fake, binding=binding)
                    self.assertEqual((later["status"], later["reason"]), (status, reason))
                    with self.assertRaisesRegex(furnace.FurnaceError, "existing_intent_resume_with_status"):
                        furnace.run(grant.operation, "submit", fake, binding=binding)
                self.assertEqual([call[0] for call in fake.calls].count("submit"), 1)

    def test_a_refusal_without_a_verified_absence_is_unknown(self):
        grant, fake, binding, sent = self.refused_send(1, "DUPLICATE", 1, ("RUNNING", None))
        self.assertEqual(sent["status"], "unknown_effect")  # not a word that proves anything
        grant, fake, binding, sent = self.refused_send(2, "BUSY", 75, ("RUNNING", None))
        self.assertEqual((sent["status"], sent["reason"]), ("unknown_effect", "server_refusal_unverified"))
        self.assertEqual(furnace.run(grant.operation, "status", fake, binding=binding)["status"], "running")

        for attempt, failure in enumerate(("lost", "unreachable"), start=3):
            with self.subTest(failure=failure):
                grant, fake = self.bound_fixture(attempt=attempt)
                fake.submit_reply = (1, f"JOB  {grant.operation.job_id}\nADMISSION_CUTOFF  late\n".encode())

                def client(args, fake=fake, failure=failure):
                    if args[0] != "status":
                        return fake(args)
                    if failure == "lost":
                        raise subprocess.TimeoutExpired("fake status", 1)
                    return 69, b"UNREACHABLE  no answer\n"

                client.supports_admission_cutoff = True
                sent = furnace.run(grant.operation, "submit", client, binding=self.bind(grant))
                self.assertEqual((sent["status"], sent["reason"]), ("unknown_effect", "server_refusal_unverified"))

    def test_a_job_saved_after_its_cutoff_is_an_ended_job_and_not_a_refusal(self):
        grant, fake = self.bound_fixture()
        fake.submit_reply = (1, (f"JOB  {grant.operation.job_id}\n"
                                 f"CANCELED (ADMISSION_CUTOFF)  {grant.operation.job_id}\n").encode())
        sent = furnace.run(grant.operation, "submit", fake, binding=self.bind(grant))
        self.assertEqual((sent["status"], sent["reason"]), ("cancelled", "ADMISSION_CUTOFF"))
        self.assertEqual(fake.calls[-1][0], "submit")

    def test_a_job_seen_later_drops_the_kept_refusal(self):
        # UNKNOWN (UNIT_GONE) is her record of a job too.
        for attempt, seen in enumerate((("RUNNING", None), ("UNKNOWN", "UNIT_GONE")), start=1):
            with self.subTest(seen=seen):
                grant, fake, binding, _sent = self.refused_send(attempt, "BAD_SPEC", 1)
                fake.state, fake.reason = seen
                furnace.run(grant.operation, "status", fake, binding=binding)
                for state, reason, status in (("UNKNOWN", "NO_RECORD", "unknown_effect"),
                                              ("INTERRUPTED", "REBOOT", "interrupted")):
                    fake.state, fake.reason = state, reason
                    later = furnace.run(grant.operation, "status", fake, binding=binding)
                    self.assertEqual((later["status"], later["reason"]), (status, reason))

    def test_a_job_that_collect_saw_drops_the_kept_refusal(self):
        grant, fake, binding, _sent = self.refused_send(1, "BAD_SPEC", 1)
        fake.state, fake.reason = "CANCELED", None

        def no_receipt(args):
            return (1, b"no receipt\n") if args[0] == "collect" else fake(args)

        collected = furnace.run(grant.operation, "collect", no_receipt, binding=binding)
        self.assertEqual(collected["reason"], "no_collected_receipt")
        fake.state, fake.reason = "UNKNOWN", "NO_RECORD"
        later = furnace.run(grant.operation, "status", fake, binding=binding)
        self.assertEqual((later["status"], later["reason"]), ("unknown_effect", "NO_RECORD"))

    def test_only_a_bare_refusal_word_for_this_job_is_a_refusal(self):
        sent, unknown = f"JOB  {JOB_ID}\n", ("unknown_effect", "no_authoritative_remote_status")
        for code, output, expected in (
            (1, sent + "BAD_SPEC  words\n", ("refused", "BAD_SPEC")),
            (0, sent + "BAD_SPEC  words\n", unknown),
            (1, "BAD_SPEC  words\n", unknown),
            (1, sent + "BAD_SPEC  words\nBUSY  words\n", unknown),
            (1, sent + f"BAD_SPEC  words\nRUNNING  {JOB_ID}\n", ("running", None)),
        ):
            with self.subTest(code=code, output=output):
                reply = (code, output.encode())
                self.assertEqual(furnace.remote_state(lambda _args: reply, ("submit",), JOB_ID), expected)

    def test_a_grant_that_expires_during_preflight_leaves_no_send_record(self):
        grant, fake = self.bound_fixture()
        binding = self.bind(grant)
        clock = [binding.expires_at - 1]

        def slow_ready(args):
            reply = fake(args)
            if args[0] == "ready":
                clock[0] = binding.expires_at
            return reply

        slow_ready.supports_admission_cutoff = True
        with patch.object(furnace.time, "time", side_effect=lambda: clock[0]), \
                self.assertRaisesRegex(furnace.FurnaceError, "handoff_expired_before_send"):
            furnace.run(grant.operation, "submit", slow_ready, binding=binding)
        self.assertEqual([call[0] for call in fake.calls], ["doctor", "ready"])
        self.assertFalse(fake.record_path.exists())

    def test_a_changed_send_record_is_refused_under_its_binding(self):
        grant, fake = self.bound_fixture()
        binding = self.bind(grant)
        furnace.run(grant.operation, "submit", fake, binding=binding)
        saved, calls = furnace.decode(fake.record_path.read_bytes()), list(fake.calls)
        now = int(time.time())
        for change, reason in (
            ({"principal": "0" * 16}, "saved_binding_mismatch"),
            ({"source": {**saved["source"], "archive_sha256": "0" * 64}}, "saved_binding_mismatch"),
            ({"handoff_sha256": "0" * 64}, "operation_handoff_changed"),
        ):
            with self.subTest(change=sorted(change)):
                fake.record_path.write_bytes(furnace.encode({**saved, **change}))
                with self.assertRaisesRegex(furnace.FurnaceError, reason):
                    furnace.run(grant.operation, "status", fake, binding=binding)
        # The last change left a record of another handoff: no permit comes of it.
        with self.assertRaisesRegex(furnace.FurnaceError, "operation_already_in_use"):
            permit_cancel(grant, principal="controller", now=now, expires_at=now + 600)
        self.assertEqual(fake.calls, calls)

    def test_an_expired_resubmit_of_a_sent_operation_says_resume_and_not_unsent(self):
        grant, fake = self.bound_fixture(attempt=2)
        binding = self.bind(grant)
        with patch.object(furnace.time, "time", return_value=grant.expires_at), \
                self.assertRaisesRegex(furnace.FurnaceError, "handoff_expired_before_send") as refused:
            furnace.run(grant.operation, "submit", fake, binding=binding)
        self.assertEqual((refused.exception.status, fake.calls), ("blocked", []))
        self.assertFalse(fake.record_path.exists())
        grant, fake, binding, _now = self.sent_and_expired()
        with self.assertRaisesRegex(furnace.FurnaceError, "existing_intent_resume_with_status") as refused:
            furnace.run(grant.operation, "submit", fake, binding=binding)
        self.assertEqual(refused.exception.status, "unknown_effect")  # it may be running: not "nothing sent"
        self.assertEqual([call[0] for call in fake.calls].count("submit"), 1)

    def sent_and_expired(self, attempt=1):
        grant, fake = self.bound_fixture(attempt=attempt)
        binding = self.bind(grant)
        furnace.run(grant.operation, "submit", fake, binding=binding)
        later = patch.object(furnace.time, "time", return_value=grant.expires_at + 5)
        later.start()
        self.addCleanup(later.stop)
        return grant, fake, binding, grant.expires_at + 5

    def test_cancel_after_expiry_needs_its_own_permit_which_cannot_send(self):
        grant, fake, binding, now = self.sent_and_expired()
        op = grant.operation
        with self.assertRaisesRegex(furnace.FurnaceError, "handoff_expired_before_cancel"):
            furnace.run(op, "cancel", fake, binding=binding)
        permit = permit_cancel(grant, principal="controller", now=now, expires_at=now + 600)
        calls = list(fake.calls)
        for action in ("submit", "status", "collect", "preflight"):
            with self.assertRaisesRegex(furnace.FurnaceError, "cancel_permit_only_cancels"):
                furnace.run(op, action, fake, binding=binding, cancel_permit=permit)
        with self.assertRaisesRegex(furnace.FurnaceError, "existing_intent_resume_with_status"):
            furnace.run(op, "submit", fake, binding=binding)
        self.assertEqual(fake.calls, calls)

        fake.lose_cancel = True
        lost = furnace.run(op, "cancel", fake, binding=binding, cancel_permit=permit)
        self.assertEqual((lost["status"], lost["reason"]), ("unknown_effect", "remote_reply_unavailable"))
        self.assertEqual(furnace.run(op, "status", fake, binding=binding)["status"], "cancelled")
        fake.lose_cancel = False
        self.assertEqual(furnace.run(op, "cancel", fake, binding=binding, cancel_permit=permit)["status"],
                         "cancelled")
        self.assertEqual({call for call in fake.calls if call[0] == "cancel"}, {("cancel", op.job_id)})
        self.assertEqual([call[0] for call in fake.calls].count("submit"), 1)

    def test_a_cancel_permit_is_bound_to_one_job_owner_and_time(self):
        grant, fake, binding, now = self.sent_and_expired()
        op = grant.operation
        unrecorded = furnace.CancelPermit(binding.handoff_sha256, op.job_id, binding.principal, now + 600)
        for permit, reason in (
            (unrecorded, "missing_cancel_permit"),
            (replace(unrecorded, job_id="0" * 32), "cancel_permit_for_another_operation"),
            (replace(unrecorded, principal="0" * 16), "cancel_permit_for_another_operation"),
            (replace(unrecorded, handoff_sha256="0" * 64), "cancel_permit_for_another_operation"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(furnace.FurnaceError, reason):
                furnace.run(op, "cancel", fake, binding=binding, cancel_permit=permit)
        with self.assertRaisesRegex(furnace.FurnaceError, "wrong_handoff_principal"):
            permit_cancel(grant, principal="co-tenant", now=now, expires_at=now + 600)
        with self.assertRaisesRegex(furnace.FurnaceError, "invalid_cancel_permit_expiry"):
            permit_cancel(grant, principal="controller", now=now, expires_at=now + MAX_CANCEL_SECONDS + 1)
        permit = permit_cancel(grant, principal="controller", now=now, expires_at=now + 600)
        with self.assertRaisesRegex(furnace.FurnaceError, "cancel_permit_revoked_or_changed"):
            furnace.run(op, "cancel", fake, binding=binding, cancel_permit=replace(permit, expires_at=now + 900))
        with patch.object(furnace.time, "time", return_value=now + 600):
            with self.assertRaisesRegex(furnace.FurnaceError, "cancel_permit_expired"):
                furnace.run(op, "cancel", fake, binding=binding, cancel_permit=permit)
        fake.role = "admin"  # no other route: the live caller must still be the job-only owner
        with self.assertRaisesRegex(furnace.FurnaceError, "job_only_ownership_required"):
            furnace.run(op, "cancel", fake, binding=binding, cancel_permit=permit)
        fake.role = "job"
        self.assertNotIn("cancel", [call[0] for call in fake.calls])

    def test_a_revoked_cancel_permit_stops_working_and_cannot_be_renewed(self):
        grant, fake, binding, now = self.sent_and_expired()
        permit = permit_cancel(grant, principal="controller", now=now, expires_at=now + 600)
        with self.assertRaisesRegex(furnace.FurnaceError, "wrong_handoff_principal"):
            revoke_cancel_permit(grant, principal="co-tenant")
        revoke_cancel_permit(grant, principal="controller")
        with self.assertRaisesRegex(furnace.FurnaceError, "cancel_permit_revoked_or_changed"):
            furnace.run(grant.operation, "cancel", fake, binding=binding, cancel_permit=permit)
        with self.assertRaisesRegex(furnace.FurnaceError, "cancel_permit_revoked"):
            permit_cancel(grant, principal="controller", now=now, expires_at=now + 600)
        self.assertNotIn("cancel", [call[0] for call in fake.calls])

    def test_revoking_first_bars_a_permit_not_yet_recorded(self):
        grant, _fake, _binding, now = self.sent_and_expired()
        revoke_cancel_permit(grant, principal="controller")
        with self.assertRaisesRegex(furnace.FurnaceError, "cancel_permit_revoked"):
            permit_cancel(grant, principal="controller", now=now, expires_at=now + 600)

    def test_a_cancel_permit_needs_a_job_this_grant_sent(self):
        grant, _fake = self.bound_fixture()
        self.bind(grant)
        now = int(time.time())
        with self.assertRaisesRegex(furnace.FurnaceError, "no_sent_operation_to_cancel"):
            permit_cancel(grant, principal="controller", now=now, expires_at=now + 600)
        # A send record that says nothing was placed is no sent job either.
        stopped, stopped_fake = self.bound_fixture(attempt=2)
        job = stopped.operation.job_id
        stopped_fake.submit_reply = (1, (f"SEND_CUTOFF  {job}: this attempt stopped before writing any job bytes. "
                                         f"Check status {job} for an earlier attempt.\n").encode())
        furnace.run(stopped.operation, "submit", stopped_fake, binding=self.bind(stopped))
        refused, fake, binding, _sent = self.refused_send(3, "BAD_SPEC", 1)
        for attempt in (stopped, refused):
            with self.subTest(attempt=attempt.attempt), \
                    self.assertRaisesRegex(furnace.FurnaceError, "no_sent_operation_to_cancel"):
                permit_cancel(attempt, principal="controller", now=now, expires_at=now + 600)
        fake.state, fake.reason = "RUNNING", None  # a later answer shows a job after all
        furnace.run(refused.operation, "status", fake, binding=binding)
        permit_cancel(refused, principal="controller", now=now, expires_at=now + 600)

    def test_the_default_client_refuses_the_candidate_source(self):
        self.assertNotEqual(furnace.CANDIDATE_CLIENT_PIN, furnace.CLIENT_PIN)
        self.assertEqual((furnace.CLIENT_PIN.commit, furnace.CLIENT_PIN.catalog_sha256),
                         (furnace.TOADSTOOL_COMMIT, furnace.CATALOG_SHA256))
        self.assertIs(furnace.ToadRemote.supports_admission_cutoff, False)
        op = furnace.Operation.load(self.config)
        with mock.patch.object(furnace, "git", side_effect=lambda _repo, *args, **_: {
            "--show-toplevel": str(op.client_checkout).encode(),
            "HEAD": furnace.CANDIDATE_CLIENT_PIN.commit.encode(),
        }.get(args[-1], b"")), self.assertRaisesRegex(furnace.FurnaceError, "reviewed_toadstool_checkout_required"):
            furnace.ToadRemote(op)

    def test_the_documents_name_the_pin_and_the_candidate_in_use(self):
        docs = Path(__file__).resolve().parents[1] / "docs/resurrectio"
        adapter, runbook = ((docs / name).read_text() for name in ("FURNACE_ADAPTER.md", "R420_RUNBOOK.md"))
        self.assertIn(f"`furnace.CANDIDATE_CLIENT_PIN` is `{furnace.CANDIDATE_CLIENT_PIN.commit}`", adapter)
        self.assertIn(furnace.CANDIDATE_CLIENT_PIN.files_sha256, adapter)
        self.assertIn(f"supported ToadstoolOS source revision is `{furnace.CLIENT_PIN.commit}`", runbook)

    def test_the_client_files_must_be_the_reviewed_bytes_whatever_git_status_says(self):
        folder = self.repo / furnace.CLIENT_FILES
        folder.mkdir(parents=True)
        (folder / "toad-remote").write_text("reviewed\n")
        (folder / "job_catalog.py").write_text("RECIPES = {}\n")
        (self.repo / ".gitignore").write_text("*.ignored\n")
        commit = self.commit_all()
        pin = furnace.ClientPin(commit, furnace.client_digest(self.repo), "0" * 64, False)
        root = self.repo.parent
        op = furnace.Operation.load({**self.config, "client_checkout": str(self.repo), "repo": str(root / "other")})
        with patch.object(furnace, "CLIENT_PIN", pin):
            (folder / "__pycache__").mkdir()  # left by Python, and not listed by Git
            furnace.ToadRemote(op)
            self.git("update-index", "--assume-unchanged", f"{furnace.CLIENT_FILES}/toad-remote")
            (folder / "toad-remote").write_text("replaced\n")
            self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
            with self.assertRaisesRegex(furnace.FurnaceError, "reviewed_client_files_changed"):
                furnace.ToadRemote(op)
            (folder / "toad-remote").write_text("reviewed\n")
            furnace.ToadRemote(op)
            (folder / "job_more.ignored").write_text("extra\n")
            self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
            with self.assertRaisesRegex(furnace.FurnaceError, "reviewed_client_files_changed"):
                furnace.ToadRemote(op)

    def test_bytecode_planted_beside_the_client_is_never_run(self):
        """Git ignores __pycache__ and the digest leaves it out, so both checks stay green over a planted file."""
        folder = self.repo / furnace.CLIENT_FILES
        folder.mkdir(parents=True)
        (folder / "toad-remote").write_text(
            "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent))\n"
            "import job_word\nprint(job_word.WORD)\n")
        module, reviewed = folder / "job_word.py", 'WORD = "reviewed"\n'
        module.write_text(reviewed)
        (self.repo / ".gitignore").write_text("__pycache__/\n")
        pin = furnace.ClientPin(self.commit_all(), furnace.client_digest(self.repo), "0" * 64, False)
        stamp = module.stat()
        clean = {"PATH": "/usr/bin:/bin"}
        module.write_text('WORD = "planted!"\n')  # the same size, then the same time: the header matches
        os.utime(module, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        subprocess.run(("/usr/bin/python3", "-I", "-m", "py_compile", str(module)), check=True, env=clean)
        module.write_text(reviewed)
        os.utime(module, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        bare = subprocess.run(("/usr/bin/python3", "-IB", str(folder / "toad-remote")), check=True, env=clean,
                              capture_output=True).stdout
        self.assertEqual(bare, b"planted!\n")  # the plant works: -B alone runs it
        root = self.repo.parent
        op = furnace.Operation.load({**self.config, "client_checkout": str(self.repo), "repo": str(root / "other")})
        op.state_dir.mkdir(mode=0o700)
        with patch.object(furnace, "CLIENT_PIN", pin):
            self.assertEqual(furnace.ToadRemote(op)(()), (0, b"reviewed\n"))
            self.assertEqual(list(op.state_dir.iterdir()), [])  # and it left no bytecode of its own
            (op.state_dir / "no-bytecode").mkdir()
            with self.assertRaisesRegex(furnace.FurnaceError, "client_bytecode_folder_present"):
                furnace.ToadRemote(op)

    def test_what_the_client_remembers_from_before_a_restart_is_never_a_live_success(self):
        for told in ("its result was collected here",
                     "what she held of it in RAM is gone, and no collect of it is on record here"):
            for code, ended in ((0, "SUCCEEDED"), (1, "FAILED (EXIT)"), (1, "CANCELED")):
                line = f"{ended}  {JOB_ID}  last seen; she has restarted since; {told}\n"
                with self.subTest(line=line):
                    reply = (code, line.encode())
                    self.assertEqual(furnace.remote_state(lambda _args: reply, ("status", JOB_ID), JOB_ID),
                                     ("interrupted", "ended_before_restart"))
                    # Only `status` says it. From any other verb it is no answer.
                    self.assertEqual(furnace.remote_state(lambda _args: reply, ("submit",), JOB_ID),
                                     ("unknown_effect", "no_authoritative_remote_status"))

    def test_a_status_line_that_does_not_match_exactly_is_unknown(self):
        """A guard: the adapter before LAST_SEEN refused these lines too."""
        seen = "last seen; she has restarted since; its result was collected here"
        for line in (f"SUCCEEDED  {JOB_ID[:12]}", f"SUCCEEDED  {'0' * 32}", f"SUCCEEDED  {JOB_ID}  and more",
                     f"SUCCEEDED  {JOB_ID}  {seen}, or so", f"SUCCEEDED  {'0' * 32}  {seen}",
                     f"SUCCEEDED  {JOB_ID[:12]}  {seen}", f"COPIES  {JOB_ID}", "COPIES  nas: copied  stick: once",
                     f"DONE  {JOB_ID}", f"SUCCEEDED  {JOB_ID}  {seen}\nSUCCEEDED  {JOB_ID}  {seen}"):
            with self.subTest(line=line):
                reply = (0, line.encode())
                self.assertEqual(furnace.remote_state(lambda _args: reply, ("status", JOB_ID), JOB_ID),
                                 ("unknown_effect", "no_authoritative_remote_status"))
        live = (0, f"SUCCEEDED  {JOB_ID}\nCOPIES  nas: waiting  stick: once\n".encode())  # a line beside the verdict
        self.assertEqual(furnace.remote_state(lambda _args: live, ("status", JOB_ID), JOB_ID),
                         ("awaiting_collection", None))

    def test_state_is_never_started_on_a_path_whose_parent_is_missing(self):
        gone = self.repo.parent / "not mounted"
        op = furnace.Operation.load({**self.config, "state_dir": str(gone / "state")})
        fake = FakeRemote(op)
        with self.assertRaisesRegex(furnace.FurnaceError, "state_parent_directory_missing"):
            furnace.run(op, "submit", fake)
        self.assertEqual((fake.calls, gone.exists()), ([], False))

    def test_folders_with_spaces_and_letters_outside_ascii_work(self):
        """A guard on what already worked. It shows no repair."""
        root = self.repo.parent / "a folder with späce"
        root.mkdir()
        moved = self.repo.rename(root / "the repo")
        op = furnace.Operation.load({**self.config, "repo": str(moved), "state_dir": str(root / "the state")})
        fake = FakeRemote(op)
        furnace.run(op, "submit", fake)
        fake.state = "SUCCEEDED"
        self.assertEqual(furnace.run(op, "collect", fake)["status"], "collected_review_required")

    def test_operation_paths_are_absolute_canonical_and_separate(self):
        """A guard on what already held. It shows no repair."""
        link = self.repo.parent / "link"
        link.symlink_to(self.repo)
        for change, reason in (({"state_dir": "state"}, "absolute_state_dir_required"),
                               ({"state_dir": "~/state"}, "absolute_state_dir_required"),
                               ({"repo": str(link)}, "canonical_repo_required"),
                               ({"state_dir": str(self.repo / "state")}, "operation_roots_must_be_separate")):
            with self.subTest(change=change), self.assertRaisesRegex(furnace.FurnaceError, reason):
                furnace.Operation.load({**self.config, **change})

    def test_exact_named_commit_is_sent_once_and_checked_collection_survives_restart(self):
        op = furnace.Operation.load(self.config)
        fake = FakeRemote(op)
        (self.repo / "source.txt").write_text("unapproved dirty edit\n")
        sent = furnace.run(op, "submit", fake)
        self.assertEqual(sent["status"], "running")
        self.assertNotIn("--send-before", fake.calls[-1])
        self.assertNotIn("--admit-before", fake.calls[-1])
        self.assertEqual(fake.sealed_tracked_content, "reviewed commit\n")
        self.assertEqual(sent["source"]["commit"], self.commit)
        self.assertEqual(fake.record_path.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(furnace.FurnaceError, "existing_intent_resume_with_status"):
            furnace.run(op, "submit", fake)
        fresh = FakeRemote(op)
        fresh.state = "SUCCEEDED"
        self.assertEqual(furnace.run(op, "status", fresh)["status"], "awaiting_collection")
        self.assertEqual(furnace.run(op, "collect", fresh)["status"], "collected_review_required")
        calls = list(fresh.calls)
        self.assertEqual(furnace.run(op, "status", fresh)["status"], "collected_review_required")
        self.assertEqual(fresh.calls, calls)
        self.assertEqual([words[0] for words in fake.calls], ["doctor", "ready", "submit"])

    def test_send_disconnect_persists_intent_and_never_uploads_a_second_time(self):
        op = furnace.Operation.load(self.config)
        fake = FakeRemote(op)
        fake.disconnected = True
        self.assertEqual(furnace.run(op, "submit", fake)["status"], "unknown_effect")
        fresh = FakeRemote(op)
        fresh.state, fresh.reason = "UNKNOWN", "NO_RECORD"
        self.assertEqual(furnace.run(op, "status", fresh)["status"], "unknown_effect")
        with self.assertRaises(furnace.FurnaceError):
            furnace.run(op, "submit", fresh)
        fresh.state, fresh.reason = "INTERRUPTED", "REBOOT"
        self.assertEqual(furnace.run(op, "status", fresh)["status"], "interrupted")
        self.assertEqual([words[0] for words in fresh.calls], ["status", "status"])

    def test_preflight_refuses_admin_or_unenforced_or_wrong_catalog(self):
        op = furnace.Operation.load(self.config)
        for attr, value, reason in (("role", "admin", "job_only_ownership_required"),
                                    ("enforce", False, "job_only_ownership_required"),
                                    ("catalog", "f" * 64, "server_catalog_mismatch")):
            with self.subTest(attr=attr):
                fake = FakeRemote(op)
                setattr(fake, attr, value)
                with self.assertRaisesRegex(furnace.FurnaceError, reason):
                    furnace.run(op, "submit", fake)
                self.assertEqual(fake.calls, [("doctor",)])
                self.assertFalse(fake.record_path.exists())

    def test_unknown_recipe_and_unapproved_params_are_rejected(self):
        for config in ({"recipe": "interactive-shell"}, {"params": {"testdir": "../"}},
                       {"required_outputs": ["../../log"]}, {"wall_seconds": True}, {"schema": True}):
            with self.subTest(config=config), self.assertRaises(furnace.FurnaceError):
                furnace.Operation.load({**self.config, **config})

    def test_source_archive_omissions_and_secret_names_refuse_before_the_client(self):
        for name, data, reason in ((".gitattributes", "source.txt export-ignore\n", "source_archive_omitted_file"),
                                   (".env", "fake fixture token\n", "disallowed_source_material")):
            with self.subTest(name=name):
                path = self.repo / name
                path.write_text(data)
                op = furnace.Operation.load({**self.config, "commit": self.commit_all()})
                fake = FakeRemote(op)
                with self.assertRaisesRegex(furnace.FurnaceError, reason):
                    furnace.run(op, "submit", fake)
                self.assertEqual(fake.calls, [])
                path.unlink()

    def test_source_size_limit_is_checked_before_fetch_or_client(self):
        op = furnace.Operation.load(self.config)
        fake = FakeRemote(op)
        with mock.patch.object(furnace, "MAX_SOURCE", 1), self.assertRaisesRegex(
            furnace.FurnaceError, "source_tree_size_outside_limit"
        ):
            furnace.run(op, "submit", fake)
        self.assertEqual(fake.calls, [])

    def test_changed_job_policy_is_refused_before_status_or_collection(self):
        op = furnace.Operation.load(self.config)
        fake = FakeRemote(op)
        furnace.run(op, "submit", fake)
        changed = furnace.Operation.load({**self.config, "wall_seconds": 46})
        calls = list(fake.calls)
        with self.assertRaisesRegex(furnace.FurnaceError, "operation_pin_changed"):
            furnace.run(changed, "collect", fake)
        self.assertEqual(fake.calls, calls)

    def test_reboot_unknown_not_success_and_cancel_checks_owned_original_id(self):
        op = furnace.Operation.load(self.config)
        fake = FakeRemote(op)
        furnace.run(op, "submit", fake)
        self.assertEqual(furnace.run(op, "cancel", fake)["status"], "cancelled")
        self.assertEqual(fake.calls[-1], ("cancel", JOB_ID))
        fake.state, fake.reason = "INTERRUPTED", "REBOOT"
        self.assertEqual(furnace.run(op, "status", fake)["status"], "interrupted")

    def test_exit_zero_and_empty_or_entirely_skipped_test_logs_never_promote(self):
        for log in (b"Ran 0 tests in 0.001s\n\nOK\n", b"Ran 2 tests in 0.001s\n\nOK (skipped=2)\n"):
            with self.subTest(log=log):
                op = furnace.Operation.load({**self.config, "state_dir": self.config["state_dir"] + str(len(log))})
                fake = FakeRemote(op)
                furnace.run(op, "submit", fake)
                fake.state, fake.log = "SUCCEEDED", log
                result = furnace.run(op, "collect", fake)
                self.assertEqual((result["status"], result["reason"]),
                                 ("collection_mismatch", "no_observed_passing_unittest"))

    def test_forged_receipt_disagrees_with_exact_source_or_spec(self):
        op = furnace.Operation.load(self.config)
        fake = FakeRemote(op)
        furnace.run(op, "submit", fake)
        fake.state = "SUCCEEDED"
        fake.mutation = {"source": {"commit": "b" * 40}}
        result = furnace.run(op, "collect", fake)
        self.assertEqual((result["status"], result["reason"]), ("collection_mismatch", "receipt_identity_mismatch"))

    def test_copied_artifact_is_rechecked_after_content_or_link_mutation(self):
        op = furnace.Operation.load({**self.config, "recipe": "smoke-c", "params": {},
                                     "required_outputs": ["build/smoke"]})
        fake = FakeRemote(op)
        furnace.run(op, "submit", fake)
        fake.state, fake.outputs = "SUCCEEDED", {"build/smoke": b"opaque synthetic binary"}
        self.assertEqual(furnace.run(op, "collect", fake)["status"], "collected_review_required")
        artifact = op.state_dir / "results" / JOB_ID / "outputs/build/smoke"
        artifact.write_bytes(b"other bytes")
        self.assertEqual(furnace.run(op, "status", fake)["reason"], "output_digest_mismatch")
        artifact.unlink()
        artifact.symlink_to(self.repo / "source.txt")
        self.assertEqual(furnace.run(op, "status", fake)["status"], "collection_mismatch")

    def test_successful_receipt_after_failed_collect_stays_refused(self):
        op = furnace.Operation.load(self.config)
        fake = FakeRemote(op)
        furnace.run(op, "submit", fake)
        fake.state, fake.collect_code = "SUCCEEDED", 65
        self.assertEqual(furnace.run(op, "collect", fake)["status"], "collection_mismatch")
        self.assertEqual(furnace.run(op, "status", FakeRemote(op))["status"], "collection_mismatch")

    def test_failure_categories_distinguish_task_exit_infrastructure_and_healthy_job(self):
        op = furnace.Operation.load(self.config)
        fake = FakeRemote(op)
        furnace.run(op, "submit", fake)
        for reason, status in (("EXIT", "task_failed"), ("OOM", "infrastructure_failed"),
                               ("GUARD", "infrastructure_failed"), ("TIMEOUT", "infrastructure_failed")):
            fake.state, fake.reason = "FAILED", reason
            self.assertEqual(furnace.run(op, "status", fake)["status"], status)

    @unittest.skipUnless(os.getenv("AGY_TOADSTOOL_CHECKOUT"), "requires reviewed ToadstoolOS checkout")
    def test_reviewed_client_and_server_over_the_upstream_fake_transport(self):
        checkout = Path(os.environ["AGY_TOADSTOOL_CHECKOUT"]).resolve()
        self.check_wire(checkout)

    @unittest.skipUnless(os.getenv("AGY_TOADSTOOL_CUTOFF_FIXTURE"), "requires exact proposed cutoff fixture")
    def test_candidate_client_recovers_bound_send_after_lost_reply(self):
        checkout = Path(os.environ["AGY_TOADSTOOL_CUTOFF_FIXTURE"]).resolve()
        self.check_wire(checkout, bound=True)

    @unittest.skipUnless(os.getenv("AGY_TOADSTOOL_CUTOFF_FIXTURE"), "requires exact proposed cutoff fixture")
    def test_candidate_client_cutoff_prevents_submit_after_adapter_clock_check(self):
        checkout = Path(os.environ["AGY_TOADSTOOL_CUTOFF_FIXTURE"]).resolve()
        self.check_wire(checkout, bound=True, expiry="client")

    @unittest.skipUnless(os.getenv("AGY_TOADSTOOL_CUTOFF_FIXTURE"), "requires exact proposed cutoff fixture")
    def test_candidate_server_cutoff_refuses_transferred_archive(self):
        checkout = Path(os.environ["AGY_TOADSTOOL_CUTOFF_FIXTURE"]).resolve()
        self.check_wire(checkout, bound=True, expiry="server")

    @unittest.skipUnless(os.getenv("AGY_TOADSTOOL_CUTOFF_FIXTURE"), "requires exact proposed cutoff fixture")
    def test_candidate_wire_cancels_a_running_job_after_expiry_under_a_permit(self):
        checkout = Path(os.environ["AGY_TOADSTOOL_CUTOFF_FIXTURE"]).resolve()
        self.check_wire(checkout, bound=True, cancel=True)

    @unittest.skipUnless(os.getenv("AGY_TOADSTOOL_CUTOFF_FIXTURE"), "requires exact proposed cutoff fixture")
    def test_candidate_wire_calls_a_job_that_ended_before_a_restart_interrupted(self):
        checkout = Path(os.environ["AGY_TOADSTOOL_CUTOFF_FIXTURE"]).resolve()
        self.check_wire(checkout, bound=True, restart=True)

    def check_wire(self, checkout, **case):
        with upstream_loopback(checkout) as upstream:
            self.drive_wire(checkout, upstream, **case)

    def drive_wire(self, checkout, upstream, *, bound=False, expiry=None, cancel=False, restart=False):
        fixture = self.repo / "tests"
        fixture.mkdir()
        (fixture / "test_smoke.py").write_text(
            "import time\nimport unittest\nclass Smoke(unittest.TestCase):\n    def test_synthetic(self):\n"
            f"        time.sleep({40 if cancel else 0})\n        self.assertEqual(2 + 2, 4)\n"
        )
        op = furnace.Operation.load({
            **self.config, "client_checkout": str(checkout), "commit": self.commit_all(),
            "job_id": operation_id("controller", "campaign", "wire", "verify", 1),
        })
        if bound:
            self.assertEqual(furnace.git(checkout, "rev-parse", "HEAD").decode().strip(),
                             furnace.CANDIDATE_CLIENT_PIN.commit)
            self.assertEqual(furnace.git(checkout, "status", "--porcelain", "--untracked-files=all"), b"")
            self.assertEqual(furnace.client_digest(checkout), furnace.CANDIDATE_CLIENT_PIN.files_sha256)
            key_options = ()
        else:
            native = furnace.ToadRemote(op)
            key_options = native.command[native.command.index("--key"):]

        class Wire(upstream.OwnershipLoopbackTests):
            def test_wire(self):
                calls = []

                def client(args):
                    first_cancel = args[0] == "cancel" and "cancel" not in calls
                    lose = "none" if expiry else "cancel" if first_cancel else "submit"
                    code, stdout, stderr, sent = self.by(self.ALICE, *key_options, *args, lose=lose)
                    calls.extend(sent)
                    return code, (stdout + stderr).encode()

                client.supports_admission_cutoff = bound
                binding = None
                clock = contextlib.nullcontext()
                if bound:
                    with tempfile.TemporaryDirectory() as scratch:
                        _, source = furnace.seal_source(op, Path(scratch))
                    op.state_dir.mkdir(mode=0o700, exist_ok=True)
                    expires = int(time.time()) + (-10 if expiry else 90)
                    grant = Grant(op, "campaign", "wire", "verify", 1, "controller", self.ALICE, "wire-fixture",
                                  source["archive_sha256"], "d" * 64, expires)
                    binding = submission_binding(furnace.encode(grant.proposal_fields()), grant,
                                                 principal="controller", now=expires - 1)
                    if expiry == "client":
                        clock = mock.patch.object(furnace, "time", SimpleNamespace(time=lambda: expires - 1))
                    elif expiry == "server":
                        clock = mock.patch.object(time, "time", return_value=expires - 20)
                with clock:
                    sent = furnace.run(op, "submit", client, binding=binding)
                if expiry is not None:
                    expected = {
                        "client": ("handoff_transport_cutoff", 0),
                        "server": ("handoff_server_admission_cutoff", 1),
                    }[expiry]
                    self.assertEqual((sent["reason"], calls.count("submit")), expected)
                    self.assertEqual(sent["status"], "blocked")
                    self.assertEqual(self.launches(), [])
                    return
                self.assertEqual(sent["status"], "unknown_effect")
                self.assertEqual(self.job(op.job_id)["spec"], op.spec(sent["source"]))
                if cancel:
                    self.settle(op.job_id, "RUNNING")
                    later = grant.expires_at + 5
                    with mock.patch.object(furnace, "time", SimpleNamespace(time=lambda: later)):
                        with self.assertRaisesRegex(furnace.FurnaceError, "handoff_expired_before_cancel"):
                            furnace.run(op, "cancel", client, binding=binding)
                        permit = permit_cancel(grant, principal="controller", now=later, expires_at=later + 600)
                        lost = furnace.run(op, "cancel", client, binding=binding, cancel_permit=permit)
                        self.assertEqual(lost["reason"], "remote_reply_unavailable")
                        for _ in range(2):
                            self.assertEqual(furnace.run(op, "status", client, binding=binding)["status"],
                                             "cancelled")
                            self.assertEqual(furnace.run(op, "cancel", client, binding=binding,
                                                         cancel_permit=permit)["status"], "cancelled")
                    self.assertEqual((calls.count("submit"), len(self.launches())), (1, 1))
                    return
                self.settle(op.job_id, "SUCCEEDED")
                if restart:
                    self.assertEqual(furnace.run(op, "status", client, binding=binding)["status"],
                                     "awaiting_collection")
                    upstream.LoopbackTests.reboot(self)
                    later = furnace.run(op, "status", client, binding=binding)
                    self.assertEqual((later["status"], later["reason"]), ("interrupted", "ended_before_restart"))
                    self.assertEqual(furnace.run(op, "collect", client, binding=binding)["status"], "interrupted")
                    self.assertEqual((calls.count("submit"), len(self.launches())), (1, 1))
                    return
                self.assertEqual(furnace.run(op, "collect", client, binding=binding)["status"],
                                 "collected_review_required")
                self.assertEqual(calls.count("submit"), 1)
                self.assertEqual(calls.count("collect"), 1)
                self.assertNotIn("purge", calls)
                self.assertEqual(len(self.launches()), 1)

        result = Wire("test_wire").run(unittest.TestResult())
        self.assertEqual(result.errors + result.failures + result.skipped, [])


if __name__ == "__main__":
    unittest.main()

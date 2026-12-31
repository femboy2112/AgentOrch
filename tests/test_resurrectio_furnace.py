"""Offline contract evidence for the operator-only Furnace adapter."""

import contextlib
import hashlib
import importlib.util
import json
import os
import subprocess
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
    Grant, operation_id, recover_binding, submission_binding,
)

JOB_ID = "672359cc1ce79889dac1dd696e4ef5ac"
PRINCIPAL = "bd751c37ecaaaf1e"
CUTOFF_FIXTURE_COMMIT = "c8a53f035002f313c7c054126af1abedf8678dfc"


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
        self.cutoff_refusal = None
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
            if self.cutoff_refusal is not None:
                return self.cutoff_refusal
        if action == "cancel":
            self.state = "CANCELED"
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
                fake.cutoff_refusal = (1, (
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

    def check_wire(self, checkout, *, bound=False, expiry=None):
        fixture = self.repo / "tests"
        fixture.mkdir()
        (fixture / "test_smoke.py").write_text(
            "import unittest\nclass Smoke(unittest.TestCase):\n    def test_synthetic(self):\n"
            "        self.assertEqual(2 + 2, 4)\n"
        )
        op = furnace.Operation.load({
            **self.config, "client_checkout": str(checkout), "commit": self.commit_all(),
            "job_id": operation_id("controller", "campaign", "wire", "verify", 1),
        })
        if bound:
            self.assertEqual(furnace.git(checkout, "rev-parse", "HEAD").decode().strip(), CUTOFF_FIXTURE_COMMIT)
            self.assertEqual(furnace.git(checkout, "status", "--porcelain", "--untracked-files=all"), b"")
            key_options = ()
        else:
            native = furnace.ToadRemote(op)
            key_options = native.command[3:]
        location = checkout / "tests/test_furnace_loopback.py"
        spec = importlib.util.spec_from_file_location("furnace_upstream_loopback", location)
        upstream = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(upstream)

        class Wire(upstream.OwnershipLoopbackTests):
            def test_wire(self):
                calls = []

                def client(args):
                    lose = "none" if expiry else "submit"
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
                self.settle(op.job_id, "SUCCEEDED")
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

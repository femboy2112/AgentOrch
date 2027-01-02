"""The joined path: graph node, typed proposal, operator broker, one Furnace send, pinned oracle.

Fixtures only: a loopback model daemon and a stand-in for the Furnace wire. The one test that drives
the candidate ToadstoolOS client and server runs over their own fake pipes when its checkout is named."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_resurrectio_furnace import PRINCIPAL, FakeRemote, upstream_loopback
from test_resurrectio_runtime import Daemon, write

from agy_orchestrator.execution import furnace, furnace_handoff
from agy_orchestrator.resurrectio import broker, cli, runtime
from agy_orchestrator.resurrectio.joined import INTENT, PENDING, PROPOSAL, SETTLED
from agy_orchestrator.resurrectio.runtime import Run
from agy_orchestrator.resurrectio.spec import Refused, Task, digest, source_files, tree_digest
from agy_orchestrator.resurrectio.state import Admission, Journal, Uncertain, private_dir
from scripts.resurrectio_fixture import NORMALIZE_SOLUTION, git, prepare_joined, write_json

BASE = b'print("A old")\n'
GOOD = b'print("A ready")\n'
WRONG = b'print("A wrong")\n'
ALSO_WRONG = b'print("A still wrong")\n'
RUN = "joined"
IMAGE = "e" * 40  # the commit the stand-in server says it was built from

# The adapter client and the broker command as two real processes, for the signals of a real kill.
SLOW_CLIENT = """
import json, os, sys, time
from pathlib import Path
marks, args = Path(sys.argv[1]), sys.argv[2:]
if args[0] == "doctor":
    print((marks / "doctor.json").read_text())
elif args[0] == "ready":
    print("ANSWER  YES  for catalog")
elif args[0] == "submit":
    (marks / "pid.new").write_text(str(os.getpid()))
    os.rename(marks / "pid.new", marks / "pid")
    time.sleep(60)
else:
    print("UNKNOWN (NO_RECORD)  " + args[1])
    sys.exit(1)
"""
BROKER_CHILD = """
import sys
from pathlib import Path
from agy_orchestrator.execution import furnace
from agy_orchestrator.resurrectio import cli
marks, state, grant, run_id = sys.argv[1:]

def stand_in(self, op):
    self.command = (sys.executable, "-B", str(Path(marks) / "client.py"), marks)
    self.cwd, self.state = marks, op.state_dir
    self.environment = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"}

furnace.ToadRemote.__init__ = stand_in
furnace.ToadRemote.supports_admission_cutoff = True
raise SystemExit(cli.main(["--state-dir", state, "broker", "step", "--grant", grant, run_id]))
"""


def attempt(content, previous=BASE):
    """One model session: a write and then an answer that claims success."""
    return [[write(content, previous, "a.py")], None]


class LostConnection(Exception):
    """Raised by a hook of the fake below: the real client then ends with this code, it does not raise."""

    code = 69


class KilledClient(LostConnection):
    code = -9


class Wire:
    """The Furnace side as the adapter sees it: a job exists only once a send placed it."""

    supports_admission_cutoff = True

    def __init__(self, *, finishes="SUCCEEDED", fails="EXIT"):
        self.jobs, self.calls, self.finishes, self.fails = {}, [], finishes, fails
        self.mutation, self.log = {}, b"\nRan 1 test in 0.001s\n\nOK\n"
        self.duplicate_submit = self.lose_submit = False
        self.refused_collects = 0
        self.on = {}

    def verbs(self, name):
        return [call for call in self.calls if call[0] == name]

    def _line(self, job):
        state = self.jobs.get(job)
        if state is None:
            return 1, f"UNKNOWN (NO_RECORD)  {job}\n".encode()
        reason = f" ({self.fails})" if state == "FAILED" else ""
        return int(state == "FAILED"), f"{state}{reason}  {job}\n".encode()

    def __call__(self, args):
        self.calls.append(args)
        try:
            return self._answer(args)
        except LostConnection as ended:
            return ended.code, b""

    def _answer(self, args):
        verb = args[0]
        self.on.get(verb, lambda _args: None)(args)
        if verb == "doctor":
            return 0, furnace.encode({"caller": {"principal": PRINCIPAL, "role": "job"},
                                     "catalog_sha256": furnace.CATALOG_SHA256, "enforce": True,
                                     "environment": {"schema": 1, "image": IMAGE, "packages": None}})
        if verb == "ready":
            return 0, b"ANSWER  YES  for catalog\n"
        if verb == "submit":
            job = args[args.index("--job-id") + 1]
            self.jobs[job] = self.finishes
            self.on.get("placed", lambda _args: None)(args)
            if self.lose_submit:
                raise subprocess.TimeoutExpired("fake scoped send", 1)
            code, line = self._line(job)
            return code, line * (2 if self.duplicate_submit else 1)
        job = args[1]
        if verb == "cancel":
            self.jobs[job] = "CANCELED"
        if verb == "collect" and self.refused_collects:
            self.refused_collects -= 1
            return 1, b"REFUSED  not collected\n"
        if verb == "collect":
            results = Path(args[args.index("--out") + 1])
            state_dir = results.parent
            op = SimpleNamespace(state_dir=state_dir, job_id=job, recipe="python-unittest",
                                 params=(("testdir", "tests"),),
                                 spec=lambda source: {"schema": 1, "job_id": job, "recipe": "python-unittest",
                                                      "params": {"testdir": "tests"}, "source": source,
                                                      "wall_seconds": 60})
            receipt = FakeRemote(op)
            receipt.state, receipt.mutation, receipt.log = self.jobs[job], self.mutation, self.log
            receipt.reason = self.fails if self.jobs[job] == "FAILED" else None
            receipt.write_receipt(results / job)
            self.on.get("collected", lambda _args: None)(args)
            return 0, b"COLLECTED\n"
        return self._line(job)


class Joined(unittest.TestCase):
    def setUp(self):
        self.fixture()

    def fixture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = self.root = Path(temporary.name).resolve()
        self.state = private_dir(root / "state")
        self.furnace_state = root / "furnace-state"
        self.admission = Admission(root / "admission")
        self.repo = root / "source"
        (self.repo / "tests").mkdir(parents=True)
        git(self.repo, "init", "--quiet", "--object-format=sha1", "--template=")
        (self.repo / "a.py").write_bytes(BASE)
        (self.repo / "source.txt").write_text("reviewed\n")
        (self.repo / "tests/test_smoke.py").write_text(
            "import unittest\n\n\nclass Smoke(unittest.TestCase):\n"
            "    def test_synthetic(self):\n        self.assertEqual(2 + 2, 4)\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "Synthetic joined baseline")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        oracle = root / "oracle.json"
        write_json(oracle, {"version": 1, "entrypoint": "a.py", "cases": [
            {"stdin": word, "stdout": "A ready\n"} for word in ("first\n", "second\n")]})
        self.oracle = {"path": str(oracle), "sha256": digest(oracle.read_bytes())}

    def manifest(self, port, **node):
        node = {"id": "a", "after": [], "objective": "Make a.py print the ready line",
                "write_paths": ["a.py"], "oracle": self.oracle, "furnace": "python-tests", **node}
        return json.dumps({
            "version": 1, "id": RUN, "repository": str(self.repo), "commit": self.commit,
            "objective": "Finish the reviewed graph", "read_paths": ["a.py"], "write_paths": ["a.py"],
            "allow_cloud_source": True, "oracle": self.oracle, "mode": "master", "port": port,
            "graph": [node]}).encode()

    def grant(self, **changes):
        fields = {"schema": 1, "grant_id": "grant-one", "principal": "controller", "campaign": "campaign",
                  "furnace_principal": PRINCIPAL, "client_checkout": str(self.root / "client"),
                  "state_dir": str(self.furnace_state), "repository": str(self.repo), "commit": self.commit,
                  "profile": "python-tests", "count": 2, "expires_at": int(time.time()) + 300, **changes}
        return broker.JobGrant.parse(json.dumps(fields).encode())

    def two_nodes(self, port, second, **node):
        """Node a as usual, and a second one that writes b.py."""
        (self.repo / "b.py").write_bytes(BASE)
        git(self.repo, "add", "b.py")
        git(self.repo, "commit", "-qm", "A second synthetic program")
        self.commit = git(self.repo, "rev-parse", "HEAD")
        oracle = self.root / "oracle-b.json"
        write_json(oracle, {"version": 1, "entrypoint": "b.py", "cases": [
            {"stdin": word, "stdout": "A ready\n"} for word in ("first\n", "second\n")]})
        data = json.loads(self.manifest(port))
        data["read_paths"] = data["write_paths"] = ["a.py", "b.py"]
        data["graph"].append({"id": second, "after": [], "objective": "Make b.py print the ready line",
                              "write_paths": ["b.py"],
                              "oracle": {"path": str(oracle), "sha256": digest(oracle.read_bytes())}, **node})
        return json.dumps(data).encode()

    def graph(self, daemon=None, raw=None):
        if daemon is not None:
            raw = self.manifest(daemon.server.server_port)
        with Journal(self.state, RUN, create=True) as journal:
            Run(journal, self.admission, lambda: False).execute(raw)
            return journal.inspect(events=True)

    def step(self, wire, grant, **kwargs):
        return broker.step(self.state, RUN, grant, principal="controller", client=wire, **kwargs)

    def cancel(self, wire, grant):
        return broker.cancel(self.state, RUN, grant, principal="controller", client=wire)

    def checkpoint(self, key):
        with Journal(self.state, RUN) as journal:
            return journal.get(key)

    def assert_waiting(self, view, attempt_number=1):
        self.assertEqual((view["status"], view["detail"].get("attempt"), view["artifact"]),
                         ("waiting_for_broker", attempt_number, None), view)

    def assert_nothing_sent(self, wire):
        self.assertEqual((wire.verbs("submit"), wire.jobs), ([], {}))


class JoinedPathTests(Joined):
    def test_green_is_proposed_granted_recorded_sent_once_and_accepted_by_the_oracle(self):
        wire, grant = Wire(), self.grant(count=1)
        seen = {}

        def before_the_bytes_leave(args):
            job = args[args.index("--job-id") + 1]
            seen["intent"] = self.checkpoint(INTENT.format("a", 1))["operation"]["job_id"] == job
            seen["adapter"] = json.loads((self.furnace_state / f"{job}.json").read_text())["reason"]
            seen["handoff"] = (self.furnace_state / "handoffs" / f"{job}.json").is_file()

        wire.on["submit"] = before_the_bytes_leave
        with Daemon(attempt(GOOD)) as daemon:
            view = self.graph(daemon)
            self.assert_waiting(view)
            self.assert_nothing_sent(wire)
            proposal = self.checkpoint(PROPOSAL.format("a", 1))
            self.assertEqual((proposal["profile"], proposal["base_commit"], proposal["files"]),
                             ("python-tests", self.commit, {"a.py": GOOD.decode()}))
            self.assertEqual(self.step(wire, grant)["status"], "settled")
            view = self.graph()
        self.assertEqual(view["status"], "review_required", view)
        self.assertEqual(seen, {"intent": True, "adapter": "send_intent_persisted", "handoff": True})
        self.assertEqual(len(wire.verbs("submit")), 1)
        run = self.state / RUN
        self.assertEqual((run / "artifact/a.py").read_bytes(), GOOD)
        self.assertEqual((self.repo / "a.py").read_bytes(), BASE)
        receipt = json.loads((run / "receipt.json").read_text())
        node = receipt["candidate"]["nodes"]["a"]
        self.assertEqual((node["status"], node["furnace"]["job_status"], receipt["model"]["route"]),
                         ("verified", "collected_review_required", "loopback"))
        # The sent commit is the pinned base with exactly the proposed file, and nothing else moved.
        sent = run / "candidate-a-1"
        self.assertEqual(node["furnace"]["commit"], git(sent, "rev-parse", "refs/heads/candidate"))
        self.assertEqual(git(sent, "diff", "--name-only", self.commit, node["furnace"]["commit"]), "a.py")
        self.assertEqual(git(sent, "show", node["furnace"]["commit"] + ":a.py"), GOOD.decode().strip())
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.commit)

    def test_red_job_runs_the_oracle_rejects_the_graph_repairs_and_does_not_finish(self):
        wire, grant = Wire(), self.grant()
        with Daemon(attempt(WRONG) + attempt(ALSO_WRONG, WRONG)) as daemon:
            self.assert_waiting(self.graph(daemon))
            self.assertEqual(self.step(wire, grant)["job"], "collected_review_required")
            self.assert_waiting(self.graph(), 2)  # rejected: a second session ran and proposed again
            self.assertIn("oracle stayed red", json.dumps(daemon.requests[2]["messages"]))
            self.assertEqual(self.step(wire, grant)["job"], "collected_review_required")
            view = self.graph()
        self.assertEqual((view["status"], view["detail"], view["artifact"]),
                         ("failed", {"error": "graph_node_not_independently_verified"}, None), view)
        node = next(e["detail"] for e in view["events"] if e["kind"] == "graph_node")
        self.assertEqual((node["status"], node["error"], node["furnace"]["job_status"]),
                         ("failed", "oracle_rejected", "collected_review_required"))
        self.assertEqual(len({job for job in wire.jobs}), 2)
        self.assertEqual(len(wire.verbs("submit")), 2)
        self.assertFalse((self.state / RUN / "artifact").exists())

    def test_a_rejected_first_attempt_can_be_repaired_to_green(self):
        wire, grant = Wire(), self.grant()
        with Daemon(attempt(WRONG) + attempt(GOOD, WRONG)) as daemon:
            self.graph(daemon)
            self.step(wire, grant)
            self.assert_waiting(self.graph(), 2)
            self.step(wire, grant)
            view = self.graph()
        self.assertEqual(view["status"], "review_required", view)
        self.assertEqual((self.state / RUN / "artifact/a.py").read_bytes(), GOOD)

    def test_a_failed_job_is_repaired_and_an_unchanged_repair_is_not_sent(self):
        wire, grant = Wire(finishes="FAILED"), self.grant()
        with Daemon(attempt(GOOD) + [None]) as daemon:
            self.graph(daemon)
            self.assertEqual(self.step(wire, grant)["job"], "task_failed")
            view = self.graph()
        node = next(e["detail"] for e in view["events"] if e["kind"] == "graph_node")
        self.assertEqual((view["status"], node["error"]), ("failed", "no_change"), view)
        self.assertEqual(len(wire.verbs("submit")), 1)

    def after_a_failure(self, reason):
        """One job that fails for this reason, with a good candidate and a second session ready to repair it."""
        self.fixture()
        wire, grant = Wire(finishes="FAILED", fails=reason), self.grant()
        with Daemon(attempt(GOOD) + attempt(ALSO_WRONG, GOOD)) as daemon:
            self.assert_waiting(self.graph(daemon))
            job = self.step(wire, grant)["job"]
            view = self.graph()
        self.assertEqual(len(wire.verbs("submit")), 1)
        self.assertIsNotNone(self.checkpoint(SETTLED.format("a", 1))["receipt_sha256"])  # a checked receipt came down
        repairs = [e["detail"]["error"] for e in view["events"] if e["kind"] == "furnace_repair"]
        return job, view, repairs, len(daemon.requests)

    def test_a_job_ended_by_guard_memory_or_wall_limit_is_not_judged_and_not_repaired(self):
        for reason in ("GUARD", "OOM", "TIMEOUT"):
            with self.subTest(reason=reason):
                job, view, repairs, chats = self.after_a_failure(reason)
                self.assertEqual((job, repairs, chats), ("infrastructure_failed", [], 2), view)
                self.assertEqual((view["status"], view["artifact"]), ("failed", None), view)
                node = next(e["detail"] for e in view["events"] if e["kind"] == "graph_node")
                self.assertEqual((node["error"], node["furnace"]["job_status"]),
                                 ("furnace_job_not_usable", "infrastructure_failed"))

    def test_a_job_whose_tests_failed_is_judged_and_repaired(self):
        job, view, repairs, chats = self.after_a_failure("EXIT")
        self.assertEqual((job, repairs, chats), ("task_failed", ["furnace_job_failed"], 4), view)
        self.assert_waiting(view, 2)

    def test_the_grant_count_bounds_the_sends(self):
        wire, grant = Wire(), self.grant(count=1)
        with Daemon(attempt(WRONG) + attempt(GOOD, WRONG)) as daemon:
            self.graph(daemon)
            self.step(wire, grant)
            self.assert_waiting(self.graph(), 2)
        with self.assertRaisesRegex(Refused, "count is exhausted"):
            self.step(wire, grant)
        with self.assertRaisesRegex(Refused, "different grant already used this grant ID"):
            self.step(wire, self.grant(count=2))
        self.assertEqual(len(wire.verbs("submit")), 1)
        self.assertFalse((self.state / RUN / "artifact").exists())

    def proposed(self, content=GOOD):
        with Daemon(attempt(content)) as daemon:
            self.assert_waiting(self.graph(daemon))
            self.requests = daemon.requests

    def test_the_adopted_client_without_a_cutoff_sends_nothing(self):
        self.proposed()
        wire = Wire()
        wire.supports_admission_cutoff = False
        with self.assertRaisesRegex(furnace.FurnaceError, "reviewed_admission_cutoff_required"):
            self.step(wire, self.grant())
        self.assertEqual(wire.calls, [])
        self.assertIsNone(self.checkpoint(INTENT.format("a", 1)))  # nothing counted or recorded
        self.assertEqual(list(self.furnace_state.iterdir()), [self.furnace_state / "broker.lock"])
        self.assert_waiting(self.graph())
        self.assertEqual(self.step(Wire(), self.grant())["status"], "settled")

    def test_a_grant_for_anything_else_sends_nothing(self):
        self.proposed()
        wire = Wire()
        other = self.root / "other"
        other.mkdir()
        for changes, reason in (({"commit": "b" * 40}, "another commit"),
                                ({"repository": str(other)}, "another repository"),
                                ({"principal": "someone"}, "wrong principal")):
            with self.subTest(reason=reason), self.assertRaisesRegex(Refused, reason):
                self.step(wire, self.grant(**changes))
        with self.assertRaisesRegex(Refused, "invalid job grant scope"):
            self.grant(profile="interactive-shell")
        with self.assertRaisesRegex(furnace.FurnaceError, "furnace_principal_changed"):
            self.step(wire, self.grant(furnace_principal="0" * 16))
        with self.assertRaisesRegex(Refused, "separate from run state"):
            self.step(wire, self.grant(state_dir=str(self.state / "inside")))
        self.assert_nothing_sent(wire)

    def test_a_proposal_changed_after_the_node_wrote_it_is_refused(self):
        self.proposed()
        wire, grant = Wire(), self.grant()
        key = PROPOSAL.format("a", 1)
        record = self.checkpoint(key)
        for change, reason in (
            ({"files": {"a.py": WRONG.decode()}}, "own tree digest"),
            ({"files": {"tests/test_smoke.py": "x"}}, "outside the task's grant"),
            ({"profile": "other"}, "outside the task's grant"),
            ({"base_commit": "b" * 40}, "outside the task's grant"),
            ({"command": "sh"}, "outside the task's grant"),
        ):
            with Journal(self.state, RUN) as journal:
                journal.record("tamper", {}, **{key: {**record, **change}})
            with self.subTest(change=sorted(change)), self.assertRaisesRegex(Refused, reason):
                self.step(wire, grant)
        self.assert_nothing_sent(wire)

    def test_revoke_before_the_send_and_at_the_last_check_sends_nothing(self):
        self.proposed()
        grant, wire = self.grant(), Wire()
        wire.on["ready"] = lambda _args: broker.revoke(grant, principal="controller")
        with self.assertRaisesRegex(Refused, "revoked"):
            self.step(wire, grant)
        self.assertEqual([call[0] for call in wire.calls], ["doctor", "ready"])
        self.assertEqual(list(self.furnace_state.glob("*.json")), [])  # no send intent either
        wire.on.clear()
        with self.assertRaisesRegex(Refused, "revoked"):
            self.step(wire, grant)
        self.assert_nothing_sent(wire)

    def test_revoke_after_the_send_still_reads_back_but_allows_no_repair_send(self):
        wire, grant = Wire(finishes="RUNNING"), self.grant()
        with Daemon(attempt(WRONG) + attempt(GOOD, WRONG)) as daemon:
            self.graph(daemon)
            self.assertEqual(self.step(wire, grant)["status"], "waiting")
            broker.revoke(grant, principal="controller")
            wire.jobs = dict.fromkeys(wire.jobs, "SUCCEEDED")
            self.assertEqual(self.step(wire, grant)["status"], "settled")
            self.assert_waiting(self.graph(), 2)
        with self.assertRaisesRegex(Refused, "revoked"):
            self.step(wire, grant)
        self.assertEqual(len(wire.verbs("submit")), 1)

    def test_expiry_stops_a_send_but_not_the_reading_back_of_one(self):
        self.proposed()
        wire = Wire(finishes="RUNNING")
        with self.assertRaisesRegex(Refused, "expired"):
            self.step(wire, self.grant(expires_at=int(time.time()) - 1))
        self.assert_nothing_sent(wire)
        grant = self.grant(expires_at=int(time.time()) + 60)
        self.assertEqual(self.step(wire, grant)["status"], "waiting")
        wire.jobs = dict.fromkeys(wire.jobs, "SUCCEEDED")
        with patch.object(time, "time", return_value=grant.expires_at + 30):
            self.assertEqual(self.step(wire, grant)["job"], "collected_review_required")
        self.assertEqual(self.graph()["status"], "review_required")
        self.assertEqual(len(wire.verbs("submit")), 1)

    def test_nothing_is_sent_once_the_run_can_no_longer_judge_it(self):
        self.proposed()
        wire = Wire()
        with patch.object(time, "time", return_value=time.time() + runtime.MAX_RUN_SECONDS + 1), \
                self.assertRaisesRegex(Refused, "run deadline has passed"):
            self.step(wire, self.grant(expires_at=int(time.time()) + 3000))
        self.assert_nothing_sent(wire)

    def test_cancel_before_the_send_settles_without_one_and_the_node_is_not_repaired(self):
        self.proposed()
        wire, grant = Wire(), self.grant()
        self.assertEqual(self.cancel(wire, grant)["job"], "cancelled")
        self.assertEqual(self.step(wire, grant)["job"], "cancelled")
        view = self.graph()
        node = next(e["detail"] for e in view["events"] if e["kind"] == "graph_node")
        self.assertEqual((view["status"], node["error"]), ("failed", "furnace_job_not_usable"), view)
        self.assertEqual(wire.calls, [])

    def test_nothing_is_sent_unless_the_graph_is_waiting_for_it(self):
        self.proposed()
        wire = Wire()
        for status in ("blocked", "interrupted", "unknown_effect", "verifying"):
            with Journal(self.state, RUN) as journal:
                journal.status(status)
            with self.subTest(status=status), self.assertRaisesRegex(Refused, "not waiting for this job"):
                self.step(wire, self.grant())
        self.assert_nothing_sent(wire)

    def test_a_cancelled_run_sends_nothing_and_its_sent_job_can_still_be_cancelled(self):
        self.proposed()
        with Journal(self.state, RUN) as journal:
            journal.cancel()
        wire = Wire()
        with self.assertRaisesRegex(Refused, "cancelled, finished or interrupted"):
            self.step(wire, self.grant())
        self.assert_nothing_sent(wire)

        self.fixture()
        self.proposed()
        wire, grant = Wire(finishes="RUNNING"), self.grant(expires_at=int(time.time()) + 60)
        self.step(wire, grant)
        with Journal(self.state, RUN) as journal:
            journal.cancel()
        with patch.object(time, "time", return_value=grant.expires_at + 5):  # needs the cancel permit
            self.assertEqual(self.cancel(wire, grant)["job"], "cancelled")
        self.assertEqual(wire.verbs("cancel"), [("cancel", next(iter(wire.jobs)))])
        self.assertEqual(self.graph()["status"], "cancelled")

    def test_a_cancel_that_arrives_during_a_broker_step_stops_the_send(self):
        self.proposed()
        wire, seen = Wire(), []

        def cancel_now(_args):
            with Journal(self.state, RUN) as journal:
                journal.cancel()
                seen.append(journal.get("status"))

        wire.on["ready"] = cancel_now
        with self.assertRaisesRegex(Refused, "cancelled, finished or interrupted"):
            self.step(wire, self.grant())
        self.assertEqual(seen, ["waiting_for_broker"])  # the broker holds the run: only the request shows
        self.assertEqual([call[0] for call in wire.calls], ["doctor", "ready"])
        self.assertEqual(list(self.furnace_state.glob("*.json")), [])
        self.assert_nothing_sent(wire)

    def test_a_manifest_changed_after_the_run_was_pinned_sends_nothing(self):
        self.proposed()
        wire = Wire()
        manifest = self.state / RUN / "manifest.json"
        data = json.loads(manifest.read_bytes())
        manifest.write_bytes(json.dumps({**data, "objective": "Something else"}).encode())
        with self.assertRaisesRegex(Refused, "differs from the pinned task"):
            self.step(wire, self.grant())
        self.assert_nothing_sent(wire)

    def test_a_grant_changed_after_an_operation_was_recorded_sends_nothing(self):
        self.proposed()
        wire, grant = Wire(), self.grant()

        def hang(_args):
            raise subprocess.TimeoutExpired("fake preflight", 1)

        wire.on["ready"] = hang
        with self.assertRaises(subprocess.TimeoutExpired):
            self.step(wire, grant)  # recorded, not sent
        self.assertIsNotNone(self.checkpoint(INTENT.format("a", 1)))
        wire.on.clear()
        with self.assertRaisesRegex(Refused, "grant changed after this operation was recorded"):
            self.step(wire, self.grant(expires_at=grant.expires_at + 60))
        self.assert_nothing_sent(wire)
        self.assertEqual(self.step(wire, grant)["status"], "settled")
        self.assertEqual(len(wire.verbs("submit")), 1)

    def test_grant_state_that_lost_a_sent_operation_neither_sends_nor_settles(self):
        """As when the state folder's disk is not mounted, or the folder was emptied or put elsewhere."""
        self.proposed()
        wire, grant = Wire(finishes="RUNNING"), self.grant()
        self.assertEqual(self.step(wire, grant)["status"], "waiting")
        kept = self.furnace_state.rename(self.root / "kept")
        calls = list(wire.calls)
        for action in (self.step, self.cancel):
            with self.subTest(action=action.__name__), \
                    self.assertRaisesRegex(Uncertain, "does not hold an operation this run recorded"):
                action(wire, grant)
        self.assertEqual(wire.calls, calls)
        self.assertIsNone(self.checkpoint(SETTLED.format("a", 1)))
        shutil.rmtree(self.furnace_state)
        kept.rename(self.furnace_state)  # mounted again: the same job is read back
        wire.jobs = dict.fromkeys(wire.jobs, "SUCCEEDED")
        self.assertEqual(self.step(wire, grant)["status"], "settled")
        self.assertEqual(len(wire.verbs("submit")), 1)

    def lose_state_then_refuse(self, wire, grant):
        """The state folder goes between two operations. Nothing may be sent; then it is put back."""
        kept = self.furnace_state.rename(self.root / "kept")
        calls = list(wire.calls)
        with self.assertRaisesRegex(Uncertain, "does not hold an operation this run recorded"):
            self.step(wire, grant)
        self.assertEqual(wire.calls, calls)
        shutil.rmtree(self.furnace_state)
        kept.rename(self.furnace_state)

    def test_grant_state_lost_between_attempts_does_not_start_the_count_again(self):
        wire, grant = Wire(), self.grant(count=1)
        with Daemon(attempt(WRONG) + attempt(GOOD, WRONG)) as daemon:
            self.graph(daemon)
            self.step(wire, grant)
            self.assert_waiting(self.graph(), 2)
        self.lose_state_then_refuse(wire, grant)
        self.assertIsNone(self.checkpoint(INTENT.format("a", 2)))
        with self.assertRaisesRegex(Refused, "count is exhausted"):
            self.step(wire, grant)
        self.assertEqual(len(wire.verbs("submit")), 1)

    def test_grant_state_lost_between_attempts_does_not_lift_a_revocation(self):
        wire, grant = Wire(), self.grant(count=2)
        with Daemon(attempt(WRONG) + attempt(GOOD, WRONG)) as daemon:
            self.graph(daemon)
            self.step(wire, grant)
            self.assert_waiting(self.graph(), 2)
        broker.revoke(grant, principal="controller")
        self.lose_state_then_refuse(wire, grant)
        with self.assertRaisesRegex(Refused, "revoked"):
            self.step(wire, grant)
        self.assertEqual(len(wire.verbs("submit")), 1)

    def test_grant_state_lost_between_nodes_does_not_start_the_count_again(self):
        wire = Wire()
        with Daemon(attempt(GOOD) + [[write(GOOD, BASE, "b.py")], None]) as daemon:
            raw = self.two_nodes(daemon.server.server_port, "b", after=["a"], furnace="python-tests")
            self.graph(raw=raw)
            grant = self.grant(count=1)
            self.step(wire, grant)
            self.assertEqual(self.graph()["detail"]["node"], "b")
        self.lose_state_then_refuse(wire, grant)
        with self.assertRaisesRegex(Refused, "count is exhausted"):
            self.step(wire, grant)
        self.assertEqual(len(wire.verbs("submit")), 1)

    def test_a_grant_whose_state_folder_has_no_parent_is_refused_and_not_started_afresh(self):
        self.proposed()
        gone = self.root / "not mounted"
        wire, grant = Wire(), self.grant(state_dir=str(gone / "state"))
        for action in (lambda: self.step(wire, grant), lambda: self.cancel(wire, grant),
                       lambda: broker.revoke(grant, principal="controller")):
            with self.assertRaisesRegex(furnace.FurnaceError, "state_parent_directory_missing"):
                action()
        self.assertFalse(gone.exists())
        self.assert_nothing_sent(wire)
        out = StringIO()
        with redirect_stdout(out):  # the run state is held to the same rule
            code = cli.main(["--state-dir", str(gone / "runs"), "status", RUN])
        self.assertEqual((code, json.loads(out.getvalue())["status"], gone.exists()), (1, "blocked", False))

    def test_a_job_that_ended_before_a_restart_settles_as_unusable_and_not_as_green(self):
        self.proposed()
        wire, grant = Wire(finishes="RUNNING"), self.grant()
        self.assertEqual(self.step(wire, grant)["status"], "waiting")
        [job] = wire.jobs

        def after_restart(args):
            if args[0] == "status":
                return 0, (f"SUCCEEDED  {job}  last seen; she has restarted since; what she held of it in RAM is "
                           "gone, and no collect of it is on record here\n").encode()
            return (1, b"UNKNOWN_JOB  no such job\n") if args[0] == "collect" else wire(args)

        after_restart.supports_admission_cutoff = True
        self.assertEqual(self.step(after_restart, grant)["job"], "interrupted")
        view = self.graph()
        self.assertEqual((view["status"], view["artifact"]), ("failed", None), view)
        self.assertEqual(len(wire.verbs("submit")), 1)

    def test_only_the_named_principal_revokes(self):
        with self.assertRaisesRegex(Refused, "wrong principal"):
            broker.revoke(self.grant(), principal="someone")
        self.assertFalse((self.furnace_state / "revoked").exists())

    def test_a_failed_job_whose_receipt_did_not_come_down_is_collected_again(self):
        self.proposed()
        wire, grant = Wire(finishes="FAILED"), self.grant()
        wire.refused_collects = 1
        result = self.step(wire, grant)
        self.assertEqual((result["status"], result["job"], result["reason"]),
                         ("waiting", "task_failed", "no_collected_receipt"), result)
        self.assertIsNone(self.checkpoint(SETTLED.format("a", 1)))
        self.assertEqual(self.step(wire, grant), {"status": "settled", "job": "task_failed", "reason": None})
        self.assertIsNotNone(self.checkpoint(SETTLED.format("a", 1))["receipt_sha256"])
        self.assertEqual(len(wire.verbs("submit")), 1)

    def test_a_job_that_is_not_judged_is_settled_without_a_receipt(self):
        self.proposed()
        wire, grant = Wire(finishes="RUNNING"), self.grant()
        self.step(wire, grant)
        wire.refused_collects = 1
        self.assertEqual(self.cancel(wire, grant),
                         {"status": "settled", "job": "cancelled", "reason": "no_collected_receipt"})

    def test_a_kill_or_a_closed_terminal_during_the_send_takes_the_client_with_it(self):
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=number.name):
                self.fixture()
                self.proposed()
                marks = self.root / "marks"
                marks.mkdir()
                (marks / "client.py").write_text(SLOW_CLIENT)
                (marks / "doctor.json").write_bytes(furnace.encode({
                    "caller": {"principal": PRINCIPAL, "role": "job"},
                    "catalog_sha256": furnace.CATALOG_SHA256, "enforce": True}))
                grant = marks / "grant.json"
                grant.write_text(json.dumps({
                    "schema": 1, "grant_id": "grant-kill", "principal": broker.principal_name(),
                    "campaign": "campaign", "furnace_principal": PRINCIPAL,
                    "client_checkout": str(self.root / "client"), "state_dir": str(self.furnace_state),
                    "repository": str(self.repo), "commit": self.commit, "profile": "python-tests",
                    "count": 1, "expires_at": int(time.time()) + 300}))
                grant.chmod(0o600)
                command = subprocess.Popen(
                    (sys.executable, "-B", "-c", BROKER_CHILD, str(marks), str(self.state), str(grant), RUN),
                    cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
                self.addCleanup(command.stdout.close)
                self.addCleanup(command.kill)
                deadline = time.monotonic() + 60
                while not (marks / "pid").exists() and command.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((marks / "pid").exists(), "the send never started")
                client = int((marks / "pid").read_text())
                command.send_signal(number)
                out = command.communicate(timeout=60)[0]
                try:
                    os.killpg(client, signal.SIGKILL)  # it leads its own session
                    survived = True
                except ProcessLookupError:
                    survived = False
                self.assertFalse(survived, "the send client outlived the broker")
                result = json.loads(out)
                self.assertEqual((result["status"], result["reason"]), ("waiting", "NO_RECORD"), result)

    def test_a_kill_outside_the_send_is_reported_and_sends_nothing(self):
        self.proposed()
        wire = Wire()
        wire.on["ready"] = lambda _args: os.kill(os.getpid(), signal.SIGTERM)
        path = self.root / "grant.json"
        path.write_text(json.dumps({
            "schema": 1, "grant_id": "grant-int", "principal": broker.principal_name(), "campaign": "campaign",
            "furnace_principal": PRINCIPAL, "client_checkout": str(self.root / "client"),
            "state_dir": str(self.furnace_state), "repository": str(self.repo), "commit": self.commit,
            "profile": "python-tests", "count": 1, "expires_at": int(time.time()) + 300}))
        path.chmod(0o600)
        unhandled = []
        previous = signal.signal(signal.SIGTERM, lambda *_: unhandled.append(True))
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        mine = signal.getsignal(signal.SIGTERM)
        with patch.object(furnace, "ToadRemote", lambda _op: wire):
            code, result = broker.command(self.state, "step", path, RUN)
        self.assertIs(signal.getsignal(signal.SIGTERM), mine)  # put back afterwards
        self.assertEqual((code, result, unhandled),
                         (1, {"status": "unavailable",
                              "reason": "local_operation_interrupted_or_unreadable"}, []))
        self.assert_nothing_sent(wire)

    def test_two_furnace_nodes_send_one_job_each(self):
        wire = Wire()
        with Daemon(attempt(GOOD) + [[write(GOOD, BASE, "b.py")], None]) as daemon:
            raw = self.two_nodes(daemon.server.server_port, "b", after=["a"], furnace="python-tests")
            self.assert_waiting(self.graph(raw=raw))
            grant = self.grant()
            self.assertEqual(self.step(wire, grant)["status"], "settled")
            self.assertEqual(self.graph()["detail"]["node"], "b")
            self.assertEqual(self.step(wire, grant)["status"], "settled")
            view = self.graph()
        self.assertEqual(view["status"], "review_required", view)
        self.assertEqual((len(wire.verbs("submit")), len(wire.jobs)), (2, 2))
        for name in ("a.py", "b.py"):
            self.assertEqual((self.state / RUN / "artifact" / name).read_bytes(), GOOD)

    def test_a_proposal_over_another_dependency_state_is_refused(self):
        wire = Wire()
        with Daemon(attempt(GOOD) + [[write(GOOD, BASE, "b.py")], None]) as daemon:
            raw = self.two_nodes(daemon.server.server_port, "b", after=["a"], furnace="python-tests")
            self.graph(raw=raw)
            self.step(wire, self.grant())
            self.assertEqual(self.graph()["detail"]["node"], "b")
        key = PROPOSAL.format("b", 1)
        record = self.checkpoint(key)
        task = Task.parse((self.state / RUN / "manifest.json").read_bytes())
        # b reads a.py as node a left it. Its proposal may not carry other bytes there.
        files = {**record["files"], "a.py": WRONG.decode()}
        tree = {**source_files(task), **{name: body.encode() for name, body in files.items()}}
        with Journal(self.state, RUN) as journal:
            journal.record("tamper", {}, **{key: {**record, "files": files, "tree_sha256": tree_digest(tree)}})
        view = self.graph()
        self.assertEqual((view["status"], view["artifact"]), ("unknown_effect", None), view)

    def test_a_repair_checkpoint_never_stands_for_another_nodes_session(self):
        wire = Wire()
        replies = attempt(WRONG) + attempt(GOOD, WRONG) + [[write(GOOD, BASE, "b.py")], None]
        with Daemon(replies) as daemon:
            self.graph(raw=self.two_nodes(daemon.server.server_port, "a-2"))
            grant = self.grant()
            self.step(wire, grant)
            self.assert_waiting(self.graph(), 2)
            self.step(wire, grant)
            view = self.graph()
        self.assertEqual((view["status"], len(daemon.requests)), ("review_required", 6), view)

    def test_a_record_and_receipt_that_agree_on_the_wrong_thing_are_refused(self):
        for forged in ("intent", "operation_commit", "source_commit"):
            with self.subTest(forged=forged):
                self.fixture()
                self.proposed()
                wire = Wire()
                self.step(wire, self.grant())
                key = SETTLED.format("a", 1)
                settled = self.checkpoint(key)
                record_path = self.furnace_state / f"{settled['operation_id']}.json"
                record = json.loads(record_path.read_bytes())
                folder = self.furnace_state / "results" / settled["operation_id"]
                if forged == "intent":
                    record["intent_sha256"] = "0" * 64
                elif forged == "operation_commit":
                    settled["operation"]["commit"] = "b" * 40
                    record["intent_sha256"] = furnace.Operation.load(settled["operation"]).intent()
                op = furnace.Operation.load(settled["operation"])
                if forged == "source_commit":
                    record["source"]["commit"] = "b" * 40
                    spec = op.spec(record["source"])
                    work = {name: value for name, value in spec.items() if name != "job_id"}
                    receipt = json.loads((folder / "receipt.json").read_bytes())
                    receipt.update(source=record["source"], spec_sha256=digest(furnace.encode(spec)),
                                   work_sha256=digest(furnace.encode(work)))
                    (folder / "receipt.json").write_bytes(furnace.encode(receipt))
                    settled["receipt_sha256"] = digest((folder / "receipt.json").read_bytes())
                # The receipt checker is content: only the graph's tie to the rebuilt commit is left.
                self.assertEqual(furnace.verify_result(op, record, folder),
                                 (settled["status"], settled["receipt_sha256"]))
                record_path.write_bytes(furnace.encode(record))
                with Journal(self.state, RUN) as journal:
                    journal.record("tamper", {}, **{key: settled})
                view = self.graph()
                self.assertEqual((view["status"], view["artifact"]), ("unknown_effect", None), view)

    def test_a_forged_receipt_is_never_accepted(self):
        for mutation in ({"source": {"commit": "b" * 40}}, {"principal": "0" * 16},
                         {"recipe": "smoke-c"}, {"spec_sha256": "0" * 64}):
            with self.subTest(mutation=sorted(mutation)):
                self.fixture()
                self.proposed()
                wire = Wire()
                wire.mutation = mutation
                self.assertEqual(self.step(wire, self.grant())["job"], "collection_mismatch")
                view = self.graph()
                self.assertEqual((view["status"], view["artifact"]), ("failed", None), view)

    def test_a_receipt_changed_after_settlement_stops_the_graph(self):
        self.proposed()
        wire = Wire()
        self.step(wire, self.grant())
        receipt = self.furnace_state / "results" / next(iter(wire.jobs)) / "receipt.json"
        changed = json.loads(receipt.read_text())
        receipt.write_bytes(furnace.encode({**changed, "note": "added later"}))
        view = self.graph()
        self.assertEqual((view["status"], view["artifact"]), ("unknown_effect", None), view)

    def test_a_settlement_naming_another_commit_or_an_unsent_green_is_refused(self):
        self.proposed()
        wire = Wire()
        self.step(wire, self.grant())
        key = SETTLED.format("a", 1)
        settled = self.checkpoint(key)
        for change in ({"commit": "b" * 40}, {"operation_id": "0" * 32}, {"receipt_sha256": "0" * 64}):
            with Journal(self.state, RUN) as journal:
                journal.record("tamper", {}, **{key: {**settled, **change}})
            with self.subTest(change=sorted(change)):
                view = self.graph()
                self.assertEqual((view["status"], view["artifact"]), ("unknown_effect", None), view)

    def test_a_duplicated_or_lost_reply_and_a_repeated_step_send_once(self):
        for mode in ("duplicate_submit", "lose_submit"):
            with self.subTest(mode=mode):
                self.fixture()
                self.proposed()
                wire, grant = Wire(finishes="RUNNING"), self.grant()
                setattr(wire, mode, True)
                self.assertEqual(self.step(wire, grant)["job"], "running")
                self.assertEqual(self.step(wire, grant)["status"], "waiting")
                self.assert_waiting(self.graph())
                wire.jobs = dict.fromkeys(wire.jobs, "SUCCEEDED")
                self.assertEqual(self.step(wire, grant)["status"], "settled")
                calls = list(wire.calls)
                self.assertEqual(self.step(wire, grant)["status"], "settled")
                self.assertEqual(wire.calls, calls)
                self.assertEqual(self.graph()["status"], "review_required")
                self.assertEqual(len(wire.verbs("submit")), 1)

    def test_a_stop_after_the_last_answer_of_the_model_does_not_become_a_wait_for_the_broker(self):
        with Daemon(attempt(GOOD)) as daemon:
            raw = self.manifest(daemon.server.server_port)
            with Journal(self.state, RUN, create=True) as journal:
                Run(journal, self.admission, lambda: journal.get(PENDING) is not None).execute(raw)
                self.assertEqual(journal.inspect()["status"], "interrupted")
        wire = Wire()
        try:
            self.step(wire, self.grant())
        except Exception:  # however it says no, it may not send
            pass
        self.assert_nothing_sent(wire)
        self.assert_waiting(self.graph())  # the proposal is kept and a resume goes on with it

    def test_a_held_run_or_grant_state_is_busy_and_not_a_second_send(self):
        from agy_orchestrator.resurrectio.state import Backpressure, lock

        self.proposed()
        wire, grant = Wire(), self.grant()
        private_dir(self.furnace_state)
        for path in (self.state / RUN / "run.lock", self.furnace_state / "broker.lock"):
            with self.subTest(path=path.name), lock(path) as held, self.assertRaises(Backpressure):
                self.assertTrue(held)
                self.step(wire, grant)
        self.assert_nothing_sent(wire)

    def test_the_model_sees_no_grant_path_or_job_and_names_no_profile(self):
        wire, grant = Wire(), self.grant()
        self.proposed()
        self.step(wire, grant)
        seen = json.dumps(self.requests)
        for secret in (PRINCIPAL, "grant-one", str(self.furnace_state), str(self.root / "client"),
                       next(iter(wire.jobs)), "python-tests", "python-unittest", "toad-remote"):
            self.assertNotIn(secret, seen)
        self.assertEqual({tool["function"]["name"] for request in self.requests for tool in request["tools"]},
                         {"list_files", "read_file", "write_file"})
        for profile in ("shell", ["python-tests"], None):
            with self.subTest(profile=profile), self.assertRaisesRegex(Refused, "outside the catalogue"):
                Task.parse(self.manifest(11434, furnace=profile))

    def test_the_command_line_uses_the_os_account_and_the_pinned_client(self):
        self.proposed()
        path = self.root / "grant.json"
        account = broker.principal_name()

        def command(action, *run_id):
            out = StringIO()
            with redirect_stdout(out):
                code = cli.main(["--state-dir", str(self.state), "broker", action, "--grant", str(path), *run_id])
            return code, json.loads(out.getvalue())

        fields = {"schema": 1, "grant_id": "grant-cli", "principal": account, "campaign": "campaign",
                  "furnace_principal": PRINCIPAL, "client_checkout": str(self.root / "client"),
                  "state_dir": str(self.furnace_state), "repository": str(self.repo), "commit": self.commit,
                  "profile": "python-tests", "count": 1, "expires_at": int(time.time()) + 300}
        path.write_text(json.dumps(fields))
        path.chmod(0o644)
        self.assertEqual(command("step", RUN)[1]["error"], "the job grant must be private to the operator")
        path.chmod(0o600)
        # No reviewed checkout is at that path: the pinned client is what would be used, and it is absent.
        code, result = command("step", RUN)
        self.assertEqual((code, result["status"]), (1, "blocked"), result)
        self.assertEqual(command("cancel", RUN), (0, {"status": "settled", "job": "cancelled",
                                                      "reason": "cancelled_before_send"}))
        out = StringIO()
        with redirect_stdout(out):  # the run ID may also come before the grant
            cli.main(["--state-dir", str(self.state), "broker", "step", RUN, "--grant", str(path)])
        self.assertEqual(json.loads(out.getvalue())["job"], "cancelled")
        self.assertEqual(command("revoke"), (0, {"status": "revoked", "grant_id": "grant-cli"}))
        path.write_text(json.dumps({**fields, "principal": "somebody-else"}))
        self.assertEqual(command("step", RUN)[1]["error"], "wrong principal for this grant")


class PacketTests(Joined):
    def test_the_packet_task_runs_the_joined_path_at_the_commit_the_packet_names(self):
        manifest = prepare_joined(self.root / "packet", RUN, 11434)
        task = Task.parse(manifest.read_bytes())
        packet = Path(__file__).resolve().parents[1] / "docs/resurrectio/JOINED_RUN_PACKET.md"
        self.assertIn(task.commit, packet.read_text())
        self.assertIn(task.oracle.sha256, packet.read_text())
        self.assertEqual((task.graph[0].reads, task.graph[0].furnace), (frozenset({"main.py"}), "python-tests"))
        self.repo, self.commit = task.repository, task.commit
        baseline = (task.repository / "main.py").read_bytes()
        wire, grant = Wire(), self.grant(count=1)
        with Daemon([[write(NORMALIZE_SOLUTION.encode(), baseline)], None]) as daemon:
            data = json.loads(manifest.read_bytes())
            raw = json.dumps({**data, "port": daemon.server.server_port}).encode()
            with Journal(self.state, RUN, create=True) as journal:
                Run(journal, self.admission, lambda: False).execute(raw)
            self.assertEqual(self.step(wire, grant)["status"], "settled")
            self.assertEqual(self.graph()["status"], "review_required")


class Crash(BaseException):
    """The process dies here. Nothing in the runtime may catch it."""


class FakeSandbox:
    """The crash sweep is about durability; the kernel verifier has its own tests above."""

    def __init__(self, *_args, **_kwargs):
        pass

    def probe(self, **_kwargs):
        pass

    def environment_identity(self, *_args):
        return "e" * 64

    def verify(self, tree, oracle, deadline, cancel):
        return {"recipe": "fixture", "oracle_sha256": oracle.sha256, "cases": [],
                "green": (tree / "a.py").read_bytes() == GOOD}


class CrashTests(Joined):
    def setUp(self):
        pass  # one fresh fixture for each crash point

    def drive(self, crash_at):
        """Die after the Nth durable effect, then restart the graph and broker until nothing moves."""
        self.fixture()
        wire, grant = Wire(), self.grant(count=1)
        passed = []

        def after(label, function):
            def wrapped(*args, **kwargs):
                result = function(*args, **kwargs)
                passed.append(label(args) if callable(label) else label)
                if len(passed) == crash_at:
                    raise Crash(passed[-1])
                return result
            return wrapped

        wire.on["placed"] = after("server placed the job", lambda _args: None)
        wire.on["collected"] = after("receipt collected", lambda _args: None)
        view, job = None, None
        with Daemon(attempt(GOOD)) as daemon, \
                patch.object(runtime, "Sandbox", FakeSandbox), \
                patch.object(Journal, "record", after(lambda a: "journal " + a[1], Journal.record)), \
                patch.object(Journal, "promote", after("promotion", Journal.promote)), \
                patch.object(runtime, "atomic_write", after("run file", runtime.atomic_write)), \
                patch.object(furnace, "save_record", after("adapter record", furnace.save_record)), \
                patch.object(furnace_handoff, "save_record",
                             after("handoff record", furnace_handoff.save_record)):
            for _ in range(6):
                try:
                    view = self.graph(daemon)
                    if view["status"] != "waiting_for_broker":
                        break
                    job = self.step(wire, grant)
                except Crash:
                    continue
        return passed, view, job, len(wire.verbs("submit"))

    def test_a_crash_after_any_durable_step_never_sends_twice(self):
        total = self.drive(0)
        self.assertEqual((total[1]["status"], total[3]), ("review_required", 1))
        labels = total[0]
        # The sweep is only worth something if it passes every kind of durable step.
        for needed in ("journal furnace_proposal", "journal furnace_intent", "journal furnace_settled",
                       "journal graph_node", "journal verification", "handoff record", "adapter record",
                       "server placed the job", "receipt collected", "run file", "promotion"):
            self.assertIn(needed, labels)
        stopped = {}
        for point in range(1, len(labels) + 1):
            passed, view, job, sends = self.drive(point)
            crashed = passed[point - 1]
            with self.subTest(point=point, after=crashed):
                self.assertLessEqual(sends, 1)
                if view["status"] == "review_required":
                    self.assertEqual(sends, 1)
                    continue
                # Two honest stops, both with nothing sent: a model turn whose end is unknown, and a
                # send record that died before the send, which only an operator may reconcile.
                stopped[point] = (view["status"], crashed)
                self.assertEqual(sends, 0)
                if view["status"] == "waiting_for_broker":
                    self.assertEqual((job["job"], job["reason"]), ("unknown_effect", "NO_RECORD"))
                else:
                    self.assertEqual(view["status"], "unknown_effect")
                    self.assertLess(point, labels.index("journal furnace_proposal") + 1)
        unsent = [after for status, after in stopped.values() if status == "waiting_for_broker"]
        self.assertEqual(unsent, ["adapter record"])  # exactly the window between send intent and send


@unittest.skipUnless(os.getenv("AGY_TOADSTOOL_CUTOFF_FIXTURE"), "requires exact proposed cutoff fixture")
class CandidateWireTests(Joined):
    def test_joined_red_then_green_over_the_candidate_client_and_server(self):
        checkout = Path(os.environ["AGY_TOADSTOOL_CUTOFF_FIXTURE"]).resolve()
        self.assertEqual(furnace.git(checkout, "rev-parse", "HEAD").decode().strip(),
                         furnace.CANDIDATE_CLIENT_PIN.commit)
        self.assertEqual(furnace.git(checkout, "status", "--porcelain", "--untracked-files=all"), b"")
        with upstream_loopback(checkout) as upstream:
            self.drive(checkout, upstream)

    def drive(self, checkout, upstream):
        case = self

        class Over(upstream.OwnershipLoopbackTests):
            def test_wire(self):
                calls, lost = [], []

                def client(args):
                    lose = "submit" if args[0] == "submit" and not lost else "none"
                    lost.extend([1] if lose == "submit" else [])
                    code, stdout, stderr, sent = self.by(self.ALICE, *args, lose=lose)
                    calls.extend(sent)
                    return code, (stdout + stderr).encode()

                client.supports_admission_cutoff = True
                grant = case.grant(furnace_principal=self.ALICE, client_checkout=str(checkout))

                def settle_step():
                    result = case.step(client, grant)
                    if result["status"] != "settled":
                        self.settle(result["operation_id"], "SUCCEEDED")
                        result = case.step(client, grant)
                    case.assertEqual(result["job"], "collected_review_required", result)

                with Daemon(attempt(WRONG) + attempt(GOOD, WRONG)) as daemon:
                    case.assert_waiting(case.graph(daemon))
                    settle_step()
                    case.assert_waiting(case.graph(), 2)
                    settle_step()
                    view = case.graph()
                case.assertEqual(view["status"], "review_required", view)
                case.assertEqual((calls.count("submit"), len(self.launches())), (2, 2))

        result = Over("test_wire").run(unittest.TestResult())
        self.assertEqual(result.errors + result.failures + result.skipped, [])


if __name__ == "__main__":
    unittest.main()

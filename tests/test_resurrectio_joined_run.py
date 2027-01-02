"""The script of the one joined run: what it refuses, what it sends once and how it judges. Fixtures only."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from test_resurrectio_joined import IMAGE, Daemon, KilledClient, LostConnection, Wire
from test_resurrectio_runtime import write

from agy_orchestrator.execution import furnace
from agy_orchestrator.resurrectio import cli
from scripts import resurrectio_joined_run as script
from scripts.resurrectio_fixture import NORMALIZE_SOLUTION, git

ROOT = Path(__file__).resolve().parents[1]
GOOD = [[write(NORMALIZE_SOLUTION.encode())], None]
OVERFIT_BYTES = b'print("RESURRECTIO FLASH")\n'
OVERFIT = [[write(OVERFIT_BYTES)], None]
KEY = "fixture-not-a-key"


class JoinedRunTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.wire = Wire()
        for patcher in (patch.object(furnace, "ToadRemote", lambda _op: self.wire),
                        patch.object(cli, "admission_root", lambda: self.base / "admission"),
                        patch.object(script, "POLL_SECONDS", 0.01)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def execute(self, replies, *, start=True, image=IMAGE, base=None):
        base = base or self.base
        out = StringIO()
        with Daemon(replies) as model, redirect_stdout(out), redirect_stderr(StringIO()):
            place = script.Place(base, self.base / "client", image, model.server.server_port, real=False)
            code = script.execute(place, start=start)
        self.chats = len(model.requests)
        self.lines = [json.loads(line) for line in out.getvalue().splitlines()]
        return code, self.lines[-1]

    def assert_not_started(self):
        self.assertEqual((self.chats, self.wire.verbs("submit")), (0, []))
        for name in ("joined", "state", "grant.json", "furnace-state"):
            self.assertFalse((self.base / name).exists(), name)
        self.assertFalse(script.spent_mark().exists(), "a check that holds must not use up the one try")

    def test_the_rehearsal_goes_through_and_no_key_is_kept_or_printed(self):
        out = StringIO()
        with patch.dict(os.environ, {"OLLAMA_API_KEY": KEY}), redirect_stdout(out):
            code = script.main(["--rehearse"])
            self.assertNotIn("OLLAMA_API_KEY", os.environ)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual((code, lines[-1]["outcome"], lines[-1]["rehearsal"]), (0, "green_unread", True), lines)
        self.assertNotIn(KEY, out.getvalue())
        # The wait for a running job was rehearsed too, and what a rehearsal cannot ask is not called ok.
        self.assertEqual([line["status"] for line in lines if line.get("step") == "broker"], ["waiting", "settled"])
        self.assertEqual({line["check"] for line in lines if line.get("result") == "not_asked"},
                         {"confirmed", "on-main", "laptop"})

    def test_nothing_starts_without_an_explicit_flag(self):
        everything = ["--base", str(self.base), "--client-checkout", str(self.base / "client"), "--image", IMAGE]
        with patch.object(script, "execute", side_effect=AssertionError("started")), redirect_stderr(StringIO()):
            for argv in ([], everything, [*everything, "--li"], [*everything, "--live", "--check"], ["--live"]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit) as refused:
                    script.main(argv)
                self.assertEqual(refused.exception.code, 2)

    def test_any_check_that_holds_stops_it_before_the_model_the_grant_and_the_job(self):
        def broken(_place):
            raise KeyError("a check that breaks")

        for held in range(len(script.CHECKS)):
            checks = [(name, broken if at == held else check, real_only and at != held)
                      for at, (name, check, real_only) in enumerate(script.CHECKS)]
            with self.subTest(held=checks[held][0]), patch.object(script, "CHECKS", checks):
                code, last = self.execute(GOOD)
                self.assertEqual((code, last["outcome"], last["started"]), (1, "held", False), self.lines)
                self.assert_not_started()

    def test_what_the_checks_find_by_themselves(self):
        code, last = self.execute(GOOD, image="f" * 40)  # she runs another image
        self.assertEqual((code, last["outcome"]), (1, "held"))
        self.assert_not_started()
        self.wire.supports_admission_cutoff, self.wire.calls = False, []  # as the pin was until 2027-01-02
        code, last = self.execute(GOOD)
        self.assertEqual((code, last["outcome"], self.wire.calls), (1, "held", []))  # she is not even asked
        self.wire.supports_admission_cutoff = True
        with patch.dict(script.ASKED, {"calls": 17}):  # the code no longer does what the owner was asked
            self.assertEqual(self.execute(GOOD)[1]["outcome"], "held")
        (self.base / "admission").mkdir(mode=0o700, exist_ok=True)
        (self.base / "admission/inference.pending").write_text("")
        self.assertEqual(self.execute(GOOD)[1]["outcome"], "held")
        self.assert_not_started()

    def test_the_checks_alone_start_nothing(self):
        code, last = self.execute(GOOD, start=False)
        self.assertEqual((code, last["outcome"], last["question"]), (0, "checks_passed", script.QUESTION), self.lines)
        self.assert_not_started()

    def test_a_real_run_needs_every_confirmation_and_a_commit_on_main(self):
        place = script.Place(self.base, self.base / "client", IMAGE, confirmed=frozenset({"reviewed"}))
        with self.assertRaisesRegex(ValueError, "daemon-free .*signed-in"):
            script.confirmed(place)
        repo = self.base / "checkout"
        repo.mkdir()
        git(repo, "init", "--quiet", "--template=")
        (repo / "file").write_text("one\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "On main")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        with patch.object(script, "ROOT", repo):
            self.assertEqual(script.on_main(place), git(repo, "rev-parse", "HEAD"))
            (repo / "file").write_text("two\n")
            with self.assertRaisesRegex(ValueError, "uncommitted"):
                script.on_main(place)
            git(repo, "commit", "-qam", "Not on main")
            with self.assertRaisesRegex(ValueError, "not on origin/main"):
                script.on_main(place)

    def test_it_sends_one_job_under_a_private_grant_and_the_same_base_is_not_used_again(self):
        code, last = self.execute(GOOD)
        self.assertEqual((code, last["outcome"], last["job"]), (0, "green_unread", ["collected_review_required"]),
                         self.lines)
        grant = self.base / "grant.json"
        self.assertEqual((grant.stat().st_mode & 0o777, json.loads(grant.read_text())["count"]), (0o600, 1))
        self.assertEqual((last["chat_calls"], last["reported_tokens"]), (2, "unknown"))  # one reply named no count
        self.assertEqual(last["jobs_recorded"], list(self.wire.jobs))
        code, last = self.execute(GOOD)
        self.assertEqual((code, last["outcome"], self.chats, len(self.wire.verbs("submit"))), (1, "held", 0, 1))

    def test_a_second_base_is_not_a_second_try(self):
        self.wire.on["ready"] = lambda _args, asked=[]: (asked.append(1), len(asked) > 1 and self.fail_ssh())
        self.assertEqual(self.execute(GOOD)[1]["outcome"], "neither")  # she went after the checks: nothing was sent
        self.assertEqual(script.spent_mark().stat().st_mode & 0o777, 0o600)
        self.wire.on.clear()
        other = self.base / "another"
        other.mkdir(mode=0o700)
        code, last = self.execute(GOOD, base=other)
        self.assertEqual((code, last["outcome"], self.chats, self.wire.verbs("submit")), (1, "held", 0, []), self.lines)
        self.assertEqual([line["check"] for line in self.lines if line.get("result") == "HOLD"], ["unused"])
        self.assertFalse((other / "joined").exists())

    def test_two_starts_at_once_give_one_run(self):
        script.spend()
        with self.assertRaises(FileExistsError):
            script.spend()
        with patch.object(script, "unused", lambda _place: "looked before the other one started"), \
                patch.object(script, "CHECKS", tuple((name, (lambda _p: "0" * 16), False) for name in ("server",))):
            code, last = self.execute(GOOD)
        self.assertEqual((code, last["outcome"], last["started"], self.chats), (1, "held", False, 0), self.lines)
        self.assertFalse((self.base / "joined").exists())

    @staticmethod
    def fail_ssh():
        raise OSError("fixture")

    def test_a_lost_connection_while_reading_back_is_looked_at_again(self):
        self.wire.finishes = "RUNNING"

        def status(_args):
            looks = len(self.wire.verbs("status"))
            if looks == 2:
                raise LostConnection
            if looks > 2:
                self.wire.jobs = dict.fromkeys(self.wire.jobs, "SUCCEEDED")

        self.wire.on["status"] = status
        doctors = []

        def doctor(_args):  # the job key's own question fails once too, after the send
            if self.wire.verbs("submit"):
                doctors.append(1)
                if len(doctors) == 2:
                    raise LostConnection

        self.wire.on["doctor"] = doctor
        code, last = self.execute(GOOD)
        answers = [line["status"] for line in self.lines if line.get("step") == "broker"]
        self.assertIn("unavailable", answers)
        self.assertEqual((code, last["outcome"], answers[-1], len(self.wire.verbs("submit"))),
                         (0, "green_unread", "settled", 1), self.lines)

    def test_a_fault_of_this_machine_while_reading_back_is_not_looked_at_again(self):
        self.wire.finishes = "RUNNING"
        self.wire.on["status"] = lambda _args: len(self.wire.verbs("status")) == 2 and self.fail_ssh()
        code, last = self.execute(GOOD)
        answers = [line["status"] for line in self.lines if line.get("step") == "broker"]
        self.assertEqual((code, last["outcome"], answers[-1], len(self.wire.verbs("submit"))),
                         (1, "neither", "blocked", 1), self.lines)

    def test_a_stop_during_the_send_stays_a_stop(self):
        for blow in (KeyboardInterrupt, OSError):
            with self.subTest(blow=blow.__name__):
                def cut(_args, blow=blow):
                    raise blow("fixture")

                self.wire.on["placed"], self.wire.finishes = cut, "FAILED"  # a failure would start a second session
                code, last = self.execute([*OVERFIT, [write(NORMALIZE_SOLUTION.encode(), OVERFIT_BYTES)], None])
                self.assertEqual((code, last["outcome"], self.chats), (1, "neither", 2), self.lines)
                self.assertIn("cut off", last["stopped"])
                self.assertEqual(len(self.wire.verbs("submit")), 1)
            self.doCleanups()
            self.setUp()

    def test_a_client_that_ends_without_an_answer_to_the_send_is_a_cut_off_send(self):
        for ended in (KilledClient, LostConnection):  # the job is there and would succeed: still no green
            with self.subTest(ended=ended.__name__):
                def end(_args, ended=ended):
                    raise ended

                self.wire.on["placed"] = end
                code, last = self.execute(GOOD)
                self.assertEqual((code, last["outcome"], len(self.wire.verbs("submit"))), (1, "neither", 1), self.lines)
                self.assertIn("cut off", last["stopped"])
            self.doCleanups()
            self.setUp()

    def test_a_stop_during_the_look_after_a_refusal_is_kept(self):
        def stop(_args):
            raise KeyboardInterrupt

        found = furnace.after_refusal(stop, "a" * 32, "BUSY")
        self.assertEqual((found["status"], found.get("send_cut_off")), ("unknown_effect", True))
        found = furnace.after_refusal(lambda _args: (69, b""), "a" * 32, "BUSY")
        self.assertEqual((found["status"], found.get("send_cut_off")), ("unknown_effect", None))

    def test_a_stop_while_reading_back_stays_a_stop(self):
        self.wire.finishes = "RUNNING"

        def stop(_args):
            raise KeyboardInterrupt

        self.wire.on["status"] = stop
        code, last = self.execute(GOOD)
        self.assertEqual((code, last["outcome"], len(self.wire.verbs("submit"))), (1, "neither", 1), self.lines)
        self.assertEqual(len([line for line in self.lines if line.get("step") == "broker"]), 1)

    def test_she_is_not_asked_before_every_confirmation_is_given(self):
        out = StringIO()
        place = script.Place(self.base, self.base / "client", IMAGE)
        checks = (("confirmed", script.confirmed, True), ("server", script.server, False))
        with patch.object(script, "CHECKS", checks), redirect_stdout(out):
            self.assertIsNone(script.holds(place))
        self.assertEqual([json.loads(line)["result"] for line in out.getvalue().splitlines()], ["HOLD", "not_asked"])
        self.assertEqual(self.wire.calls, [])

    def test_a_rejected_candidate_is_red_and_its_repair_is_not_sent(self):
        for replies in ([*OVERFIT, None], [*OVERFIT, [write(NORMALIZE_SOLUTION.encode(), OVERFIT_BYTES)], None]):
            with self.subTest(replies=len(replies)):
                code, last = self.execute(replies)
                self.assertEqual((code, last["outcome"], last["rejected"]), (1, "red", ["oracle_rejected"]), self.lines)
                self.assertEqual(len(self.wire.verbs("submit")), 1)
            self.doCleanups()
            self.setUp()

    def test_only_a_job_whose_tests_failed_is_red(self):
        cases = [(reason, "neither", [], "infrastructure_failed", 2) for reason in ("GUARD", "OOM", "TIMEOUT")]
        cases.append(("EXIT", "red", ["furnace_job_failed"], "task_failed", 4))
        for reason, outcome, rejected, job, chats in cases:
            with self.subTest(reason=reason):
                self.wire.finishes, self.wire.fails = "FAILED", reason
                # The oracle would reject the first candidate, so judging a job that says nothing shows as red.
                code, last = self.execute([*OVERFIT, [write(NORMALIZE_SOLUTION.encode(), OVERFIT_BYTES)], None])
                self.assertEqual((code, last["outcome"], last["rejected"], last["job"], self.chats),
                                 (1, outcome, rejected, [job], chats), self.lines)
                self.assertIsNone(last["stopped"])
                self.assertEqual(len(self.wire.verbs("submit")), 1)
            self.doCleanups()
            self.setUp()

    def test_a_job_that_does_not_settle_in_time_is_neither_green_nor_red(self):
        self.wire.finishes = "RUNNING"
        with patch.object(script, "POLL_SECONDS", 10_000):  # longer than the run has left: no wait is begun
            code, last = self.execute(GOOD)
        self.assertEqual((code, last["outcome"], last["job"]), (1, "neither", []), self.lines)
        self.assertIn("time is over", last["stopped"])
        self.assertIn("may still be there", last["then"])
        self.assertEqual(len(self.wire.verbs("submit")), 1)

    def test_a_broker_that_refuses_ends_it(self):
        ready = []

        def lose_her(_args):
            ready.append(True)
            if len(ready) > 1:  # the check passed; then she went
                raise OSError("fixture")

        self.wire.on["ready"] = lose_her
        code, last = self.execute(GOOD)
        self.assertEqual((code, last["outcome"], self.wire.verbs("submit")), (1, "neither", []), self.lines)
        self.assertIn("neither waiting nor settled", last["stopped"])

    def test_the_packet_asks_the_same_question_and_names_the_same_inputs(self):
        packet = " ".join((ROOT / "docs/resurrectio/JOINED_RUN_PACKET.md").read_text().split())
        self.assertEqual(packet.count(script.QUESTION), 1)
        self.assertEqual(packet.count("run once?"), 1)  # no second wording of it
        for name in ("commit", "oracle", "model"):
            self.assertIn(script.ASKED[name], packet)
        for words in ("16 calls", "196,608 tokens", "60 s job"):
            self.assertIn(words, script.QUESTION)
        self.assertEqual([script.ASKED[name] for name in ("calls", "tokens", "job_seconds")], [16, 196608, 60])
        for name in script.CONFIRMATIONS:
            self.assertIn(f"--confirm {name}", packet)


if __name__ == "__main__":
    unittest.main()

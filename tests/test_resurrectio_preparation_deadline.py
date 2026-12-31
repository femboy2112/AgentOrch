"""Short offline checks for the absolute RESURRECTIO preparation deadline."""
from __future__ import annotations

import io
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agy_orchestrator.resurrectio import runtime, sandbox, spec
from agy_orchestrator.resurrectio.state import Cancelled


OID = "a" * 40
SOURCE = b"print('fixture')\n"
TREE = f"100644 blob {OID}\tmain.py\0".encode()
TASK = SimpleNamespace(repository=Path("/fixture"), commit="b" * 40, paths={"main.py"},
                       reads={"main.py"}, oracle=SimpleNamespace(entrypoint="main.py"), graph=())


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Child:
    def __init__(self, clock, seconds, result):
        self.clock = clock
        self.ends = clock() + seconds
        self.result = result
        self.returncode = None
        self.pid = 124
        self.stdout = io.BytesIO()
        self.waited = False

    def communicate(self, timeout):
        left = max(0, self.ends - self.clock())
        if left > timeout:
            self.clock.advance(timeout)
            raise subprocess.TimeoutExpired("fixture", timeout)
        self.clock.advance(left)
        self.returncode = 0
        return self.result, None

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        self.waited = True
        self.returncode = -signal.SIGKILL


class SourceDeadline(unittest.TestCase):
    def children(self, clock, answers):
        iterator, started = iter(answers), []

        def start(*args, **kwargs):
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(kwargs["env"]["GIT_NO_LAZY_FETCH"], "1")
            self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
            child = Child(clock, *next(iterator))
            started.append(child)
            return child

        return started, start

    def test_git_commands_share_one_deadline_and_kill_the_pending_child(self):
        clock = Clock()
        children, start = self.children(clock, [(0.030, b"commit\n"), (0.030, TREE), (0.025, b"10")])
        with (patch.object(spec.time, "monotonic", clock), patch.object(spec.subprocess, "Popen", side_effect=start),
              patch.object(spec.os, "killpg") as kill):
            with self.assertRaisesRegex(spec.Refused, "source preparation deadline"):
                spec.source_files(TASK, deadline=0.067, cancel=lambda: False)
        self.assertAlmostEqual(clock(), 0.067)
        self.assertEqual(len(children), 3)
        self.assertTrue(children[-1].waited)
        self.assertTrue(all(child.stdout.closed for child in children))
        kill.assert_called_once_with(children[-1].pid, signal.SIGKILL)

    def test_cancel_before_or_during_git_does_not_reach_another_command(self):
        clock = Clock()
        children, start = self.children(clock, [(1.0, b"commit\n")])
        with (patch.object(spec.time, "monotonic", clock), patch.object(spec.subprocess, "Popen", side_effect=start),
              patch.object(spec.os, "killpg") as kill):
            with self.assertRaises(Cancelled):
                spec.source_files(TASK, deadline=5, cancel=lambda: True)
            with self.assertRaisesRegex(spec.Refused, "source preparation deadline"):
                spec.source_files(TASK, deadline=0.0, cancel=lambda: False)
            self.assertEqual(children, [])
            with self.assertRaises(Cancelled):
                spec.source_files(TASK, deadline=5, cancel=lambda: clock() >= spec.PREPARATION_POLL_SECONDS)
        self.assertEqual(len(children), 1)
        self.assertTrue(children[0].waited)
        kill.assert_called_once_with(children[0].pid, signal.SIGKILL)

    def test_standalone_keeps_the_git_cap_and_returns_pinned_bytes(self):
        clock = Clock()
        children, start = self.children(clock, [(0.125, value) for value in
                                                (b"commit\n", TREE, str(len(SOURCE)).encode(), SOURCE)])
        with patch.object(spec.time, "monotonic", clock), patch.object(spec.subprocess, "Popen", side_effect=start):
            self.assertEqual(spec.source_files(TASK), {"main.py": SOURCE})
        self.assertEqual(len(children), 4)
        clock = Clock()
        children, start = self.children(clock, [(6, b"commit\n")])
        with (patch.object(spec.time, "monotonic", clock), patch.object(spec.subprocess, "Popen", side_effect=start),
              patch.object(spec.os, "killpg")):
            with self.assertRaisesRegex(spec.Refused, "unable to read pinned Git objects"):
                spec.source_files(TASK)
        self.assertAlmostEqual(clock(), spec.GIT_SECONDS)
        self.assertTrue(children[0].waited)


class SandboxDeadline(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="resurrectio-deadline-")
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.verifier = object.__new__(sandbox.Sandbox)
        self.verifier.scratch = self.scratch
        self.verifier.stdlib = "/usr/lib/python3.12"
        self.clock = Clock()
        timing = patch.object(sandbox.time, "monotonic", self.clock)
        timing.start()
        self.addCleanup(timing.stop)

    def test_version_check_receives_preparation_budget_and_cancel(self):
        cancel = lambda: False
        with (patch.object(sandbox.platform, "system", return_value="Linux"),
              patch.object(sandbox.platform, "machine", return_value="x86_64"),
              patch.object(sandbox.os, "getuid", return_value=1000),
              patch.object(sandbox.os, "access", return_value=True),
              patch.object(sandbox.Path, "is_dir", return_value=True),
              patch.object(sandbox, "preparation_output", return_value=b"3.12\n") as inspect):
            sandbox.Sandbox(self.scratch, deadline=0.2, cancel=cancel)
            self.assertEqual(inspect.call_args.kwargs["deadline"], 0.2)
            self.assertIs(inspect.call_args.kwargs["cancel"], cancel)
            inspect.reset_mock()
            with self.assertRaisesRegex(sandbox.VerifierUnavailable, "preparation deadline"):
                sandbox.Sandbox(self.scratch, deadline=0.0, cancel=cancel)
            inspect.assert_not_called()

    def test_probe_uses_existing_budget_and_standalone_default(self):
        cancel = lambda: False
        with patch.object(self.verifier, "_run", return_value=(0, b"sandbox-ready\n")) as launch:
            self.verifier.probe(deadline=0.1, cancel=cancel)
            self.assertEqual(launch.call_args.args[-2:], (0.1, cancel))
            self.verifier.probe()
            self.assertEqual(launch.call_args.args[-2], sandbox.CASE_SECONDS)
            launch.reset_mock()
            with self.assertRaises(Cancelled):
                self.verifier.probe(deadline=0.1, cancel=lambda: True)
            with self.assertRaisesRegex(sandbox.VerifierUnavailable, "before probe"):
                self.verifier.probe(deadline=0.0, cancel=cancel)
            launch.assert_not_called()

    def test_probe_spends_only_remaining_time_and_kills_its_process_group(self):
        child = Child(self.clock, 100, b"")
        with (patch.object(sandbox.subprocess, "Popen", return_value=child) as launch,
              patch.object(sandbox.time, "sleep", side_effect=self.clock.advance),
              patch.object(sandbox.os, "killpg") as kill):
            with self.assertRaisesRegex(sandbox.VerifierUnavailable, "wall time exceeded"):
                self.verifier.probe(deadline=0.017, cancel=lambda: False)
        self.assertAlmostEqual(self.clock(), 0.017)
        self.assertTrue(launch.call_args.kwargs["start_new_session"])
        self.assertTrue(child.waited)
        kill.assert_called_once_with(child.pid, signal.SIGKILL)

    def test_probe_cancels_during_execution_without_waiting_for_the_run_deadline(self):
        child = Child(self.clock, 100, b"")
        with (patch.object(sandbox.subprocess, "Popen", return_value=child),
              patch.object(sandbox.time, "sleep", side_effect=self.clock.advance),
              patch.object(sandbox.os, "killpg") as kill):
            with self.assertRaises(Cancelled):
                self.verifier.probe(deadline=0.5, cancel=lambda: self.clock() > 0)
        self.assertLess(self.clock(), 0.5)
        self.assertTrue(child.waited)
        kill.assert_called_once_with(child.pid, signal.SIGKILL)

    def test_probe_does_not_accept_a_success_returned_after_deadline(self):
        def complete(*_):
            self.clock.advance(1)
            return 0, b"sandbox-ready\n"

        with patch.object(self.verifier, "_run", side_effect=complete):
            with self.assertRaisesRegex(sandbox.VerifierUnavailable, "during probe"):
                self.verifier.probe(deadline=0.1, cancel=lambda: False)


class WorkWiring(unittest.TestCase):
    def test_work_forwards_the_same_deadline_and_cancel_to_each_preparation_step(self):
        base = {"main.py": SOURCE}
        journal = Mock(directory=Path("/state"))
        baseline = {"tree_sha256": spec.tree_digest(base), "green": True}
        checkpoints = {"baseline": baseline, "verifier_mount_sha256": "a" * 64}
        journal.get.side_effect = checkpoints.get
        runner = runtime.Run(journal, None, lambda: False)
        with (patch.object(runtime, "source_files", return_value=base) as source,
              patch.object(runtime, "inspect_tree", return_value=base),
              patch.object(runner, "_verify", return_value=baseline),
              patch.object(runtime, "Sandbox") as verifier):
            verifier.return_value.environment_identity.return_value = checkpoints["verifier_mount_sha256"]
            runner._work(TASK, 17.0)
        verifier.return_value.environment_identity.assert_called_once_with(17.0, runner.stop)
        source.assert_called_once_with(TASK, deadline=17.0, cancel=runner.stop)
        verifier.assert_called_once_with(journal.directory, deadline=17.0, cancel=runner.stop)
        verifier.return_value.probe.assert_called_once_with(deadline=17.0, cancel=runner.stop)


if __name__ == "__main__":
    unittest.main()

"""Offline deployment checks cover fail-closed paths and reproducible source pins."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from agy_orchestrator.resurrectio.spec import Task
from scripts import resurrectio_fixture, resurrectio_preflight


class PreflightTests(unittest.TestCase):
    def test_mount_selection_is_component_aware_and_decodes_spaces(self):
        mountinfo = ("1 0 0:1 / / rw - overlay overlay rw\n"
                     "2 1 8:1 / /storage rw - ext4 /dev/test rw\n"
                     r"3 2 0:2 / /storage/work\040ram ro - tmpfs tmpfs ro" "\n")
        self.assertEqual(resurrectio_preflight.linux_mount(Path("/storage/work ram/private"), mountinfo),
                         ("/storage/work ram", "tmpfs", False))
        self.assertEqual(resurrectio_preflight.linux_mount(Path("/storage-extra"), mountinfo),
                         ("/", "overlay", True))

    def test_state_requires_operator_attestation_and_volume_backing(self):
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            with self.assertRaisesRegex(ValueError, "operator confirmation"):
                resurrectio_preflight.check_state(directory, False)
            with patch.object(resurrectio_preflight, "linux_mount", return_value=("/", "tmpfs", True)):
                with self.assertRaisesRegex(ValueError, "unsupported filesystem"):
                    resurrectio_preflight.check_state(directory, True)
            with patch.object(resurrectio_preflight, "linux_mount", return_value=("/", "ext4", True)):
                self.assertEqual(resurrectio_preflight.check_state(directory, True)["filesystem"], "ext4")
            self.assertEqual(list(directory.iterdir()), [])

    def test_state_rejects_shared_directory_and_symlink(self):
        with tempfile.TemporaryDirectory() as path:
            base = Path(path)
            private = base / "state"
            private.mkdir()
            private.chmod(0o755)
            public_alias = base / "alias"
            public_alias.symlink_to(private)
            with self.assertRaisesRegex(ValueError, "must be private"):
                resurrectio_preflight.check_state(private, True)
            with self.assertRaisesRegex(ValueError, "canonical paths"):
                resurrectio_preflight.check_state(public_alias, True)

    def test_report_distinguishes_failure_from_unrun_live_checks(self):
        output = StringIO()
        with (patch.object(resurrectio_preflight, "check_platform", return_value={}),
              patch.object(resurrectio_preflight, "check_state", return_value={}),
              patch.object(resurrectio_preflight, "check_cgroup", return_value={}),
              patch.object(resurrectio_preflight, "check_sandbox", side_effect=ValueError("disabled")),
              redirect_stdout(output)):
            self.assertEqual(resurrectio_preflight.main(["--state-dir", "/none"]), 1)
        report = json.loads(output.getvalue())
        self.assertFalse(report["ready"])
        self.assertEqual(report["live"], {"ollama_flash": "NOT_RUN", "furnace_r420": "NOT_RUN"})


class FixtureTests(unittest.TestCase):
    def test_fixture_uses_reproducible_source_and_separate_oracle(self):
        with tempfile.TemporaryDirectory() as path:
            base = Path(path)
            first = resurrectio_fixture.prepare(base / "a", "first", 11434)
            second = resurrectio_fixture.prepare(base / "b", "second", 11435)
            self.assertEqual(Task.parse(first.read_bytes()).oracle.entrypoint, "main.py")
            tasks = [json.loads(path.read_text()) for path in (first, second)]
            self.assertEqual(tasks[0]["commit"], tasks[1]["commit"])
            self.assertEqual(tasks[0]["oracle"]["sha256"], tasks[1]["oracle"]["sha256"])
            for task in tasks:
                oracle = Path(task["oracle"]["path"])
                source = Path(task["repository"])
                self.assertNotIn(source, oracle.parents)
                self.assertEqual(hashlib.sha256(oracle.read_bytes()).hexdigest(), task["oracle"]["sha256"])
                self.assertEqual(resurrectio_fixture.git(source, "status", "--porcelain"), "")
                self.assertEqual((source / "main.py").read_text(), resurrectio_fixture.NORMALIZE.files["main.py"])
            with self.assertRaises(FileExistsError):
                resurrectio_fixture.prepare(base / "a", "first", 11434)


if __name__ == "__main__":
    unittest.main()

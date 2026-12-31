"""Local review artifact and status integrity checks."""
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from agy_orchestrator.resurrectio import cli
from agy_orchestrator.resurrectio.runtime import _patch, inspect_tree, snapshot
from agy_orchestrator.resurrectio.spec import digest, tree_digest
from agy_orchestrator.resurrectio.state import Journal, atomic_write, lock


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.state = Path(scratch.name)

    def test_git_patch_recreates_scoped_tree_including_empty_addition(self):
        base = {"main.py": b"print('old')\n", "notes.txt": b"clear this\n"}
        expected = {"main.py": b"print('new')", "notes.txt": b"",
                    "pkg/__init__.py": b"", "pkg/value.py": b"count = 1\n"}
        delivery = snapshot(self.state, "delivery", base, base)
        subprocess.run(
            ["/usr/bin/git", "apply"], cwd=delivery, input=_patch(base, expected),
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": "/dev/null"}, check=True, capture_output=True,
        )
        self.assertEqual(inspect_tree(delivery, expected), expected)

    def test_status_validates_the_same_snapshot_it_prints(self):
        with Journal(self.state, "task", create=True) as producer:
            producer.status("verifying")
            files = {"marker.txt": b""}
            snapshot(producer.directory, "artifact", files, files)
            raw = b'{"schema":1,"status":"review_required","scope":["marker.txt"]}\n'
            diff = _patch({}, files)
            atomic_write(producer.directory / "receipt.json", raw)
            atomic_write(producer.directory / "artifact.diff", diff)
            artifact = {"tree_sha256": tree_digest(files), "receipt_sha256": digest(raw),
                        "diff_sha256": digest(diff)}
            original = Journal.inspect

            def observe_then_promote(journal, **kwargs):
                observed = original(journal, **kwargs)
                producer.promote(artifact)
                return observed

            output = StringIO()
            args = ["--state-dir", str(self.state), "status", "task", "--events"]
            with lock(producer.directory / "run.lock") as held:
                self.assertTrue(held)
                with patch.object(Journal, "inspect", observe_then_promote), redirect_stdout(output):
                    self.assertEqual(cli.main(args), 0)
            earlier = json.loads(output.getvalue())
            self.assertEqual(earlier["status"], "verifying")
            self.assertIsNone(earlier["artifact"])
            self.assertNotIn("promotion", [event["kind"] for event in earlier["events"]])

            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(args), 0)
            latest = json.loads(output.getvalue())
            self.assertEqual(latest["status"], "review_required")
            self.assertEqual(latest["artifact"], artifact)
            self.assertEqual(latest["events"][-1]["kind"], "promotion")

    def test_checkpoint_and_event_reads_share_one_sqlite_view(self):
        with Journal(self.state, "task", create=True) as reader:
            reader.status("verifying")
            # WAL allows an independent writer to commit during the read.
            reader.db.execute("PRAGMA journal_mode=WAL").fetchone()
            with Journal(self.state, "task") as producer:
                get = reader.get

                def promote_after_status(key, default=None):
                    value = get(key, default)
                    if key == "status":
                        producer.promote({"fixture": True})
                    return value

                with patch.object(reader, "get", promote_after_status):
                    earlier = reader.inspect(events=True)
                self.assertEqual(earlier["status"], "verifying")
                self.assertIsNone(earlier["artifact"])
                self.assertNotIn("promotion", [event["kind"] for event in earlier["events"]])
                latest = reader.inspect(events=True)
                self.assertEqual(latest["status"], "review_required")
                self.assertEqual(latest["artifact"], {"fixture": True})
                self.assertEqual(latest["events"][-1]["kind"], "promotion")

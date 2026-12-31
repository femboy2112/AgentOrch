"""End-to-end boundary, oracle, durability and global admission controls."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agy_orchestrator.core.agents.ollama_worker import DEFAULT_MODEL, ToolCall
from agy_orchestrator.resurrectio import cli
from agy_orchestrator.resurrectio.runtime import Router, Run, _patch, snapshot
from agy_orchestrator.resurrectio.sandbox import Sandbox, VerifierUnavailable, mount_identity
from agy_orchestrator.resurrectio.spec import Refused, Task, digest, source_files
from agy_orchestrator.resurrectio.state import Admission, Cancelled, Journal, Uncertain, private_dir
from scripts.resurrectio_fixture import NORMALIZE, NORMALIZE_SOLUTION, git, prepare

BASELINE = NORMALIZE.files["main.py"].encode()
SOLUTION = NORMALIZE_SOLUTION.encode()


def write(content, previous=BASELINE, path="main.py"):
    return {"function": {"name": "write_file", "arguments": {
        "path": path, "content": content.decode(), "expected_sha256": digest(previous),
    }}}


class Daemon:
    def __init__(self, replies):
        self.requests = []
        self.routes = []
        self.replies = replies
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                return

            def respond(self, raw, content_type="application/json"):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                parent.routes.append(self.path)
                data = {"/api/version": {"version": "0.23.0"}, "/api/tags": {
                    "models": [{"name": DEFAULT_MODEL, "digest": "a" * 64}],
                }}
                self.respond(json.dumps(data[self.path]).encode())

            def do_POST(self):
                parent.routes.append(self.path)
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if request["model"] != DEFAULT_MODEL:
                    self.send_error(400)
                    return
                if self.path == "/api/show":
                    self.respond(b'{"capabilities":["completion","tools"],"serving_context_length":65536}')
                    return
                index = len(parent.requests)
                parent.requests.append(request)
                if index >= len(parent.replies):
                    self.send_error(400)
                    return
                answer = parent.replies[index]
                message = {"role": "assistant", "content": "Done" if answer is None else ""}
                if answer:
                    message["tool_calls"] = answer
                frames = [{"done": answer is None, "message": message}]
                if answer is None:
                    frames[0].update(done_reason="stop", prompt_eval_count=20, eval_count=4)
                elif answer != []:
                    frames.append({"done": True, "done_reason": "stop"})
                self.respond(b"".join(json.dumps(frame).encode() + b"\n" for frame in frames),
                             "application/x-ndjson")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = private_dir(self.root / "state")
        self.admission = Admission(self.root / "admission")

    def _task(self, daemon, mode="direct"):
        path = prepare(self.root / "fixture", "task", daemon.server.server_port, mode)
        return path, Task.parse(path.read_bytes())

    def _execute(self, manifest):
        with Journal(self.state, "task", create=True) as journal:
            outcome = Run(journal, self.admission, lambda: False).execute(manifest.read_bytes())
            return outcome, journal.inspect(events=True)

    def _command(self, *argv):
        output = StringIO()
        with patch.object(cli.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.root))):
            with redirect_stdout(output):
                status = cli.main(["--state-dir", str(self.state), *argv])
        return status, json.loads(output.getvalue())

    def test_feedback_requires_independent_red_to_green_and_final_recheck(self):
        overfit = b'print("RESURRECTIO FLASH")\n'
        denied = write(b'print("bad")\n', path="operator.py")
        with Daemon([[denied, write(overfit)], None, [write(SOLUTION, overfit)], None]) as daemon:
            manifest, task = self._task(daemon, "feedback")
            status, history = self._execute(manifest)
        self.assertEqual(status["status"], "review_required", status)
        self.assertEqual((self.state / "task/artifact/main.py").read_bytes(), SOLUTION)
        self.assertEqual((task.repository / "main.py").read_bytes(), BASELINE)
        result_messages = [msg for msg in daemon.requests[1]["messages"] if msg["role"] == "tool"]
        self.assertEqual([json.loads(msg["content"])["ok"] for msg in result_messages], [False, True])
        self.assertNotIn("operator.py", (self.state / "task/artifact.diff").read_text())
        evidence = [e["detail"] for e in history["events"] if e["kind"] == "verification"]
        self.assertEqual([(x["phase"], x["green"]) for x in evidence], [
            ("baseline", False), ("candidate-0", False), ("candidate-0", True), ("artifact", True),
        ])
        self.assertEqual(evidence[-1]["tree_sha256"], status["artifact"]["tree_sha256"])
        git(task.repository, "apply", "--check", str(self.state / "task/artifact.diff"))

    def test_vote_rejects_mutation_even_when_both_sessions_say_done(self):
        mutation = b'import os; os._exit(0)\n'
        with Daemon([[write(mutation)], None, [write(SOLUTION)], None]) as daemon:
            manifest, _ = self._task(daemon, "vote")
            status, history = self._execute(manifest)
        self.assertEqual(status["status"], "review_required", status)
        candidates = [event["detail"] for event in history["events"] if event["kind"] == "candidate"]
        self.assertEqual([item["green"] for item in candidates], [False, True])
        self.assertEqual((self.state / "task/artifact/main.py").read_bytes(), SOLUTION)
        with Journal(self.state, "task") as journal:
            repeated = Run(journal, self.admission, lambda: False).execute()
            self.assertEqual(repeated, status)
            (journal.directory / "artifact/main.py").write_bytes(mutation)
            with self.assertRaises(Uncertain):
                Run(journal, self.admission, lambda: False).execute()
        code, status = self._command("status", "task")
        self.assertEqual((code, status["status"]), (1, "unknown_effect"))

    def test_optional_critique_is_read_only_and_has_separate_receipt(self):
        with Daemon([[write(SOLUTION)], None, [write(BASELINE, SOLUTION)], None]) as daemon:
            manifest, _ = self._task(daemon)
            data = json.loads(manifest.read_bytes())
            data["critique"] = True
            manifest.chmod(0o600)
            manifest.write_text(json.dumps(data))
            outcome, _ = self._execute(manifest)
        self.assertEqual(outcome["status"], "review_required", outcome)
        names = [item["function"]["name"] for item in daemon.requests[2]["tools"]]
        self.assertNotIn("write_file", names)
        self.assertEqual((self.state / "task/artifact/main.py").read_bytes(), SOLUTION)
        receipt = json.loads((self.state / "task/receipt.json").read_bytes())
        self.assertEqual(receipt["critique_sha256"], digest(b"Done"))
        self.assertTrue(receipt["final"]["green"])

    def test_queue_persists_across_cli_calls_and_cancels_without_inference(self):
        with Daemon([[write(SOLUTION)], None]) as daemon:
            manifest, _ = self._task(daemon)
            self.assertEqual(self._command("queue", str(manifest))[1]["status"], "queued")
            self.assertEqual(self._command("queue", str(manifest))[1]["status"], "queued")
            self.assertEqual(daemon.routes, [])
            self.assertEqual(self._command("work")[1]["status"], "review_required")
            self.assertEqual(self._command("work")[1]["status"], "idle")
            request_count = len(daemon.requests)
            data = json.loads(manifest.read_bytes())
            data["id"] = "cancelled"
            manifest.chmod(0o600)
            manifest.write_text(json.dumps(data))
            self._command("queue", str(manifest))
            self.assertEqual(self._command("cancel", "cancelled")[1]["status"], "cancelled")
            self.assertEqual(self._command("work")[1]["status"], "idle")
            self.assertEqual(len(daemon.requests), request_count)

    def test_cancellation_and_promotion_have_one_terminal_cutover(self):
        with Journal(self.state, "cancel-first", create=True) as journal:
            journal.cancel()
            with self.assertRaises(Cancelled):
                journal.promote({"fixture": True})
            self.assertEqual(journal.get("status"), "cancelled")
        with Journal(self.state, "promote-first", create=True) as journal:
            journal.promote({"fixture": True})
            journal.cancel()
            self.assertEqual(journal.get("status"), "review_required")
            self.assertFalse(journal.cancelled())

    def test_gated_reads_and_patch_round_trip_unicode_and_crlf(self):
        with Daemon([]) as daemon:
            _, task = self._task(daemon)
        from dataclasses import replace

        with Journal(self.state, task.id, create=True) as journal:
            snapshot(journal.directory, "candidate-0", source_files(task), task.paths)
            router = Router(journal, replace(task, reads=frozenset()), "candidate-0", 1)
            self.assertFalse(router(ToolCall("read", "read_file", {"path": "main.py"}, None))["ok"])
        old = "A\u2028B\r\nsecond".encode()
        new = "A\u2028C\r\nsecond\n".encode()
        leaf = task.repository / "notes.txt"
        leaf.write_bytes(old)
        patch_file = self.root / "unicode.diff"
        patch_file.write_bytes(_patch({"notes.txt": old}, {"notes.txt": new}))
        git(task.repository, "apply", str(patch_file))
        self.assertEqual(leaf.read_bytes(), new)

    def test_no_op_has_no_review_artifact_and_oracle_pin_blocks_resume(self):
        with Daemon([None]) as daemon:
            manifest, task = self._task(daemon)
            status, _ = self._execute(manifest)
        self.assertEqual(status["status"], "failed")
        self.assertIsNone(status["artifact"])
        task.oracle.path.chmod(0o600)
        task.oracle.path.write_bytes(b"{}")
        with Journal(self.state, "task") as journal, self.assertRaises(Refused):
            Run(journal, self.admission, lambda: False).execute()

    def test_green_baseline_never_contacts_ollama(self):
        with Daemon([]) as daemon:
            manifest, task = self._task(daemon)
            (task.repository / "main.py").write_bytes(SOLUTION)
            git(task.repository, "commit", "-qam", "Green baseline control")
            data = json.loads(manifest.read_bytes())
            data["commit"] = git(task.repository, "rev-parse", "HEAD")
            manifest.chmod(0o600)
            manifest.write_text(json.dumps(data))
            result, _ = self._execute(manifest)
        self.assertEqual(result["detail"]["error"], "oracle_green_on_baseline")
        self.assertEqual(daemon.routes, [])

    def test_truncated_turn_quarantines_inference_without_local_effect(self):
        with Daemon([[]]) as daemon:
            manifest, _ = self._task(daemon)
            result, _ = self._execute(manifest)
        self.assertEqual(result["status"], "unknown_effect", result)
        self.assertEqual((self.state / "task/candidate-0/main.py").read_bytes(), BASELINE)
        self.assertTrue((self.admission.root / "inference.pending").is_file())
        with self.assertRaises(Uncertain), self.admission.request(time.monotonic() + 1, lambda: False):
            self.fail("inference must be quarantined")
        self.admission.clear()
        with self.admission.request(time.monotonic() + 1, lambda: False):
            pass

    def test_failed_sandbox_attestation_prevents_inference(self):
        with Daemon([]) as daemon:
            manifest, _ = self._task(daemon)
            with patch.object(Sandbox, "probe", side_effect=VerifierUnavailable("controlled refusal")):
                result, _ = self._execute(manifest)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(daemon.routes, [])

    def test_runtime_change_refuses_resume_but_preserves_saved_record(self):
        with Daemon([]) as daemon:
            manifest, task = self._task(daemon)
            with patch("agy_orchestrator.resurrectio.runtime.runtime_identity", return_value="a" * 64):
                self.assertEqual(self._command("queue", str(manifest))[0], 0)
            with patch("agy_orchestrator.resurrectio.runtime.runtime_identity", return_value="b" * 64):
                rc, result = self._command("resume", task.id)
            self.assertEqual(rc, 1)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("runtime changed", result["error"])
            with Journal(self.state, task.id) as journal:
                self.assertEqual(journal.get("pins")["runtime_sha256"], "a" * 64)
            self.assertEqual(daemon.routes, [])

    def test_resume_detects_mounted_dependency_changed_at_same_size_and_mtime(self):
        libraries = self.root / "libraries"
        libraries.mkdir()
        dependency = libraries / "dependency.py"
        dependency.write_bytes(b"old\n")
        stamp = dependency.stat()
        before = mount_identity([libraries], time.monotonic() + 2, lambda: False)
        with Daemon([]) as daemon:
            manifest, task = self._task(daemon)
            self.assertEqual(self._command("queue", str(manifest))[0], 0)
            with Journal(self.state, task.id) as journal:
                journal.record("verifier_environment", verifier_mount_sha256=before)
            dependency.write_bytes(b"new\n")
            os.utime(dependency, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(dependency.stat().st_mtime_ns, stamp.st_mtime_ns)
            self.assertNotEqual(mount_identity([libraries], time.monotonic() + 2, lambda: False), before)
            with patch.object(Sandbox, "environment_identity", side_effect=lambda deadline, cancel:
                              mount_identity([libraries], deadline, cancel)):
                rc, result = self._command("resume", task.id)
            self.assertEqual(rc, 1)
            self.assertEqual(result["status"], "blocked")
            self.assertIn("system mounts changed", result["detail"]["error"])
            self.assertEqual(daemon.routes, [])

    def _resume_interrupted_effect(self, contents, expected):
        class Interrupted(BaseException):
            pass

        record = Journal.record

        def interrupt_after_effect(journal, kind, event_detail=None, **updates):
            record(journal, kind, event_detail, **updates)
            if kind == "tool" and event_detail["ok"]:
                raise Interrupted

        with Daemon([[write(contents)]]) as daemon:
            manifest, task = self._task(daemon)
            with patch.object(Journal, "record", interrupt_after_effect), self.assertRaises(Interrupted):
                self._command("run", str(manifest))
            with Journal(self.state, task.id) as journal:
                self.assertEqual(journal.get("pending_session")["turn"], 1)
                self.assertEqual([e["state"] for e in journal.get("effects").values()], ["committed"])
            routes = list(daemon.routes)
            rc, result = self._command("resume", task.id)
            self.assertEqual(daemon.routes, routes)
            self.assertEqual(len(daemon.requests), 1)
            self.assertEqual(result["status"], expected)
            self.assertEqual(rc, int(expected != "review_required"))
            with Journal(self.state, task.id) as journal:
                self.assertEqual(journal.get("sessions"), 1)
                if expected == "review_required":
                    self.assertIsNone(journal.get("pending_session"))
                    verified = journal.get("verified-artifact")
                    self.assertEqual(verified["runtime_sha256"], journal.get("pins")["runtime_sha256"])
                else:
                    self.assertIsNotNone(journal.get("pending_session"))
                    self.assertIsNone(result["artifact"])

    def test_resume_verifies_committed_effect_without_repeating_a_request(self):
        self._resume_interrupted_effect(SOLUTION, "review_required")

    def test_resume_holds_unverified_effect_without_repeating_a_request(self):
        self._resume_interrupted_effect(b'print("wrong")\n', "unknown_effect")

    def test_real_sandbox_denies_host_env_files_network_and_processes(self):
        sandbox = Sandbox(self.state)
        sandbox.probe()
        tree = private_dir(self.state / "probe")
        canary = self.state / "credential-canary"
        canary.write_bytes(b"never-mount-this")
        code = f"""import glob, os, socket
from pathlib import Path
assert not Path({str(canary)!r}).exists()
assert os.getenv('RESURRECTIO_CANARY') is None
assert not glob.glob('/proc/*')
for fd in range(3, 64):
    try:
        os.fstat(fd)
    except OSError:
        continue
    raise AssertionError(fd)
for call in (socket.socket, socket.socketpair, os.fork):
    try:
        call()
    except PermissionError:
        continue
    raise AssertionError(call)
print('contained')
"""
        with patch.dict(os.environ, {"RESURRECTIO_CANARY": "not inherited"}):
            code, out = sandbox._run(tree, code, [], b"", time.monotonic() + 5, lambda: False)
        self.assertEqual((code, out), (0, b"contained\n"))

    def test_sigkill_reconciles_write_and_does_not_repeat_effect(self):
        with Daemon([]) as daemon:
            manifest, task = self._task(daemon)
        with Journal(self.state, task.id, create=True) as journal:
            snapshot(journal.directory, "candidate-0", source_files(task), task.paths)
        script = """
from pathlib import Path
import os, signal, sys
from agy_orchestrator.core.agents.ollama_worker import ToolCall, Workspace
from agy_orchestrator.resurrectio.runtime import Router
from agy_orchestrator.resurrectio.spec import Task, digest
from agy_orchestrator.resurrectio.state import Journal
from scripts.resurrectio_fixture import NORMALIZE, NORMALIZE_SOLUTION
BASELINE = NORMALIZE.files['main.py'].encode()
SOLUTION = NORMALIZE_SOLUTION.encode()
task = Task.parse(Path(sys.argv[2]).read_bytes())
write = Workspace.write_file
def crash(*args):
    write(*args)
    os.kill(os.getpid(), signal.SIGKILL)
Workspace.write_file = crash
with Journal(Path(sys.argv[1]), task.id) as journal:
    Router(journal, task, 'candidate-0', 1)(ToolCall('x','write_file',
        {'path':'main.py','expected_sha256':digest(BASELINE),'content':SOLUTION.decode()}, None))
"""
        proc = subprocess.run([sys.executable, "-c", script, str(self.state), str(manifest)], timeout=10)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        with Journal(self.state, task.id) as journal:
            self.assertEqual([e["state"] for e in journal.get("effects").values()], ["prepared"])
            router = Router(journal, task, "candidate-0", 1)
            router.recover()
            self.assertEqual([e["state"] for e in journal.get("effects").values()], ["committed"])
            leaf = journal.directory / "candidate-0/main.py"
            inode = leaf.stat().st_ino
            call = ToolCall("x", "write_file", write(SOLUTION)["function"]["arguments"], None)
            self.assertTrue(router(call)["ok"])
            self.assertEqual(leaf.stat().st_ino, inode)

    def test_global_admission_wait_cancel_and_crash_quarantine(self):
        script = """
from pathlib import Path
import sys, time
from agy_orchestrator.resurrectio.state import Admission
with Admission(Path(sys.argv[1])).request(time.monotonic()+4, lambda:False):
    print('admitted', flush=True)
    time.sleep(60)
"""
        proc = subprocess.Popen([sys.executable, "-c", script, str(self.admission.root)],
                                stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline(), "admitted\n")
            start = time.monotonic()
            with self.assertRaises(Cancelled), self.admission.request(
                start + 2, lambda: time.monotonic() - start > 0.12
            ):
                self.fail("second inference was admitted concurrently")
            proc.kill()
            proc.wait(timeout=5)
            with self.assertRaises(Uncertain), self.admission.request(
                time.monotonic() + 1, lambda: False
            ):
                self.fail("second inference was admitted after unknown remote effect")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            proc.stdout.close()


if __name__ == "__main__":
    unittest.main()

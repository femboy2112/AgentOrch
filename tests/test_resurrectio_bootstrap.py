"""Hermetic native Ollama and workspace regressions. Also runnable with unittest."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from agy_orchestrator.core.agents.ollama_agent import OllamaAgent
from agy_orchestrator.core.agents.fallback_agent import make_fallback_agent
from agy_orchestrator.core.agents.ollama_worker import (
    Workspace, WorkerError, invoke, run, DEFAULT_MODEL,
)
from agy_orchestrator.core.agents.mock_agent import MockAgent
from agy_orchestrator.execution.graph_plan import GraphPlan, PlanNode
from harness import roles
from harness.dispatch import dispatch_async


def call(name, **args):
    return {"function": {"name": name, "arguments": args}}


class Daemon:
    """Actual HTTP/NDJSON loopback transport, scripted model replies. No cloud."""
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __enter__(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append(request)
                if not owner.responses:
                    self.send_error(500)
                    return
                frames = owner.responses.pop(0)
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.end_headers()
                for frame in frames:
                    self.wfile.write(json.dumps(frame).encode() + b"\n")
                    self.wfile.flush()

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"models": [{"name": DEFAULT_MODEL}]}).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    @property
    def port(self):
        return self.server.server_port

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def turn(content="", *, calls=None, thinking=None, done=True):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    if thinking is not None:
        message["thinking"] = thinking
    return [{"message": message, "done": False},
            *([{"message": {"role": "assistant", "content": ""}, "done": True,
                "done_reason": "stop", "prompt_eval_count": 10, "eval_count": 2}] if done else [])]


class WorkspaceTests(unittest.TestCase):
    def test_scope_hash_and_readonly(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            p = Path(root)
            other = Path(outside) / "outside.txt"
            other.write_text("private")
            (p / "link").symlink_to(other)
            (p / "dirlink").symlink_to(outside, target_is_directory=True)
            (p / ".env").write_text("secret")
            (p / "tests").mkdir()
            (p / "tests" / "test_gate.py").write_text("protected")
            (p / "normal.txt").write_text("before")
            ws = Workspace(root, True)
            try:
                for path in ("../outside.txt", str(other), "link", "dirlink/outside.txt", ".env"):
                    self.assertFalse(invoke(ws, "read_file", {"path": path})["ok"])
                self.assertFalse(invoke(ws, "write_file", dict(path="link", content="bad", expected_sha256=None))["ok"])
                self.assertFalse(invoke(ws, "write_file", dict(path="tests/test_gate.py", content="bad", expected_sha256=None))["ok"])
                self.assertFalse(invoke(ws, "write_file", dict(path="normal.txt", content="bad", expected_sha256=None))["ok"])
                read = invoke(ws, "read_file", {"path": "normal.txt"})["result"]
                self.assertTrue(invoke(ws, "write_file", dict(path="normal.txt", content="after", expected_sha256=read["sha256"]))["ok"])
                self.assertFalse(invoke(ws, "write_file", dict(path="normal.txt", content="stale", expected_sha256=read["sha256"]))["ok"])
                self.assertEqual((p / "normal.txt").read_text(), "after")
                self.assertEqual(other.read_text(), "private")
                self.assertFalse(invoke(ws, "shell", {"command": "anything"})["ok"])
                self.assertFalse(invoke(ws, "read_file", {"path": "normal.txt", "extra": True})["ok"])
            finally:
                ws.close()
            read_only = Workspace(root, False)
            try:
                self.assertFalse(invoke(read_only, "write_file", dict(path="new.txt", content="bad", expected_sha256=None))["ok"])
                self.assertFalse((p / "new.txt").exists())
            finally:
                read_only.close()

    def test_truncated_turn_never_executes(self):
        with tempfile.TemporaryDirectory() as root, Daemon([
            turn(calls=[call("write_file", path="bad.txt", content="bad", expected_sha256=None)], done=False)
        ]) as daemon:
            ws = Workspace(root, True)
            try:
                with self.assertRaises(WorkerError):
                    run("write", ws, port=daemon.port, model=DEFAULT_MODEL)
                self.assertFalse((Path(root) / "bad.txt").exists())
            finally:
                ws.close()

    def test_complete_turn_preserves_thinking_and_tool_result(self):
        with tempfile.TemporaryDirectory() as root, Daemon([
            turn(calls=[call("write_file", path="new.txt", content="ok", expected_sha256=None)], thinking="opaque fixture"),
            turn("finished")
        ]) as daemon:
            ws = Workspace(root, True)
            try:
                answer, usage = run("write", ws, port=daemon.port, model=DEFAULT_MODEL)
                self.assertEqual(answer, "finished")
                self.assertEqual(usage, {"prompt_eval_count": 20, "eval_count": 4})
                self.assertEqual((Path(root) / "new.txt").read_text(), "ok")
                messages = daemon.requests[1]["messages"]
                self.assertEqual(messages[-2]["thinking"], "opaque fixture")
                self.assertEqual(messages[-1]["tool_name"], "write_file")
                self.assertTrue(json.loads(messages[-1]["content"])["ok"])
            finally:
                ws.close()

    def test_malformed_batch_does_not_partially_execute(self):
        with tempfile.TemporaryDirectory() as root, Daemon([
            turn(calls=[call("write_file", path="bad.txt", content="bad", expected_sha256=None), {"invalid": True}])
        ]) as daemon:
            ws = Workspace(root, True)
            try:
                with self.assertRaises(WorkerError):
                    run("write", ws, port=daemon.port, model=DEFAULT_MODEL)
                self.assertFalse((Path(root) / "bad.txt").exists())
            finally:
                ws.close()


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_feedback_red_to_green_through_real_subprocess(self):
        with tempfile.TemporaryDirectory() as root, Daemon([
            turn(calls=[call("write_file", path="result.txt", content="expected", expected_sha256=None)]),
            turn("wrote result")
        ]) as daemon, patch.dict(os.environ, {"AGY_OLLAMA_ONLY": "1", "AGY_OLLAMA_PORT": str(daemon.port),
                                              "AGY_LIVE_LEDGER": "off", "AGY_WORKER_PYTEST_XDIST": "0"}):
            result = await dispatch_async("Write result.txt", mode="feedback", out_dir=root,
                test_cmd=f'{sys.executable} -c "from pathlib import Path; assert Path(\'result.txt\').is_file() and Path(\'result.txt\').read_text()==\'expected\'"',
                max_iterations=1, telegram_enabled=False)
            self.assertTrue(result.success, result.error)
            self.assertEqual(result.quality["acceptance"], "fixture_verified_review_required")
            self.assertEqual((Path(root) / "result.txt").read_text(), "expected")
            self.assertEqual(len(daemon.requests), 2)
            self.assertEqual(daemon.requests[0]["model"], DEFAULT_MODEL)

    async def test_failing_verifier_is_not_dispatch_success(self):
        with tempfile.TemporaryDirectory() as root, Daemon([turn("done")]) as daemon, patch.dict(
            os.environ, {"AGY_OLLAMA_ONLY": "1", "AGY_OLLAMA_PORT": str(daemon.port), "AGY_LIVE_LEDGER": "off"}
        ):
            result = await dispatch_async("Write result", mode="feedback", out_dir=root,
                test_cmd=f'{sys.executable} -c "assert False"', max_iterations=1, telegram_enabled=False)
            self.assertFalse(result.success)
            self.assertEqual(result.quality["acceptance"], "not_accepted")

    async def test_green_baseline_is_refused_before_model(self):
        with tempfile.TemporaryDirectory() as root, Daemon([]) as daemon, patch.dict(
            os.environ, {"AGY_OLLAMA_ONLY": "1", "AGY_OLLAMA_PORT": str(daemon.port), "AGY_LIVE_LEDGER": "off"}
        ):
            result = await dispatch_async("Write result", mode="feedback", out_dir=root,
                test_cmd=f'{sys.executable} -c "assert True"', telegram_enabled=False)
            self.assertFalse(result.success)
            self.assertEqual(daemon.requests, [])

    async def test_plan_only_cannot_edit(self):
        with tempfile.TemporaryDirectory() as root, Daemon([
            turn(calls=[call("write_file", path="bad.txt", content="bad", expected_sha256=None)]),
            turn('["Read the code", "Implement the requested feature"]')
        ]) as daemon, patch.dict(os.environ, {"AGY_OLLAMA_ONLY": "1", "AGY_OLLAMA_PORT": str(daemon.port),
                                             "AGY_LIVE_LEDGER": "off"}):
            result = await dispatch_async("Plan a change", mode="master", plan_only=True, out_dir=root,
                                          telegram_enabled=False)
            self.assertTrue(result.success, result.error)
            self.assertFalse((Path(root) / "bad.txt").exists())
            names = [t["function"]["name"] for t in daemon.requests[0]["tools"]]
            self.assertNotIn("write_file", names)
            self.assertFalse(json.loads(daemon.requests[1]["messages"][-1]["content"])["ok"])

    async def test_profile_refuses_legacy_provider_before_execution(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AGY_OLLAMA_ONLY": "1"}):
            with self.assertRaises(ValueError):
                await dispatch_async("blocked", mode="feedback", out_dir=root,
                                     generator_chain=["codex"], test_cmd="true")

    async def test_vote_rechecks_delivered_tree(self):
        frames = [turn(calls=[call("write_file", path="result.txt", content="expected", expected_sha256=None)]),
                  turn("done")]
        with tempfile.TemporaryDirectory() as root, Daemon(frames + frames) as daemon, patch.dict(
            os.environ, {"AGY_OLLAMA_ONLY": "1", "AGY_OLLAMA_PORT": str(daemon.port), "AGY_LIVE_LEDGER": "off"}
        ):
            result = await dispatch_async("Write result", mode="vote", branches=2, out_dir=root,
                test_cmd=f'{sys.executable} -c "from pathlib import Path; assert Path(\'result.txt\').is_file()"',
                telegram_enabled=False)
            self.assertTrue(result.success, result.error)
            self.assertEqual(len(daemon.requests), 4)
            self.assertEqual((Path(root) / "result.txt").read_text(), "expected")

    async def test_operator_smoke_script_against_fixture_daemon(self):
        with Daemon([
            turn(calls=[call("write_file", path="result.txt", content="RESURRECTIO OK\n",
                             expected_sha256=None)]), turn("done")
        ]) as daemon:
            result = subprocess.run([sys.executable, "scripts/resurrectio_smoke.py", "--live",
                                     "--port", str(daemon.port)], capture_output=True, text=True,
                                    timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(len(daemon.requests), 2)

    async def test_discovery_and_default_readonly(self):
        with Daemon([]) as daemon, patch.dict(os.environ, {"AGY_OLLAMA_PORT": str(daemon.port)}):
            self.assertEqual(await OllamaAgent.get_available_models(), [DEFAULT_MODEL])
            self.assertNotIn("--write", OllamaAgent("read").build_command())
            self.assertIn("--write", OllamaAgent("draft", role="draft").build_command())
            self.assertNotIn("--write", OllamaAgent("draft", role="draft", read_only=True).build_command())
            with self.assertRaises(NotImplementedError):
                await OllamaAgent.get_model_usage(DEFAULT_MODEL)

    async def test_fallback_cwd_and_role_survive_base_hook(self):
        def hook(sub, _cls):
            sub.cwd = "/base"
            sub.read_only = False
        wrapped = make_fallback_agent([MockAgent], post_construct_hook=hook)("test", role="draft")
        wrapped.cwd = "/candidate"
        wrapped.read_only = True
        sub = wrapped._make_sub(MockAgent)
        self.assertEqual(sub.cwd, "/candidate")
        self.assertEqual(sub.role, "draft")
        self.assertTrue(sub.read_only)

    async def test_graph_nodes_use_distinct_cwds(self):
        seen = []
        class ProbeAgent(MockAgent):
            def build_command(self, piped_input=None):
                if getattr(self, "role", None) == "draft":
                    seen.append(self.cwd)
                    name = "alpha.txt" if "only-alpha" in self.prompt.split("Current Task to implement NOW:")[-1] else "beta.txt"
                    return [sys.executable, "-c",
                            'from pathlib import Path; import sys; Path(sys.argv[1]).write_text("marker"); print("done")',
                            name]
                return [sys.executable, "-c", 'print("APPROVED")']
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"AGY_OLLAMA_ONLY": "0", "AGY_LIVE_LEDGER": "off"}), patch.object(roles, "_class_for", return_value=ProbeAgent):
            base = Path(root)
            graph = GraphPlan(nodes=[
                PlanNode(id="A", task="only-alpha", deps=[]), PlanNode(id="B", task="only-beta", deps=[])])
            result = await dispatch_async("graph regression", mode="master", generator_chain=["grok"],
                critic_chain=["grok"], fallback=False, branches=1, max_iterations=1, plan_graph=graph,
                out_dir=root, max_parallel_nodes=2, merge_policy="fail", resume_policy="never",
                test_cmd=f'{sys.executable} -c "from pathlib import Path; assert any(Path().glob(\'*.txt\'))"',
                telegram_enabled=False)
            self.assertEqual(len(set(seen)), 2, seen)
            self.assertNotIn(root, seen)
            self.assertEqual(sorted(p.name for p in base.iterdir()), ["alpha.txt", "beta.txt"])
            self.assertTrue(result.quality["verified"], result.error)


if __name__ == "__main__":
    unittest.main()

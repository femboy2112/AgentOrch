"""Native Ollama protocol tests with a loopback-only scripted HTTP daemon."""
from __future__ import annotations

import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agy_orchestrator.core.agents.ollama_worker import (
    DEFAULT_MODEL,
    OllamaClient,
    SessionLimits,
    WorkerError,
    run_session,
    tool_specs,
)


def frame(*, content="", thinking=None, calls=None, done=False, **metadata):
    message = {"role": "assistant", "content": content}
    if thinking is not None:
        message["thinking"] = thinking
    if calls is not None:
        message["tool_calls"] = calls
    return {"done": done, "message": message, **metadata}


def terminal(content="", **usage):
    return frame(content=content, done=True, done_reason="stop", **usage)


def native_call(name, call_id=None, **arguments):
    payload = {"function": {"index": 0, "name": name, "arguments": arguments}}
    if call_id is not None:
        payload["id"] = call_id
    return payload


@contextmanager
def daemon(replies=(), *, capabilities=("completion", "tools", "thinking"), model=DEFAULT_MODEL):
    responses = iter(replies)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.path, None))
            if self.path == "/api/version":
                self.metadata({"version": "0.23.0"})
            elif self.path == "/api/tags":
                self.metadata({"models": [{"name": model, "digest": "a" * 64}]})
            else:
                self.send_error(404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            if self.path == "/api/show":
                self.metadata({"capabilities": list(capabilities), "serving_context_length": 8192})
            elif self.path == "/api/chat":
                reply = next(responses, ())
                if isinstance(reply, int):
                    self.send_response(reply)
                    self.send_header("Retry-After", "12")
                    self.send_header("Location", "http://127.0.0.1:1/redirect-target")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.end_headers()
                    try:
                        for part in reply:
                            if callable(part):
                                part()
                                continue
                            raw = part if isinstance(part, bytes) else json.dumps(part).encode() + b"\n"
                            self.wfile.write(raw)
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
            else:
                self.send_error(404)

        def metadata(self, body):
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_port, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class OllamaProtocolTests(unittest.TestCase):
    def test_discovery_and_ordered_native_results_preserve_exact_values(self):
        exposed = tool_specs(True)
        writes = []
        events = []
        leases = []

        @contextmanager
        def admission(deadline, cancel):
            self.assertGreater(deadline, time.monotonic())
            self.assertFalse(cancel())
            leases.append("enter")
            yield
            leases.append("leave")

        def router(call):
            writes.append((call.call_id, call.arguments))
            return {"ok": True, "result": {"exact": call.arguments["content"], "sha256": "e" * 64},
                    "effect_id": call.call_id, "pre_digest": None, "post_digest": "e" * 64}

        replies = [
            [frame(thinking="opaque"), frame(content="Start", calls=[
                native_call("write_file", "call_one", path="a.txt", content="é\n", expected_sha256=None),
            ]), frame(content=" here", calls=[
                native_call("write_file", "call_two", path="b.txt", content="  next ", expected_sha256=None),
            ]), terminal(prompt_eval_count=7, eval_count=3)],
            [terminal("finished", prompt_eval_count=14)],
        ]
        with daemon(replies) as (port, requests):
            result = run_session("fixture", router, client=OllamaClient(port, admission=admission),
                                 tools=exposed, on_event=lambda kind, payload: events.append((kind, payload)))
        self.assertEqual([path for path, _ in requests], [
            "/api/version", "/api/tags", "/api/show", "/api/chat", "/api/chat",
        ])
        self.assertEqual(leases, ["enter", "leave"] * 5)
        self.assertEqual(requests[2][1], {"model": DEFAULT_MODEL})
        self.assertEqual(result.capabilities.digest, "a" * 64)
        self.assertEqual(result.capabilities.context_length, 8192)
        self.assertEqual(result.usage, {"prompt_eval_count": 21, "eval_count": None})
        self.assertEqual(result.answer, "finished")
        self.assertEqual([call[0] for call in writes], ["turn-1-call-1", "turn-1-call-2"])
        chat = requests[-1][1]
        self.assertFalse(chat["truncate"])
        self.assertFalse(chat["shift"])
        assistant, first, second = chat["messages"][-3:]
        self.assertEqual(assistant["content"], "Start here")
        self.assertEqual(assistant["thinking"], "opaque")
        self.assertEqual([message["tool_call_id"] for message in (first, second)], ["call_one", "call_two"])
        self.assertEqual(json.loads(first["content"])["result"]["exact"], "é\n")
        self.assertEqual(json.loads(second["content"])["result"]["exact"], "  next ")
        self.assertNotIn("opaque", json.dumps(events))
        self.assertNotIn("a.txt", json.dumps(events))

    def test_malformed_batch_is_repaired_before_any_call_can_act(self):
        router = []
        replies = [
            [frame(calls=[
                native_call("write_file", path="bad.txt", content="bad", expected_sha256=None),
                native_call("write_file", path="wrong-type.txt", content=42, expected_sha256=None),
            ]), terminal()],
            [frame(calls=[native_call("host_shell", command="unsupported")]), terminal()],
            [terminal("done")],
        ]
        with daemon(replies) as (port, requests):
            result = run_session("original requirements", router.append, client=OllamaClient(port),
                                 tools=tool_specs(True))
        self.assertEqual(router, [])
        self.assertEqual((result.repairs, result.calls), (1, 1))
        retry = requests[-2][1]["messages"]
        self.assertEqual(retry[1]["content"], "original requirements")
        self.assertNotIn("bad.txt", json.dumps(retry))
        self.assertEqual(json.loads(requests[-1][1]["messages"][-1]["content"])["error"], "tool not granted")

    def test_bounded_repair_and_output_reservation(self):
        with daemon([[terminal()], [terminal()], [terminal()]]) as (port, requests):
            with self.assertRaises(WorkerError):
                run_session("fixture", None, client=OllamaClient(port), tools=[],
                            limits=SessionLimits(max_repairs=1))
        self.assertEqual(sum(path == "/api/chat" for path, _ in requests), 2)
        with daemon([[frame(calls=[native_call("read_file", path="a.txt")]), terminal()]]) as (port, requests):
            with self.assertRaisesRegex(WorkerError, "requested output token budget"):
                run_session("fixture", lambda call: {"ok": True, "result": {}},
                            client=OllamaClient(port), tools=tool_specs(False),
                            limits=SessionLimits(max_requested_output_tokens=7))
        self.assertEqual(requests[-1][1]["options"]["num_predict"], 7)

    def test_discovery_blocks_missing_capabilities_or_exact_model(self):
        cases = [({"capabilities": ("completion",)}, "capability"),
                 ({"model": "other:cloud"}, "model_unavailable")]
        for arguments, kind in cases:
            with self.subTest(kind=kind), daemon(**arguments) as (port, requests):
                with self.assertRaises(WorkerError) as caught:
                    run_session("fixture", None, client=OllamaClient(port), tools=tool_specs(True))
                self.assertEqual(caught.exception.kind, kind)
                self.assertNotIn("/api/chat", [path for path, _ in requests])

    def test_status_classes_and_redirect_refusal(self):
        for status, kind in ((302, "redirect_refused"), (401, "authorization"), (404, "model_unavailable"),
                             (429, "rate_limited"), (503, "overloaded"), (500, "provider_error")):
            with self.subTest(status=status), daemon([status]) as (port, requests):
                with self.assertRaises(WorkerError) as caught:
                    run_session("fixture", None, client=OllamaClient(port), tools=[])
                self.assertEqual(caught.exception.kind, kind)
                self.assertEqual(caught.exception.retry_after, 12)
                self.assertEqual(caught.exception.remote_uncertain, status == 500)
                self.assertEqual(sum(path == "/api/chat" for path, _ in requests), 1)

    def test_no_effects_from_transport_faults(self):
        request = frame(calls=[native_call("write_file", path="a.txt", content="data", expected_sha256=None)])
        bad_replies = [
            ([], "truncated"),
            ([b'{"done":true,"done_reason":"stop"}'], "truncated"),
            ([b'{"done":false,"done":true}\n'], "protocol"),
            ([frame(done=True, done_reason="length")], "incomplete_turn"),
            ([{"error": "fixture secret"}], "provider_stream_error"),
            ([frame(done=True, done_reason="stop", model="different")], "protocol"),
        ]
        for suffix, kind in bad_replies:
            with self.subTest(kind=kind), daemon([[request, *suffix]]) as (port, requests):
                effects = []
                with self.assertRaises(WorkerError) as caught:
                    run_session("fixture", effects.append, client=OllamaClient(port), tools=tool_specs(True))
                self.assertEqual(caught.exception.kind, kind)
                self.assertNotIn("fixture secret", str(caught.exception))
                self.assertEqual(effects, [])
                self.assertEqual(sum(path == "/api/chat" for path, _ in requests), 1)

    def test_cancel_closes_active_stream_and_marks_uncertain_admission(self):
        started, unblock, cancelled = threading.Event(), threading.Event(), threading.Event()
        lease_errors = []

        @contextmanager
        def admission(deadline, cancel):
            try:
                yield
            except WorkerError as exc:
                lease_errors.append((exc.kind, exc.remote_uncertain))
                raise

        def hold_response():
            started.set()
            unblock.wait(2)

        with daemon([[frame(content="partial"), hold_response, terminal("too late")]]) as (port, _):
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(run_session, "fixture", None, tools=[],
                                         client=OllamaClient(port, cancel=cancelled.is_set,
                                                             admission=admission))
                try:
                    self.assertTrue(started.wait(1))
                    cancelled.set()
                    with self.assertRaises(WorkerError) as caught:
                        future.result(timeout=1)
                finally:
                    unblock.set()
        self.assertEqual(caught.exception.kind, "cancelled")
        self.assertEqual(lease_errors, [("cancelled", True)])

    def test_absolute_deadline_stops_a_slow_drip_without_effects(self):
        started = threading.Event()

        def drip():
            time.sleep(0.015)

        replies = [[started.set, *[item for _ in range(20) for item in (frame(content="x"), drip)], terminal()]]
        with daemon(replies) as (port, _):
            with self.assertRaises(WorkerError) as caught:
                run_session("fixture", None, tools=[], client=OllamaClient(port, request_timeout=0.12))
        self.assertTrue(started.is_set())
        self.assertEqual(caught.exception.kind, "timeout")
        self.assertTrue(caught.exception.remote_uncertain)

    def test_context_and_reported_budget_fail_before_effects(self):
        effects = []
        with daemon([]) as (port, requests):
            with self.assertRaisesRegex(WorkerError, "prompt exceeds"):
                run_session("x" * 1000, effects.append, tools=[], client=OllamaClient(port),
                            limits=SessionLimits(max_context_bytes=500))
        self.assertEqual(requests, [])
        with daemon([[frame(calls=[native_call("read_file", path="file.txt")]),
                      terminal(prompt_eval_count=100, eval_count=10)]]) as (port, _):
            with self.assertRaisesRegex(WorkerError, "reported token budget"):
                run_session("fixture", effects.append, tools=tool_specs(False), client=OllamaClient(port),
                            limits=SessionLimits(max_reported_tokens=100))
        self.assertEqual(effects, [])


if __name__ == "__main__":
    unittest.main()

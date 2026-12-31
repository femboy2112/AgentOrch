"""The direct ollama.com route: off by default, one host over verified TLS, and the key stays put.

A made-up key and a loopback TLS server with its own test CA. The connection to ollama.com:443 is
turned to that server at the socket; the client's TLS checks run unchanged."""
from __future__ import annotations

import json
import os
import pickle
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_resurrectio_runtime import SOLUTION, write

from agy_orchestrator.core.agents.ollama_worker import (
    DEFAULT_MODEL,
    DIRECT_ROUTE,
    CloudKey,
    OllamaClient,
    WorkerError,
    load_cloud_key,
)
from agy_orchestrator.resurrectio import cli, runtime
from agy_orchestrator.resurrectio.runtime import Run
from agy_orchestrator.resurrectio.spec import Refused, Task
from agy_orchestrator.resurrectio.state import Admission, Journal, private_dir
from scripts.resurrectio_fixture import prepare

KEY = "made-up-test-key.0123456789abcdef"
CLOUD_MODEL = DEFAULT_MODEL.removesuffix("-cloud")
BODY = "PROVIDER-BODY-MARKER"


def certificate(folder: Path, name: str, host: str) -> None:
    def openssl(*args):
        subprocess.run(("/usr/bin/openssl", *args), cwd=folder, check=True, capture_output=True, timeout=30)

    if not (folder / "ca.pem").exists():
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
                "-days", "2", "-subj", "/CN=fixture CA")
    (folder / f"{name}.ext").write_text(f"subjectAltName=DNS:{host}\n")
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key", "-out", f"{name}.csr",
            "-subj", f"/CN={host}")
    openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", f"{name}.pem", "-days", "2", "-extfile", f"{name}.ext")


class Server:
    """A stand-in for ollama.com (TLS) or for the loopback daemon (plain)."""

    def __init__(self, replies=(), *, certificate=None, model=CLOUD_MODEL):
        self.replies, self.seen, self.answered = list(replies), [], 0
        self.status = {}  # path -> (code, headers)
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                return

            def respond(self, code, raw=b"", headers=(), content_type="application/json"):
                self.send_response(code)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def handle_request(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                parent.seen.append((self.command, self.path, dict(self.headers), body))
                if self.path in parent.status:
                    code, headers = parent.status[self.path]
                    return self.respond(code, BODY.encode(), headers)
                if self.path == "/api/version":
                    return self.respond(200, b'{"version":"0.23.0"}')
                if self.path == "/api/tags":
                    return self.respond(200, json.dumps({"models": [{"name": model}]}).encode())
                if self.path == "/api/show":
                    return self.respond(200, b'{"capabilities":["completion","tools"]}')
                if self.path != "/api/chat" or parent.answered >= len(parent.replies):
                    return self.respond(400)
                calls = parent.replies[parent.answered]
                parent.answered += 1
                message = {"role": "assistant", "content": "Done" if calls is None else ""}
                if calls:
                    message["tool_calls"] = calls
                frame = {"done": True, "done_reason": "stop", "message": message,
                         "prompt_eval_count": 20, "eval_count": 4}
                return self.respond(200, json.dumps(frame).encode() + b"\n",
                                    content_type="application/x-ndjson")

            do_GET = do_POST = handle_request

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *_: None  # a refused handshake is the point of some tests
        if certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(f"{certificate}.pem", f"{certificate}.key")
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class DirectRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pki = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.pki.cleanup)
        folder = Path(cls.pki.name)
        certificate(folder, "cloud", "ollama.com")
        certificate(folder, "other", "not-ollama.example")
        cls.cloud, cls.other, cls.ca = folder / "cloud", folder / "other", str(folder / "ca.pem")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = private_dir(self.root / "state")
        self.admission = Admission(self.root / "admission")
        environment = patch.dict(os.environ, {"SSL_CERT_FILE": self.ca}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("OLLAMA_API_KEY", None)  # never a real key in a test
        self.asked = []

    def route_to(self, server):
        real = socket.create_connection

        def connect(address, *args, **kwargs):
            self.asked.append(address)
            return real(("127.0.0.1", server.port) if address == ("ollama.com", 443) else address,
                        *args, **kwargs)

        routed = patch.object(socket, "create_connection", connect)
        routed.start()
        self.addCleanup(routed.stop)

    def manifest(self, **changes):
        path = prepare(self.root / "fixture", "task", 11434)
        data = json.loads(path.read_bytes())
        del data["port"]
        return json.dumps({**data, "route": DIRECT_ROUTE, **changes}).encode()

    def execute(self, raw, **kwargs):
        with Journal(self.state, "task", create=True) as journal:
            outcome = Run(journal, self.admission, lambda: False, **kwargs).execute(raw)
            return outcome, journal.inspect(events=True)

    def assert_no_key_on_disk(self, *except_for):
        for path in self.root.rglob("*"):
            if path.is_file() and path not in except_for:
                self.assertNotIn(KEY.encode(), path.read_bytes(), path)

    def client(self, **kwargs):
        return OllamaClient(1, cloud_key=CloudKey(KEY), **kwargs)

    def discover(self, client=None):
        return (client or self.client()).discover(deadline=time.monotonic() + 20)

    def test_a_direct_run_uses_one_host_bearer_key_and_leaves_no_trace_of_it(self):
        children = []
        popen = subprocess.Popen

        class Watched(popen):
            def __init__(self, args, *rest, **kwargs):
                env = kwargs.get("env")
                children.append(repr(args) + repr(dict(os.environ) if env is None else env))
                super().__init__(args, *rest, **kwargs)

        os.environ["OLLAMA_API_KEY"] = KEY
        with Server([[write(SOLUTION)], None], certificate=self.cloud) as cloud:
            self.route_to(cloud)
            with patch.object(subprocess, "Popen", Watched):
                view, history = self.execute(self.manifest())
        self.assertEqual(view["status"], "review_required", view)
        self.assertEqual(set(self.asked), {("ollama.com", 443)})
        self.assertEqual([(method, path) for method, path, _, _ in cloud.seen],
                         [("GET", "/api/tags"), ("POST", "/api/show"), ("POST", "/api/chat"),
                          ("POST", "/api/chat")])
        for _, _, headers, body in cloud.seen:
            self.assertEqual((headers["Authorization"], headers["Host"]), ("Bearer " + KEY, "ollama.com"))
            self.assertNotIn(KEY.encode(), body)
        self.assertEqual({json.loads(body)["model"] for _, path, _, body in cloud.seen if body},
                         {CLOUD_MODEL})
        receipt = json.loads((self.state / "task/receipt.json").read_text())
        self.assertEqual((receipt["model"]["route"], receipt["model"]["model"]), (DIRECT_ROUTE, CLOUD_MODEL))
        self.assertNotIn("OLLAMA_API_KEY", os.environ)
        self.assertTrue(children)
        self.assertNotIn(KEY, "".join(children))
        self.assertNotIn(KEY, json.dumps(history))
        self.assert_no_key_on_disk()

    def test_the_loopback_route_is_unchanged_and_never_carries_the_key(self):
        os.environ["OLLAMA_API_KEY"] = KEY
        with Server([[write(SOLUTION)], None], model=DEFAULT_MODEL) as daemon:
            path = prepare(self.root / "fixture", "task", daemon.port)
            view, _ = self.execute(path.read_bytes(), key_file=self.root / "never-read")
        self.assertEqual(view["status"], "review_required", view)
        self.assertEqual([path for _, path, _, _ in daemon.seen][:3], ["/api/version", "/api/tags", "/api/show"])
        for _, _, headers, body in daemon.seen:
            self.assertNotIn("Authorization", headers)
            self.assertNotIn(KEY.encode(), body)
        self.assertEqual(json.loads((self.state / "task/receipt.json").read_text())["model"]["route"], "loopback")

    def test_a_direct_manifest_without_a_key_blocks_before_any_request(self):
        with Server(certificate=self.cloud) as cloud:
            self.route_to(cloud)
            view, _ = self.execute(self.manifest())
        self.assertEqual((view["status"], view["detail"]), ("blocked", {"error": "authorization"}), view)
        self.assertEqual((cloud.seen, self.asked), ([], []))

    def test_the_command_line_takes_a_private_key_file_and_no_key(self):
        path = self.root / "cloud-token"
        path.write_text(KEY + "\n")
        path.chmod(0o600)
        manifest = self.root / "task.json"
        manifest.write_bytes(self.manifest())
        out, err = StringIO(), StringIO()
        argv = ["--state-dir", str(self.state), "--ollama-key-file", str(path), "run", str(manifest)]
        with Server([[write(SOLUTION)], None], certificate=self.cloud) as cloud:
            self.route_to(cloud)
            with patch.object(cli.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.root))), \
                    redirect_stdout(out), redirect_stderr(err):
                code = cli.main(argv)
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(cloud.seen[0][2]["Authorization"], "Bearer " + KEY)
        self.assertNotIn(KEY, out.getvalue() + err.getvalue() + " ".join(argv))
        self.assert_no_key_on_disk(path)

    def test_only_a_private_regular_key_file_is_read(self):
        good = self.root / "token"
        good.write_text(KEY + "\n")
        good.chmod(0o600)
        self.assertEqual(load_cloud_key(good).authorization(), "Bearer " + KEY)
        link, hard, shared = self.root / "link", self.root / "hard", self.root / "shared"
        link.symlink_to(good)
        shared.write_text(KEY)
        shared.chmod(0o640)
        spaced = self.root / "spaced"
        spaced.write_text(KEY + " extra")
        spaced.chmod(0o600)
        os.environ["OLLAMA_API_KEY"] = KEY  # a named file never falls back to the variable
        for path in (link, shared, spaced, self.root, self.root / "absent"):
            os.environ["OLLAMA_API_KEY"] = KEY
            with self.subTest(path=path.name), self.assertRaises(WorkerError) as refused:
                load_cloud_key(path)
            self.assertNotIn("OLLAMA_API_KEY", os.environ)
            text = "".join(traceback.format_exception(refused.exception))
            self.assertNotIn(KEY, str(refused.exception))
            self.assertNotIn(str(self.root), str(refused.exception))
            self.assertNotIn(KEY, text)
        os.link(good, hard)
        with self.assertRaises(WorkerError):
            load_cloud_key(good)

    def test_a_key_file_inside_the_run_state_or_source_is_refused(self):
        raw = self.manifest()
        for folder in (self.state, self.root / "fixture/repo"):
            with self.subTest(folder=folder.name):
                path = folder / "token"
                path.write_text(KEY)
                path.chmod(0o600)
                view, _ = self.execute(raw, key_file=path)
                self.assertEqual(view["status"], "blocked", view)
                self.assertIn("may not be inside", view["detail"]["error"])

    def test_a_key_shows_in_no_representation(self):
        key = CloudKey(KEY)
        client = OllamaClient(1, cloud_key=key)
        self.assertNotIn(KEY, f"{key!r} {key} {vars(client)}")
        for attempt in (lambda: pickle.dumps(key), lambda: vars(key)):
            with self.assertRaises(TypeError):
                attempt()
        for bad in ("short", KEY + "\r\nX-Injected: 1", "a" * 600, None):
            with self.assertRaises(WorkerError) as refused:
                CloudKey(bad)
            self.assertNotIn(str(bad), str(refused.exception))
        with self.assertRaises(WorkerError):
            OllamaClient(1, cloud_key=KEY)

    def test_401_and_429_are_named_without_the_body_or_the_key(self):
        for code, kind, headers in ((401, "authorization", ()), (429, "rate_limited", (("Retry-After", "7"),))):
            with self.subTest(code=code), Server(certificate=self.cloud) as cloud:
                cloud.status["/api/tags"] = (code, headers)
                self.route_to(cloud)
                with self.assertRaises(WorkerError) as refused:
                    self.discover()
                error = refused.exception
                self.assertEqual((error.kind, error.retry_after), (kind, 7 if headers else None))
                text = "".join(traceback.format_exception(error))
                self.assertIn(f"HTTP {code}", text)
                self.assertNotIn(BODY, text)
                self.assertNotIn(KEY, text)

    def test_the_runtime_records_a_refusal_without_the_body_or_the_key(self):
        for code, status, error in ((401, "blocked", "authorization"),
                                    (429, "waiting_for_provider", "rate_limited")):
            with self.subTest(code=code), Server(certificate=self.cloud) as cloud:
                self.setUp()
                cloud.status["/api/chat"] = (code, ())
                self.route_to(cloud)
                os.environ["OLLAMA_API_KEY"] = KEY
                view, history = self.execute(self.manifest())
                self.assertEqual((view["status"], view["detail"]["error"]), (status, error), view)
                self.assertNotIn(BODY, json.dumps(history))
                self.assert_no_key_on_disk()

    def test_a_redirect_is_not_followed(self):
        with Server() as elsewhere, Server(certificate=self.cloud) as cloud:
            cloud.status["/api/tags"] = (302, (("Location", f"http://127.0.0.1:{elsewhere.port}/api/tags"),))
            self.route_to(cloud)
            with self.assertRaises(WorkerError) as refused:
                self.discover()
        self.assertEqual(refused.exception.kind, "redirect_refused")
        self.assertEqual((elsewhere.seen, self.asked), ([], [("ollama.com", 443)]))

    def test_an_untrusted_or_misnamed_certificate_gets_no_request(self):
        for name, server_certificate, trust in (("unknown CA", self.cloud, None),
                                                ("another host", self.other, self.ca)):
            with self.subTest(name=name), Server(certificate=server_certificate) as cloud:
                self.route_to(cloud)
                with patch.dict(os.environ, {"SSL_CERT_FILE": trust or os.devnull}), \
                        self.assertRaises(WorkerError) as refused:
                    self.discover()
                self.assertEqual(refused.exception.kind, "tls")
                self.assertEqual(cloud.seen, [])

    def test_plain_http_on_the_far_end_gets_no_request(self):
        with Server() as plain:
            self.route_to(plain)
            with self.assertRaises(WorkerError) as refused:
                self.discover()
        self.assertEqual(refused.exception.kind, "unavailable")
        self.assertNotIn(KEY, str(plain.seen))
        self.assertEqual([entry for entry in plain.seen if entry[1].startswith("/api/")], [])

    def test_proxy_and_key_log_variables_change_nothing(self):
        log = self.root / "tls-keys"
        dead = "http://127.0.0.1:1"
        with patch.dict(os.environ, {"HTTPS_PROXY": dead, "https_proxy": dead, "ALL_PROXY": dead,
                                     "SSLKEYLOGFILE": str(log)}), Server(certificate=self.cloud) as cloud:
            self.route_to(cloud)
            found = self.discover()
        self.assertEqual((found.route, found.model, self.asked[0]),
                         (DIRECT_ROUTE, CLOUD_MODEL, ("ollama.com", 443)))
        self.assertFalse(log.exists())

    def test_the_existing_token_limit_applies_to_the_direct_route(self):
        with Server([None], certificate=self.cloud) as cloud:
            self.route_to(cloud)
            os.environ["OLLAMA_API_KEY"] = KEY
            with patch.object(runtime, "WORKER_LIMITS", replace(runtime.WORKER_LIMITS, max_reported_tokens=10)):
                view, _ = self.execute(self.manifest())
        self.assertEqual((view["status"], view["detail"]), ("failed", {"error": "budget"}), view)

    def test_only_the_named_route_without_a_port_is_accepted(self):
        data = json.loads(self.manifest())
        for change in ({"route": "https://elsewhere.example"}, {"route": None}, {"port": 11434}):
            with self.subTest(change=change), self.assertRaisesRegex(Refused, "route can only be"):
                Task.parse(json.dumps({**data, **change}).encode())
        del data["route"]
        self.assertIsNone(Task.parse(json.dumps(data).encode()).route)


if __name__ == "__main__":
    unittest.main()

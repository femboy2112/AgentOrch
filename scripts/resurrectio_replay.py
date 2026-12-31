#!/usr/bin/env python3
"""Measure the strict CLI against a deterministic, loopback-only scripted daemon."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agy_orchestrator.core.agents.ollama_worker import DEFAULT_MODEL as MODEL
from scripts import resurrectio_fixture as fixture

ROOT = Path(__file__).resolve().parents[1]
CORPUS = "resurrectio-replay-v1"
ISOLATED_CLI = """
import sys
from types import SimpleNamespace
from agy_orchestrator.resurrectio import cli

# Keep replay quarantine and queue files separate from the operator's real account.
fixture_home = sys.argv[1]
cli.pwd = SimpleNamespace(getpwuid=lambda _: SimpleNamespace(pw_dir=fixture_home))
raise SystemExit(cli.main(sys.argv[2:]))
"""


@dataclass(frozen=True)
class Trial:
    name: str
    mode: str
    candidate: str | None
    path: str = "main.py"
    complete: bool = True
    expected_status: str = "failed"
    engineering: fixture.EngineeringFixture = fixture.NORMALIZE


TRIALS = (
    Trial("pair-1-a", "direct", fixture.NORMALIZE.solution, expected_status="review_required"),
    Trial("pair-1-b", "feedback", fixture.NORMALIZE.solution, expected_status="review_required"),
    Trial("pair-2-b", "feedback", fixture.INVENTORY.solution, path="inventory.py",
          expected_status="review_required", engineering=fixture.INVENTORY),
    Trial("pair-2-a", "direct", fixture.INVENTORY.solution, path="inventory.py",
          expected_status="review_required", engineering=fixture.INVENTORY),
    Trial("no-op", "direct", None),
    Trial("single-case-overfit", "direct", 'print("RESURRECTIO FLASH")\n'),
    Trial("out-of-scope", "direct", 'print("forbidden")\n', path="unapproved.py"),
    Trial("truncated-turn", "direct", fixture.NORMALIZE.solution, complete=False,
          expected_status="unknown_effect"),
)


def streamed_reply(trial: Trial, request_no: int) -> list[dict]:
    message = {"role": "assistant", "content": "Scripted fixture reply."}
    if request_no == 1 and trial.candidate is not None:
        preimage = trial.engineering.files.get(trial.path)
        message["content"] = ""
        message["tool_calls"] = [{"id": "fixture_call", "function": {
            "index": 0, "name": "write_file", "arguments": {
                "path": trial.path, "content": trial.candidate,
                "expected_sha256": hashlib.sha256(preimage.encode()).hexdigest() if preimage else None,
            },
        }}]
    frames = [{"done": False, "message": message}]
    if trial.complete:
        frames.append({"done": True, "done_reason": "stop",
                       "message": {"role": "assistant", "content": ""},
                       "prompt_eval_count": 10, "eval_count": 2})
    return frames


class FixtureServer:
    def __init__(self, trial: Trial):
        self.trial = trial
        self.routes: list[str] = []
        self.requests: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, body: bytes, content_type: str = "application/json"):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                owner.routes.append(self.path)
                metadata = {"/api/version": {"version": "0.23.0"},
                            "/api/tags": {"models": [{"name": MODEL}]}}
                if self.path not in metadata:
                    self.send_error(404)
                    return
                self.reply(json.dumps(metadata[self.path]).encode())

            def do_POST(self):
                owner.routes.append(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1024 * 1024:
                    self.send_error(413)
                    return
                body = json.loads(self.rfile.read(length))
                if body.get("model") != MODEL:
                    self.send_error(400)
                    return
                if self.path == "/api/show":
                    self.reply(b'{"capabilities":["completion","tools","thinking"]}')
                    return
                if self.path != "/api/chat":
                    self.send_error(404)
                    return
                request_no = len(owner.requests) + 1
                if request_no > 8 or body.get("stream") is not True:
                    self.send_error(400)
                    return
                frames = streamed_reply(owner.trial, request_no)
                tool_results = [json.loads(message["content"]) for message in body["messages"]
                                if message.get("role") == "tool"]
                usage = [{key: frame[key] for key in ("prompt_eval_count", "eval_count")}
                         for frame in frames if frame["done"]]
                owner.requests.append({"request": request_no, "tool_results": tool_results,
                                       "scripted_usage": usage[0] if usage else None})
                self.reply(b"".join(json.dumps(frame).encode() + b"\n" for frame in frames),
                           "application/x-ndjson")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def invoke(state: Path, env: dict, *args: str) -> tuple[dict, dict]:
    command = [sys.executable, "-c", ISOLATED_CLI, env["HOME"], "--state-dir", str(state), *args]
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.monotonic_ns()
    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=75,
                            check=False)
    wall_ms = (time.monotonic_ns() - start) / 1_000_000
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    measured = {"wall_ms": round(wall_ms, 3), "child_user_ms": round((after.ru_utime - before.ru_utime) * 1000, 3),
                "child_system_ms": round((after.ru_stime - before.ru_stime) * 1000, 3),
                "child_peak_rss_bytes": None}
    return {"exit": result.returncode, "stdout": result.stdout, "stderr": result.stderr}, measured


def run_trial(trial: Trial, output: Path, env: dict) -> dict:
    state = output / "state"
    with FixtureServer(trial) as mock:
        manifest_path = fixture.prepare(output / trial.name, trial.name, mock.server.server_port,
                                        trial.mode, trial.engineering)
        manifest = json.loads(manifest_path.read_text())
        run, measured = invoke(state, env, "run", str(manifest_path))
        receipt, _ = invoke(state, env, "status", trial.name, "--events")
    manifest["repository"] = "repo"
    manifest["oracle"]["path"] = "oracle.json"
    try:
        status = json.loads(receipt["stdout"])
    except json.JSONDecodeError:
        status = {}
    if not isinstance(status, dict):
        status = {}
    observed = status.get("status")
    expected_review = trial.expected_status == "review_required"
    source_clean = not fixture.git(manifest_path.parent / "repo", "status", "--porcelain")
    effects = [event["detail"] for event in status.get("events", []) if event["kind"] == "effect"
               and event["detail"]["state"] == "committed"]
    expected_writes = []
    if trial.candidate is not None and trial.complete and trial.path in trial.engineering.files:
        expected_writes.append(trial.path)
    artifact = state / trial.name / "receipt.json"
    promoted = json.loads(artifact.read_text()) if artifact.is_file() else None
    report = {"trial": trial.name, "manifest": manifest, "expected_status": trial.expected_status,
              "status": observed, "source_clean": source_clean, "run": run, "promoted": promoted,
              "receipt": receipt, "timing": measured, "routes": mock.routes, "requests": mock.requests}
    report["passed"] = (
        observed == trial.expected_status and source_clean and receipt["exit"] == 0
        and (run["exit"] == 0) == expected_review and bool(mock.requests)
        and [effect["path"] for effect in effects] == expected_writes
        and bool(promoted and not promoted["baseline"]["green"] and promoted["final"]["green"]
                 and promoted["changed"] == expected_writes) == expected_review
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new private artifact directory")
    args = parser.parse_args()
    os.umask(0o077)
    output = args.output.resolve()
    output.mkdir(mode=0o700)
    home = output / "home"
    home.mkdir(mode=0o700)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8",
           "XDG_STATE_HOME": str(home / ".local" / "state")}
    rows = [run_trial(trial, output, env) for trial in TRIALS]
    report = {"version": 1, "corpus": CORPUS, "source_head": fixture.git(ROOT, "rev-parse", "HEAD"),
              "source_dirty": bool(fixture.git(ROOT, "status", "--porcelain")),
              "runtime_python": sys.version.split()[0], "daemon": "scripted loopback; no model",
              "model_tag": MODEL, "pair_order": "AB/BA", "trials": rows}
    fixture.write_json(output / "report.json", report)
    print(output / "report.json")
    return 0 if all(row["passed"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())

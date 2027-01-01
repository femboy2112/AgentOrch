"""Operator entry point for the isolated runtime."""
from __future__ import annotations

import argparse
import json
import os
import pwd
import signal
import sqlite3
import threading
from pathlib import Path

from .broker import command as broker_command
from .runtime import Run, check_artifact
from .sandbox import Sandbox
from .spec import Refused, Task, regular_bytes
from .state import Admission, Backpressure, Journal, Uncertain, lock, private_dir, queued_jobs

MAX_QUEUED = 8


def admission_root() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/agentorch-admission"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness resurrectio")
    parser.add_argument("--state-dir", required=True, type=Path, help="absolute private durable state directory")
    parser.add_argument("--ollama-key-file", type=Path,
                        help="0600 file with an ollama.com key, for a manifest whose route is direct; "
                             "without it OLLAMA_API_KEY is read")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("run", "run a pinned manifest"), ("queue", "enqueue a pinned manifest")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("manifest", type=Path)
    for command in ("status", "cancel", "resume"):
        child = commands.add_parser(command)
        child.add_argument("id")
        if command == "status":
            child.add_argument("--events", action="store_true")
    broker = commands.add_parser("broker", help="operator broker for a graph node's Furnace job")
    actions = broker.add_subparsers(dest="action", required=True)
    for action in ("step", "cancel", "revoke"):  # one parser each: the run ID may follow --grant
        child = actions.add_parser(action)
        child.add_argument("--grant", required=True, type=Path, help="private operator job grant")
        if action != "revoke":
            child.add_argument("id")
    commands.add_parser("doctor", help="probe local kernel isolation without inference")
    commands.add_parser("work", help="process one queued job in submission order")
    clear = commands.add_parser("clear-inference", help="clear abandoned inference after checking the daemon")
    clear.add_argument("--confirm-quiescent", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        if not args.state_dir.parent.is_dir():  # an empty state would forget every run, so none is started
            raise Refused("the state directory's parent does not exist: is its disk mounted?")
        state = private_dir(args.state_dir)
        if args.command == "doctor":
            Sandbox(state).probe()
            print(json.dumps({"sandbox": "ready", "inference": "NOT_RUN", "furnace": "NOT_RUN"}))
            return 0
        if args.command in {"status", "cancel"}:
            with Journal(state, args.id) as journal:
                if args.command == "cancel":
                    journal.cancel()
                info = journal.inspect(events=getattr(args, "events", False), check_owner=True)
                try:
                    check_artifact(journal, info)
                except Uncertain:
                    info.update(status="unknown_effect", detail={"error": "artifact_integrity_failed"})
                    print(json.dumps(info, sort_keys=True))
                    return 1
                print(json.dumps(info, sort_keys=True))
            return 0
        if args.command == "broker":
            code, result = broker_command(state, args.action, args.grant, getattr(args, "id", None))
            print(json.dumps(result, sort_keys=True))
            return code
        manifest = None
        if args.command in {"run", "queue"}:
            manifest = regular_bytes(args.manifest, 65536)
            task = Task.parse(manifest)
            if state.is_relative_to(task.repository):
                raise Refused("state must be outside the source checkout")
            run_id = task.id
            if args.command == "queue":
                with lock(state / ".queue.lock") as held:
                    if not held:
                        raise Backpressure("queue submission is busy")
                    ids = queued_jobs(state)
                    if len(ids) >= MAX_QUEUED and run_id not in ids:
                        raise Backpressure("durable queue is full")
                    with Journal(state, run_id, create=True) as journal:
                        info = Run(journal, None, lambda: False).prepare(manifest)
                print(json.dumps(info, sort_keys=True))
                return 0
        elif args.command == "work":
            ids = queued_jobs(state)
            if not ids:
                print(json.dumps({"status": "idle"}))
                return 0
            run_id = ids[0]
        elif args.command == "resume":
            run_id = args.id
        admission = Admission(admission_root())
        if args.command == "clear-inference":
            admission.clear()
            print(json.dumps({"inference": "cleared_by_operator"}))
            return 0
        interrupted = threading.Event()
        handlers = {sig: signal.signal(sig, lambda *_: interrupted.set())
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            with Journal(state, run_id, create=manifest is not None) as journal:
                info = Run(journal, admission, interrupted.is_set,
                           key_file=args.ollama_key_file).execute(manifest)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        print(json.dumps(info, sort_keys=True))
        return 0 if info["status"] == "review_required" else 1
    except (Refused, Backpressure, Uncertain) as exc:
        print(json.dumps({"status": "blocked", "error": str(exc)}))
    except (OSError, sqlite3.Error, UnicodeError, ValueError):
        print(json.dumps({"status": "blocked", "error": "invalid input or durable storage unavailable"}))
    return 1

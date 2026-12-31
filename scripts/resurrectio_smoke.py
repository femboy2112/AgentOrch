#!/usr/bin/env python3
"""Explicitly opted-in live Ollama text fixture; never executes model-generated code."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
MODEL = "deepseek-v4.1-flash:1214-cloud"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="allow one synthetic cloud-capable task")
    parser.add_argument("--port", type=int, default=11434)
    parser.add_argument("--model", default=MODEL)
    args = parser.parse_args()
    if not args.live:
        parser.error("explicit --live required; synthetic data will be sent to configured Ollama")
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    with tempfile.TemporaryDirectory(prefix="resurrectio-smoke-") as fixture:
        verifier = ("from pathlib import Path; p=Path('result.txt'); "
                    "assert p.is_file() and not p.is_symlink() "
                    "and p.read_bytes()==b'RESURRECTIO OK\\n'; "
                    "assert sorted(x.name for x in Path('.').iterdir())==['result.txt']")
        env = dict(os.environ, AGY_OLLAMA_ONLY="1", AGY_OLLAMA_PORT=str(args.port),
                   AGY_LIVE_LEDGER="off")
        env.pop("AGY_BENCH_MOCK", None)
        env.pop("AGY_NOTIFY", None)
        command = [sys.executable, "-m", "harness", "do",
                   "Create result.txt containing exactly RESURRECTIO OK followed by one newline. "
                   "Do not change any other files; the host runs the verification.",
                   "--mode", "feedback", "--direct", "--out-dir", fixture,
                   "--generator", "ollama", "--critic", "ollama", "--gen-model", args.model,
                   "--no-fallback", "--max-iterations", "1", "--no-telegram",
                   "--allow-paths", "result.txt",
                   "--test-cmd", shlex.join([sys.executable, "-c", verifier])]
        result = subprocess.run(command, cwd=ROOT, env=env, check=False)
        if result.returncode:
            return result.returncode
        if (Path(fixture) / "result.txt").read_bytes() != b"RESURRECTIO OK\n":
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

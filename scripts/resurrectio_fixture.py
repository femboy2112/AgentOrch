#!/usr/bin/env python3
"""Prepare a committed synthetic task and a separate, pinned oracle. Offline only."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class EngineeringFixture:
    objective: str
    files: dict[str, str]
    cases: tuple[tuple[str, str], ...]
    edit: str
    solution: str


NORMALIZE = EngineeringFixture(
    "Update main.py to read one line on stdin, strip surrounding whitespace, "
    "convert the line to uppercase and print it with the prefix RESURRECTIO "
    "and a single separating space. Keep the trailing newline and use no dependencies.",
    {"main.py": 'import sys\n\nprint("UNQUALIFIED")\n'},
    (("flash\n", "RESURRECTIO FLASH\n"), ("  R420 ok  \n", "RESURRECTIO R420 OK\n"),
     ("a-z\n", "RESURRECTIO A-Z\n")),
    "main.py", 'import sys\n\nprint("RESURRECTIO " + sys.stdin.readline().strip().upper())\n',
)
INVENTORY = EngineeringFixture(
    "Fix inventory.py to calculate a line total as quantity multiplied by unit price in cents. "
    "Keep the existing CLI and support zero and negative quantities for returns.",
    {"main.py": "import sys\nfrom inventory import total\n\nprint(total(*map(int, sys.stdin.readline().split())))\n",
     "inventory.py": "def total(quantity, price_cents):\n    return quantity + price_cents\n"},
    (("5 115\n", "575\n"), ("0 799\n", "0\n"), ("-3 225\n", "-675\n")),
    "inventory.py", "def total(quantity, price_cents):\n    return quantity * price_cents\n",
)


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def git(path: Path, *arguments: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "RESURRECTIO fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_NAME": "RESURRECTIO fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *arguments], cwd=path, env=env,
                          check=True, text=True, capture_output=True, timeout=10).stdout.strip()


def prepare(output: Path, run_id: str, port: int, mode: str = "direct",
            engineering: EngineeringFixture = NORMALIZE) -> Path:
    output = output.resolve()
    output.mkdir(mode=0o700)
    repo = output / "repo"
    repo.mkdir(mode=0o700)
    git(repo, "init", "--quiet", "--object-format=sha1", "--template=")
    for filename, body in engineering.files.items():
        (repo / filename).write_text(body, encoding="utf-8")
    git(repo, "add", "--", *engineering.files)
    git(repo, "commit", "--quiet", "-m", "Pinned synthetic baseline")
    commit = git(repo, "rev-parse", "HEAD")
    oracle = output / "oracle.json"
    write_json(oracle, {"version": 1, "entrypoint": "main.py", "cases": [
        {"stdin": stdin, "stdout": stdout} for stdin, stdout in engineering.cases]})
    oracle.chmod(0o400)
    manifest = output / "task.json"
    write_json(manifest, {"version": 1, "id": run_id, "repository": str(repo), "commit": commit,
                          "objective": engineering.objective, "read_paths": sorted(engineering.files),
                          "write_paths": [engineering.edit], "allow_cloud_source": True,
                          "oracle": {"path": str(oracle),
                                     "sha256": hashlib.sha256(oracle.read_bytes()).hexdigest()},
                          "mode": mode, "port": port})
    manifest.chmod(0o400)
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new local fixture directory")
    parser.add_argument("--id", default="synthetic-smoke-1")
    parser.add_argument("--port", type=int, default=11434)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        print(prepare(args.output, args.id, args.port))
    except (OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"fixture creation failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

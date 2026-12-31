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


NORMALIZE = EngineeringFixture(
    "Update main.py to read one line on stdin, strip surrounding whitespace, "
    "convert the line to uppercase and print it with the prefix RESURRECTIO "
    "and a single separating space. Keep the trailing newline and use no dependencies.",
    {"main.py": 'import sys\n\nprint("UNQUALIFIED")\n'},
    (("flash\n", "RESURRECTIO FLASH\n"), ("  R420 ok  \n", "RESURRECTIO R420 OK\n"),
     ("a-z\n", "RESURRECTIO A-Z\n")),
    "main.py",
)
INVENTORY = EngineeringFixture(
    "Fix inventory.py to calculate a line total as quantity multiplied by unit price in cents. "
    "Keep the existing CLI and support zero and negative quantities for returns.",
    {"main.py": "import sys\nfrom inventory import total\n\nprint(total(*map(int, sys.stdin.readline().split())))\n",
     "inventory.py": "def total(quantity, price_cents):\n    return quantity + price_cents\n"},
    (("5 115\n", "575\n"), ("0 799\n", "0\n"), ("-3 225\n", "-675\n")),
    "inventory.py",
)
NORMALIZE_SOLUTION = 'import sys\n\nprint("RESURRECTIO " + sys.stdin.readline().strip().upper())\n'
INVENTORY_SOLUTION = "def total(quantity, price_cents):\n    return quantity * price_cents\n"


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
        (repo / filename).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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


PROJECT_TEST = (
    "import io\nimport runpy\nimport sys\nimport unittest\nfrom contextlib import redirect_stdout\n\n\n"
    "class MainTest(unittest.TestCase):\n"
    "    def test_prefix(self):\n"
    "        stdin, sys.stdin = sys.stdin, io.StringIO('flash\\n')\n"
    "        try:\n"
    "            with redirect_stdout(io.StringIO()) as out:\n"
    "                runpy.run_path('main.py', run_name='__main__')\n"
    "        finally:\n"
    "            sys.stdin = stdin\n"
    "        self.assertEqual(out.getvalue(), 'RESURRECTIO FLASH\\n')\n"
)


def prepare_joined(output: Path, run_id: str, port: int) -> Path:
    """The one-run packet's task: NORMALIZE as a graph node with a Furnace job, plus the
    project's own unittest for that job. The pinned external oracle stays outside the commit."""
    task = EngineeringFixture(NORMALIZE.objective,
                              {**NORMALIZE.files, "tests/test_main.py": PROJECT_TEST},
                              NORMALIZE.cases, NORMALIZE.edit)
    manifest = prepare(output, run_id, port, "master", task)
    data = json.loads(manifest.read_bytes())
    data["read_paths"] = [NORMALIZE.edit]  # the node never reads the project's tests
    data["graph"] = [{"id": "normalize", "after": [], "objective": NORMALIZE.objective,
                      "write_paths": [NORMALIZE.edit], "oracle": data["oracle"],
                      "furnace": "python-tests"}]
    manifest.chmod(0o600)
    write_json(manifest, data)
    manifest.chmod(0o400)
    return manifest


def prepare_furnace(output: Path) -> dict:
    repo = output.resolve()
    repo.mkdir(mode=0o700)
    git(repo, "init", "--quiet", "--object-format=sha1", "--template=")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_inventory.py").write_text(
        "import unittest\nfrom inventory import total\n\n"
        "class InventoryTest(unittest.TestCase):\n"
        "    def test_purchase_and_return(self):\n"
        "        self.assertEqual(total(5, 115), 575)\n"
        "        self.assertEqual(total(-3, 225), -675)\n", encoding="utf-8")
    source = repo / "inventory.py"
    source.write_text(INVENTORY.files["inventory.py"], encoding="utf-8")
    git(repo, "add", "--", "inventory.py", "tests/test_inventory.py")
    git(repo, "commit", "--quiet", "-m", "Synthetic Furnace red control")
    red = git(repo, "rev-parse", "HEAD")
    source.write_text(INVENTORY_SOLUTION, encoding="utf-8")
    git(repo, "commit", "--quiet", "-m", "Synthetic Furnace passing fixture", "--", "inventory.py")
    return {"repo": str(repo), "passing_commit": git(repo, "rev-parse", "HEAD"), "failing_commit": red}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new local fixture directory")
    parser.add_argument("--id", default="synthetic-smoke-1")
    parser.add_argument("--port", type=int, default=11434)
    parser.add_argument("--furnace", action="store_true", help="create only committed catalog fixtures")
    parser.add_argument("--joined", action="store_true", help="create the joined graph and Furnace task")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        if args.furnace:
            print(json.dumps(prepare_furnace(args.output), sort_keys=True))
        elif args.joined:
            print(prepare_joined(args.output, args.id, args.port))
        else:
            print(prepare(args.output, args.id, args.port))
    except (OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"fixture creation failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

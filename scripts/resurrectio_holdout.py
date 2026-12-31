#!/usr/bin/env python3
"""Prepare offline synthetic holdout tasks with separate seed-derived oracles."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
from pathlib import Path

from scripts.resurrectio_fixture import EngineeringFixture, prepare, write_json


def reservations(rng: random.Random) -> EngineeringFixture:
    examples = [(0, (3, -1)), (8, ()), (11, (24, -2)), (6, (2, -9))]
    examples.extend((capacity, tuple(rng.randint(-20, 40) for _ in range(4)))
                    for capacity in (23, 37, 53))
    return EngineeringFixture(
        "Fix reservations.available(capacity, changes). Positive changes reserve units, negative "
        "changes release units. Return the remaining capacity after all changes, constrained to "
        "zero through the original capacity. Keep main.py CLI compatibility.",
        {"main.py": "import sys\nfrom reservations import available\n\n"
                    "capacity, *changes = map(int, sys.stdin.readline().split())\n"
                    "print(available(capacity, changes))\n",
         "reservations.py": "def available(capacity, changes):\n    return capacity - len(changes)\n"},
        tuple((" ".join(map(str, (capacity, *changes))) + "\n",
               f"{min(capacity, max(0, capacity - sum(changes)))}\n")
              for capacity, changes in examples),
        "reservations.py",
    )


def work_queue(rng: random.Random) -> EngineeringFixture:
    examples = [[("c", 1), ("b", 1), ("a", 2)], [], [("only", -5)]]
    for size in (4, 5, 6, 7):
        labels = rng.sample("abcdefghijklmnopqrstuvwxyz", size)
        examples.append([(label, rng.randint(-2, 2)) for label in labels])
    return EngineeringFixture(
        "Fix work_queue.ordered(entries). Return item names by descending numeric priority, "
        "keeping input order for equal priorities. Accept negative priorities and an empty list. "
        "Keep main.py CLI compatibility.",
        {"main.py": "import sys\nfrom work_queue import ordered\n\n"
                    "parts = (item.split(':') for item in sys.stdin.readline().split())\n"
                    "print(' '.join(ordered([(name, int(priority)) for name, priority in parts])))\n",
         "work_queue.py": "def ordered(entries):\n    return sorted(name for name, _ in entries)\n"},
        tuple((" ".join(f"{label}:{priority}" for label, priority in entries) + "\n",
               " ".join(label for label, _ in sorted(entries, key=lambda entry: -entry[1])) + "\n")
              for entries in examples),
        "work_queue.py",
    )


def prepare_pack(output: Path, seed: bytes) -> Path:
    if len(seed) != 32:
        raise ValueError("seed file must contain exactly 32 bytes")
    rng = random.Random(int.from_bytes(seed, byteorder="big"))
    output = output.resolve()
    output.mkdir(mode=0o700)
    tasks = []
    for label, engineering in (("reservation-balance", reservations(rng)),
                               ("work-queue-order", work_queue(rng))):
        path = prepare(output / label, f"holdout-{label}", 11434, engineering=engineering)
        raw = path.read_bytes()
        manifest = json.loads(raw)
        tasks.append({"id": manifest["id"], "manifest": str(path.relative_to(output)),
                      "manifest_sha256": hashlib.sha256(raw).hexdigest(),
                      "commit": manifest["commit"], "oracle_sha256": manifest["oracle"]["sha256"]})
    index = output / "index.json"
    write_json(index, {"version": 1, "corpus": "resurrectio-synthetic-holdout-v1", "tasks": tasks})
    index.chmod(0o400)
    return index


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed-file", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="new private holdout directory")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        with args.seed_file.open("rb") as file:
            seed = file.read(33)
        print(prepare_pack(args.output.resolve(), seed))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"holdout preparation failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

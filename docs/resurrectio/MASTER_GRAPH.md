# Operator-defined master graph

Set the task manifest's `mode` to `master` and add a `graph` array with one to three nodes. The task's `read_paths`, `write_paths`, and overall oracle still apply. Each node has a fixed objective and its own pinned `python-stdio-v1` oracle outside the source and runtime workspaces. This excerpt grants `parser.py` to one node and `report.py` to the next. Use actual absolute oracle paths and their SHA-256 digests.

```json
{
  "mode": "master",
  "read_paths": ["parser.py", "report.py"],
  "write_paths": ["parser.py", "report.py"],
  "graph": [
    {
      "id": "parser",
      "after": [],
      "objective": "Implement validated parsing in parser.py.",
      "write_paths": ["parser.py"],
      "oracle": {"path": "/operator/oracles/parser.json", "sha256": "<sha256>"}
    },
    {
      "id": "report",
      "after": ["parser"],
      "objective": "Update report.py to consume the verified parser interface.",
      "write_paths": ["report.py"],
      "oracle": {"path": "/operator/oracles/report.json", "sha256": "<sha256>"}
    }
  ]
}
```

Node writes partition the task's write grants. One session produces a candidate in each isolated node workspace. The session can read approved shared files, its own readable files and approved files from verified dependencies. The node oracle must be red after dependency changes and green after the node's edits. The journal blocks descendants of a failed node and records which dependency stopped them. A node whose changes have been checkpointed is revalidated on resume.

The joined tree must pass the overall oracle and every node oracle. Inspect `receipt.json` for candidate and joined-tree results and `artifact.diff` for the reviewed changes. The runtime leaves the source checkout untouched and produces the review receipt only when all gates pass.

The offline checks run with a loopback model fixture and the kernel verifier. They cover read/write projection, scope and dependency refusal, no-op and green-baseline controls, restart after session completion, and separately green siblings whose interaction fails on the joined tree.

```sh
python -m unittest discover -s tests -p test_resurrectio_graph.py -v
```

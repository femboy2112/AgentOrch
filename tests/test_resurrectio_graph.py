"""Dependency and final-tree gates for the bounded graph runtime."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_resurrectio_runtime import Daemon, write

from agy_orchestrator.resurrectio.graph import parse_graph
from agy_orchestrator.resurrectio.runtime import Run
from agy_orchestrator.resurrectio.spec import Oracle, Refused, Task, digest
from agy_orchestrator.resurrectio.state import Admission, Journal, private_dir
from scripts.resurrectio_fixture import git, write_json

BASE_A = b'VERSION = "A old"\nprint(VERSION)\n'
BASE_B = b'print("B old")\n'
GOOD_A = b'VERSION = "A ready"\nif __name__ == "__main__":\n    print(VERSION)\n'
GOOD_B = b'from a import VERSION\nprint(VERSION + " and B ready")\n'
INDEPENDENT_B = b'print("B ready")\n'


def node(name, after=(), oracle=None):
    return {"id": name, "after": list(after), "objective": f"Fix {name}",
            "write_paths": [f"{name}.py"], "oracle": oracle or f"{name}.py"}


class ParseGraphTests(unittest.TestCase):
    def parse(self, rows, reads=("a.py", "b.py", "c.py", "shared.py"), writes=("a.py", "b.py", "c.py")):
        return parse_graph(rows, frozenset(reads), frozenset(writes),
                           lambda entrypoint: Oracle(Path("/operator/oracle.json"), "a" * 64, entrypoint, ()))

    def test_deterministic_order_and_dependency_read_projection(self):
        a, b, c = self.parse([node("c", ("b",)), node("b", ("a",)), node("a")])
        self.assertEqual([a.id, b.id, c.id], ["a", "b", "c"])
        self.assertEqual(a.reads, {"a.py", "shared.py"})
        self.assertEqual(b.reads, {"a.py", "b.py", "shared.py"})
        self.assertEqual(c.reads, {"a.py", "b.py", "c.py", "shared.py"})
        a, b = self.parse([node("a"), node("b", ("a",))], reads=("b.py",), writes=("a.py", "b.py"))
        self.assertEqual(a.reads, set())
        self.assertEqual(b.reads, {"b.py"})

    def test_cycles_overlap_missing_dependencies_and_sibling_oracles_refused(self):
        for rows, message in (
            ([node("a", ("b",)), node("b", ("a",)), node("c")], "dependency cycle"),
            ([node("a"), node("b", ("missing",)), node("c")], "unknown graph dependency"),
            ([node("a"), {**node("b"), "write_paths": ["a.py"]}, node("c")], "disjoint"),
            ([node("a", oracle="b.py"), node("b"), node("c")], "outside the node scope"),
            ([node("a"), node("b")], "cover the task"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(Refused, message):
                self.parse(rows)


class GraphRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = private_dir(self.root / "state")
        self.admission = Admission(self.root / "admission")
        self.repo = self.root / "source"
        self.repo.mkdir()
        git(self.repo, "init", "--quiet", "--object-format=sha1", "--template=")
        (self.repo / "a.py").write_bytes(BASE_A)
        (self.repo / "b.py").write_bytes(BASE_B)
        git(self.repo, "add", "a.py", "b.py")
        git(self.repo, "commit", "-qm", "Synthetic graph baseline")

    def oracle(self, name, entrypoint, expected):
        path = self.root / name
        write_json(path, {"version": 1, "entrypoint": entrypoint, "cases": [
            {"stdin": word, "stdout": expected + "\n"} for word in ("first\n", "second\n")
        ]})
        return {"path": str(path), "sha256": digest(path.read_bytes())}

    def manifest(self, server, *, dependent=True, baseline_green=False):
        a_oracle = self.oracle("oracle-a.json", "a.py", "A old" if baseline_green else "A ready")
        b_oracle = self.oracle("oracle-b.json", "b.py", "A ready and B ready" if dependent else "B ready")
        return json.dumps({"version": 1, "id": "graph-test", "repository": str(self.repo),
                           "commit": git(self.repo, "rev-parse", "HEAD"), "objective": "Finish the reviewed graph",
                           "read_paths": ["a.py", "b.py"], "write_paths": ["a.py", "b.py"],
                           "allow_cloud_source": True, "oracle": b_oracle, "mode": "master",
                           "port": server.server.server_port, "graph": [
                               node("b", ("a",) if dependent else (), b_oracle), node("a", oracle=a_oracle)
                           ]}).encode()

    def execute(self, raw):
        with Journal(self.state, "graph-test", create=True) as journal:
            outcome = Run(journal, self.admission, lambda: False).execute(raw)
            return outcome, journal.inspect(events=True)

    def test_nodes_have_isolated_paths_and_joined_tree_gets_independent_checks(self):
        forbidden = write(GOOD_B, BASE_B, "b.py")
        with Daemon([[forbidden, write(GOOD_A, BASE_A, "a.py")], None,
                     [write(GOOD_B, BASE_B, "b.py")], None]) as daemon:
            manifest = self.manifest(daemon)
            expected = Task.parse(manifest)
            result, journal = self.execute(manifest)
        self.assertEqual([entry.id for entry in expected.graph], ["a", "b"])
        self.assertEqual(result["status"], "review_required", result)
        run = self.state / "graph-test"
        self.assertEqual((run / "artifact/a.py").read_bytes(), GOOD_A)
        self.assertEqual((run / "artifact/b.py").read_bytes(), GOOD_B)
        self.assertFalse((run / "graph-node-a/b.py").exists())
        self.assertEqual((run / "graph-baseline-b/a.py").read_bytes(), GOOD_A)
        self.assertEqual((self.repo / "a.py").read_bytes(), BASE_A)
        replies = [msg for msg in daemon.requests[1]["messages"] if msg["role"] == "tool"]
        self.assertEqual([json.loads(msg["content"])["ok"] for msg in replies], [False, True])
        final = [event["detail"] for event in journal["events"] if event["kind"] == "verification"
                 and event["detail"]["tree_sha256"] == result["artifact"]["tree_sha256"]]
        self.assertEqual({receipt["oracle_sha256"] for receipt in final},
                         {expected.oracle.sha256, *(entry.oracle.sha256 for entry in expected.graph)})

    def test_no_change_blocks_dependent_node_and_cannot_promote(self):
        with Daemon([None]) as daemon:
            result, journal = self.execute(self.manifest(daemon))
        self.assertEqual(result["status"], "failed", result)
        self.assertIsNone(result["artifact"])
        self.assertEqual(len(daemon.requests), 1)
        evidence = [event["detail"] for event in journal["events"] if event["kind"] == "graph_node"]
        self.assertEqual([(e["node"], e["status"]) for e in evidence], [("a", "failed"), ("b", "blocked")])

    def test_green_node_baseline_refuses_all_inference_in_the_dependent_chain(self):
        with Daemon([]) as daemon:
            result, journal = self.execute(self.manifest(daemon, baseline_green=True))
        self.assertEqual(result["status"], "failed", result)
        self.assertEqual(daemon.routes, [])
        evidence = [event["detail"] for event in journal["events"] if event["kind"] == "graph_node"]
        self.assertEqual(evidence[0]["error"], "node_oracle_green_on_baseline")

    def test_joined_tree_rejects_an_independently_green_sibling_interaction(self):
        interaction = (b'from pathlib import Path\n'
                       b'print("broken" if Path(__file__).with_name("b.py").exists() else "A ready")\n')
        with Daemon([[write(interaction, BASE_A, "a.py")], None,
                     [write(INDEPENDENT_B, BASE_B, "b.py")], None]) as daemon:
            result, journal = self.execute(self.manifest(daemon, dependent=False))
        self.assertEqual(result["status"], "failed", result)
        self.assertIsNone(result["artifact"])
        nodes = [event["detail"] for event in journal["events"] if event["kind"] == "graph_node"]
        self.assertEqual([entry["green"] for entry in nodes], [True, True])
        self.assertFalse((self.state / "graph-test/receipt.json").exists())

    def test_durable_session_completion_recovers_without_reissuing_a_worked_node(self):
        class InjectedExit(Exception):
            pass

        original = Run._verify

        def interrupt_after_session(run, name, *args, **kwargs):
            if name == "graph-node-a":
                raise InjectedExit
            return original(run, name, *args, **kwargs)

        with Daemon([[write(GOOD_A, BASE_A, "a.py")], None,
                     [write(GOOD_B, BASE_B, "b.py")], None]) as daemon:
            manifest = self.manifest(daemon)
            with patch.object(Run, "_verify", interrupt_after_session), self.assertRaises(InjectedExit):
                self.execute(manifest)
            self.assertEqual(len(daemon.requests), 2)
            result, journal = self.execute(None)
        self.assertEqual(result["status"], "review_required", result)
        self.assertEqual(len(daemon.requests), 4)
        sessions = [event["detail"]["candidate"] for event in journal["events"] if event["kind"] == "session_started"]
        self.assertEqual(sessions, ["graph-node-a", "graph-node-b"])


if __name__ == "__main__":
    unittest.main()

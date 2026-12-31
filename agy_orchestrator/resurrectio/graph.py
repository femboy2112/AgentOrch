"""Run an operator-defined DAG with one scoped worker session per node."""
from __future__ import annotations

from dataclasses import dataclass, replace

from .joined import PROFILES, run_furnace_node
from .spec import NAME, Oracle, Refused, _paths, tree_digest
from .state import Cancelled, Uncertain

MAX_NODES = 3
NODE_FIELDS = {"id", "after", "objective", "write_paths", "oracle"}


@dataclass(frozen=True)
class Node:
    id: str
    after: tuple[str, ...]
    objective: str
    reads: frozenset[str]
    writes: frozenset[str]
    oracle: Oracle
    furnace: str | None = None  # a catalogued profile: the node's candidate needs a Furnace job


def parse_graph(value, task_reads, task_writes, parse_oracle) -> tuple[Node, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_NODES:
        raise Refused("graph requires one to three nodes")
    pending = {}
    assigned = set()
    for raw in value:
        if not isinstance(raw, dict) or set(raw) - {"furnace"} != NODE_FIELDS:
            raise Refused("invalid graph node fields")
        name, after, objective = raw["id"], raw["after"], raw["objective"]
        if not isinstance(name, str) or not NAME.fullmatch(name) or name in pending:
            raise Refused("invalid or duplicate graph node ID")
        if (not isinstance(after, list) or len(after) >= MAX_NODES
                or any(not isinstance(dep, str) or not NAME.fullmatch(dep) for dep in after)
                or name in after or len(after) != len(set(after))):
            raise Refused("invalid graph dependencies")
        if not isinstance(objective, str) or not objective.strip() or len(objective.encode()) > 4096:
            raise Refused("missing or oversized graph objective")
        profile = raw.get("furnace")
        if "furnace" in raw and (not isinstance(profile, str) or profile not in PROFILES):
            raise Refused("graph node names a Furnace profile outside the catalogue")
        writes = _paths(raw["write_paths"])
        if not writes <= task_writes or assigned & writes:
            raise Refused("graph writes must be disjoint and inside the task grant")
        pending[name] = (tuple(sorted(after)), objective, writes, raw["oracle"], profile)
        assigned.update(writes)
    if assigned != task_writes:
        raise Refused("graph nodes must cover the task write grant")
    if any(dep not in pending for after, *_ in pending.values() for dep in after):
        raise Refused("unknown graph dependency")

    ordered = []
    dependency_writes = {}
    while pending:
        ready = [name for name, (after, *_) in pending.items() if all(dep in dependency_writes for dep in after)]
        if not ready:
            raise Refused("graph has a dependency cycle")
        for name in sorted(ready):
            after, objective, writes, raw_oracle, profile = pending.pop(name)
            inherited = frozenset(path for dep in after for path in dependency_writes[dep])
            reads = (task_reads - task_writes) | (task_reads & (inherited | writes))
            oracle = parse_oracle(raw_oracle)
            if oracle.entrypoint not in reads | writes:
                raise Refused("graph oracle entrypoint is outside the node scope")
            ordered.append(Node(name, after, objective, reads, writes, oracle, profile))
            dependency_writes[name] = inherited | writes
    return tuple(ordered)


def _run_node(run, task, node, merged, sandbox, deadline):
    from .runtime import Router, inspect_tree, snapshot

    scope = replace(task, reads=node.reads, writes=node.writes, oracle=node.oracle)
    # Unrelated siblings have no paths in this scope, so their bytes cannot enter the node.
    initial = {path: merged[path] for path in scope.paths if path in merged}
    baseline_name = f"graph-baseline-{node.id}"
    if not (run.root / baseline_name).exists():
        snapshot(run.root, baseline_name, initial, scope.paths)
    if inspect_tree(run.root / baseline_name, scope.paths) != initial:
        raise Uncertain("graph baseline differs from pinned source and dependencies")
    baseline = run._verify(baseline_name, scope, sandbox, deadline, checkpoint=baseline_name)
    if baseline["green"]:
        return {**baseline, "baseline_green": True, "status": "failed", "green": False,
                "error": "node_oracle_green_on_baseline"}, {}
    if node.furnace is not None:
        return run_furnace_node(run, task, scope, node, merged, initial, sandbox, deadline, baseline)

    name = f"graph-node-{node.id}"
    if not (run.root / name).exists():
        snapshot(run.root, name, initial, scope.paths)
    worked = f"graph-worked-{node.id}"
    if not run.journal.get(worked):
        Router(run.journal, scope, name, 0).recover()
        run._validate_candidate(scope, name, initial)
        run._session(scope, name, deadline, objective=node.objective, completion_checkpoint=worked,
                     recovery=(initial, sandbox, f"graph-verified-{node.id}"))
    actual = run._validate_candidate(scope, name, initial)
    changed = sorted(path for path in scope.paths if actual.get(path) != initial.get(path))
    if not set(changed) <= node.writes or any(path not in actual for path in changed):
        raise Uncertain("graph node produced an effect outside its write grant")
    if changed:
        verdict = run._verify(name, scope, sandbox, deadline, checkpoint=f"graph-verified-{node.id}")
    else:
        verdict = {"green": False, "tree_sha256": tree_digest(actual), "error": "no_change"}
    status = "verified" if verdict["green"] else "failed"
    receipt = {**verdict, "status": status, "baseline_tree_sha256": baseline["tree_sha256"], "changed": changed}
    return receipt, {path: actual[path] for path in changed} if verdict["green"] else {}


def run_graph(run, task, base, sandbox, deadline):
    merged = dict(base)
    nodes = {}
    for node in task.graph:
        if run.stop():
            raise Cancelled("cancelled before graph node")
        blocked = [dep for dep in node.after if not nodes[dep]["green"]]
        if blocked:
            receipt = {"status": "blocked", "green": False, "blocked_by": blocked}
        else:
            receipt, changes = _run_node(run, task, node, merged, sandbox, deadline)
            if receipt is None:  # waiting for the broker; a later resume continues here
                return
            merged.update(changes)
        nodes[node.id] = receipt
        checkpoint = f"graph-result-{node.id}"
        previous = run.journal.get(checkpoint)
        if previous is not None and previous != receipt:
            raise Uncertain("graph result changed after checkpoint")
        if previous is None:
            run.journal.record("graph_node", {"node": node.id, **receipt}, **{checkpoint: receipt})
    if any(not receipt["green"] for receipt in nodes.values()):
        run.journal.status("failed", error="graph_node_not_independently_verified")
        return
    run._promote_graph(task, base, merged, sandbox, deadline, nodes=nodes)

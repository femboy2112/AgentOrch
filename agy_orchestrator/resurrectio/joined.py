"""A graph node that needs a Furnace job: its typed proposal, the exact commit and the acceptance.

The node writes a proposal into the run journal and stops. The broker (broker.py) checks it against
an operator grant, sends it once and writes a settlement. The node then decides from the checked
receipt and its pinned oracle. Nothing here contacts anything."""
from __future__ import annotations

import tempfile
from pathlib import Path

from agy_orchestrator.core.agents.ollama_worker import MAX_FILE
from agy_orchestrator.execution import furnace

from .spec import MAX_SOURCE_BYTES, Refused, source_files, tree_digest
from .state import Cancelled, Uncertain

# The whole catalogue a node may name. The operator's manifest picks one; a model picks none.
PROFILES = {
    "python-tests": {"recipe": "python-unittest", "params": {"testdir": "tests"},
                     "wall_seconds": 60, "required_outputs": []},
}
MAX_ATTEMPTS = 2  # one repair after a rejection
WAITING = "waiting_for_broker"
PENDING = "furnace_pending"
PROPOSAL = "furnace-proposal-{}-{}"
INTENT = "furnace-intent-{}-{}"
SETTLED = "furnace-settled-{}-{}"
PROPOSAL_FIELDS = {"schema", "kind", "run", "node", "attempt", "profile", "base_commit",
                   "tree_sha256", "files"}
JUDGED = ("collected_review_required", "task_failed")


def proposal(task, node, attempt: int, base: dict[str, bytes], tree: dict[str, bytes]) -> dict:
    return {"schema": 1, "kind": "furnace-proposal", "run": task.id, "node": node.id,
            "attempt": attempt, "profile": node.furnace, "base_commit": task.commit,
            "tree_sha256": tree_digest(tree),
            "files": {path: tree[path].decode() for path in sorted(tree) if base.get(path) != tree[path]}}


def checked_tree(task, node, record, base: dict[str, bytes]) -> dict[str, bytes]:
    """The scoped tree a proposal asks to send, only if it stays inside the manifest's grant."""
    if (not isinstance(record, dict) or set(record) != PROPOSAL_FIELDS
            or record["schema"] != 1 or record["kind"] != "furnace-proposal"
            or record["run"] != task.id or record["node"] != node.id
            or record["profile"] != node.furnace or record["profile"] not in PROFILES
            or type(record["attempt"]) is not int or not 1 <= record["attempt"] <= MAX_ATTEMPTS
            or record["base_commit"] != task.commit or not isinstance(record["files"], dict)
            or not set(record["files"]) <= task.writes
            or not all(isinstance(text, str) for text in record["files"].values())):
        raise Refused("furnace proposal is outside the task's grant")
    tree = {**base, **{path: text.encode() for path, text in record["files"].items()}}
    if (any(len(raw) > MAX_FILE for raw in tree.values())
            or sum(map(len, tree.values())) > MAX_SOURCE_BYTES
            or tree_digest(tree) != record["tree_sha256"]):
        raise Refused("furnace proposal does not match its own tree digest")
    return tree


def candidate_commit(into: Path, repository: Path, base: str, files: dict[str, bytes]) -> str:
    """The pinned base commit with these files, in a new private repository. The same inputs
    give the same commit ID, so the broker and the graph each derive it for themselves."""
    into.mkdir(mode=0o700)
    git = furnace.git
    git(into, "init", "--quiet", "--object-format=sha1", "--template=")
    git(into, "-c", "protocol.file.allow=always", "fetch", "--no-tags", "--depth=1", str(repository), base)
    git(into, "read-tree", base)
    scratch = into / ".git" / "candidate-object"

    def store(raw: bytes, kind: str) -> str:
        scratch.write_bytes(raw)
        return git(into, "hash-object", "-t", kind, "-w", "--no-filters", str(scratch)).decode().strip()

    for path, raw in sorted(files.items()):
        listed = git(into, "ls-tree", "-z", base, "--", path)
        mode = listed.split(b" ", 1)[0].decode() if listed else "100644"
        git(into, "update-index", "--add", "--cacheinfo", f"{mode},{store(raw, 'blob')},{path}")
    tree = git(into, "write-tree").decode().strip()
    who = "AgentOrch candidate <candidate@agentorch.invalid> 1767225600 +0000"
    commit = store(f"tree {tree}\nparent {base}\nauthor {who}\ncommitter {who}\n\ncandidate\n".encode(), "commit")
    scratch.unlink()
    git(into, "update-ref", "refs/heads/candidate", commit)
    return commit


def derived_commit(task, record) -> str:
    """Recompute the commit a proposal stands for, without trusting anything the broker kept."""
    files = {path: text.encode() for path, text in record["files"].items()}
    try:
        with tempfile.TemporaryDirectory(prefix="agentorch-commit-") as scratch:
            return candidate_commit(Path(scratch) / "repo", task.repository, task.commit, files)
    except (furnace.FurnaceError, OSError) as exc:
        raise Refused("unable to rebuild the candidate commit") from exc


def check_receipt(node, settlement: dict, commit: str) -> None:
    """The collected receipt must be for this commit and profile, and unchanged since it was settled."""
    try:
        op = furnace.Operation.load(settlement["operation"])
        profile = PROFILES[node.furnace]
        record = furnace.decode(furnace.file_bytes(op.state_dir / f"{op.job_id}.json", furnace.MAX_JSON))
        if (op.commit != commit or op.job_id != settlement["operation_id"]
                or op.recipe != profile["recipe"] or dict(op.params) != profile["params"]
                or record["intent_sha256"] != op.intent() or record["source"]["commit"] != commit):
            raise Uncertain("furnace operation does not match the proposed candidate")
        status, digest = furnace.verify_result(op, record, op.state_dir / "results" / op.job_id)
    except (furnace.FurnaceError, OSError, KeyError, TypeError, ValueError) as exc:
        raise Uncertain("furnace receipt could not be verified") from exc
    if status != settlement["status"] or digest != settlement["receipt_sha256"]:
        raise Uncertain("furnace receipt changed after it was settled")


def _judge(run, task, node, scope, record, settlement, tree, sandbox, deadline) -> tuple[dict, bool]:
    """Accept or reject one settled attempt. The second value says whether a repair may follow."""
    from .runtime import inspect_tree, snapshot

    commit = derived_commit(task, record)
    if settlement.get("commit") != commit:
        raise Uncertain("furnace settlement names another commit")
    status, receipt_sha256 = settlement["status"], settlement.get("receipt_sha256")
    job = {"attempt": record["attempt"], "operation_id": settlement.get("operation_id"), "commit": commit,
           "job_status": status, "reason": settlement.get("reason"), "receipt_sha256": receipt_sha256}
    projected = {path: tree[path] for path in scope.paths if path in tree}
    rejected = {"green": False, "tree_sha256": tree_digest(projected), "furnace": job}
    if status not in JUDGED or receipt_sha256 is None:
        # Cancelled, refused, interrupted or an unusable result says nothing about the candidate.
        return {**rejected, "error": "furnace_job_not_usable"}, False
    check_receipt(node, settlement, commit)
    if status == "task_failed":
        return {**rejected, "error": "furnace_job_failed"}, True
    name = f"graph-accept-{node.id}-{record['attempt']}"
    if not (run.root / name).exists():
        snapshot(run.root, name, projected, scope.paths)
    if inspect_tree(run.root / name, scope.paths) != projected:
        raise Uncertain("acceptance snapshot differs from the proposed candidate")
    verdict = run._verify(name, scope, sandbox, deadline,
                          checkpoint=f"furnace-accept-{node.id}-{record['attempt']}")
    error = {} if verdict["green"] else {"error": "oracle_rejected"}
    return {**verdict, **error, "furnace": job}, True


def run_furnace_node(run, task, scope, node, merged, initial, sandbox, deadline, baseline):
    """Returns (receipt, changes), or (None, {}) while the broker has not settled the job."""
    from .runtime import Router

    base = source_files(task, deadline=deadline, cancel=run.stop)
    name = f"graph-node-{node.id}"
    previous = initial
    for attempt in range(1, MAX_ATTEMPTS + 1):
        key = PROPOSAL.format(node.id, attempt)
        record = run.journal.get(key)
        if record is None:
            suffix = "" if attempt == 1 else f":{attempt}"  # no node ID holds a colon
            worked = f"graph-worked-{node.id}{suffix}"
            if not run.journal.get(worked):
                Router(run.journal, scope, name, 0).recover()
                run._validate_candidate(scope, name, initial)
                run._session(scope, name, deadline, repair=attempt > 1, objective=node.objective,
                             completion_checkpoint=worked,
                             recovery=(initial, sandbox, f"graph-verified-{node.id}{suffix}"))
            actual = run._validate_candidate(scope, name, initial)
            changed = sorted(path for path in scope.paths if actual.get(path) != initial.get(path))
            if not set(changed) <= node.writes or any(path not in actual for path in changed):
                raise Uncertain("graph node produced an effect outside its write grant")
            if actual == previous:  # nothing new to send
                return {"status": "failed", "green": False, "error": "no_change", "changed": changed,
                        "tree_sha256": tree_digest(actual),
                        "baseline_tree_sha256": baseline["tree_sha256"]}, {}
            record = proposal(task, node, attempt, base, {**merged, **actual})
            run.journal.record("furnace_proposal",
                               {"node": node.id, "attempt": attempt, "profile": node.furnace,
                                "tree_sha256": record["tree_sha256"]},
                               **{key: record, PENDING: {"node": node.id, "attempt": attempt}})
        tree = checked_tree(task, node, record, base)
        if any(tree.get(path) != merged.get(path) for path in task.paths - node.writes):
            raise Uncertain("furnace proposal was made over another dependency state")
        previous = {path: tree[path] for path in scope.paths if path in tree}
        settlement = run.journal.get(SETTLED.format(node.id, attempt))
        if settlement is None:
            if run.stop():  # said after the model's last answer: waiting would lead to a send
                raise Cancelled("cancelled before waiting for the broker")
            run.journal.status(WAITING, node=node.id, attempt=attempt, profile=node.furnace)
            return None, {}
        verdict, repairable = _judge(run, task, node, scope, record, settlement, tree, sandbox, deadline)
        changed = sorted(path for path in scope.paths if previous.get(path) != initial.get(path))
        receipt = {**verdict, "status": "verified" if verdict["green"] else "failed",
                   "baseline_tree_sha256": baseline["tree_sha256"], "changed": changed}
        if verdict["green"]:
            return receipt, {path: previous[path] for path in changed}
        if not repairable:
            break
        if attempt < MAX_ATTEMPTS:
            run.journal.record("furnace_repair", {"node": node.id, "attempt": attempt,
                                                  "error": verdict["error"]})
    return receipt, {}

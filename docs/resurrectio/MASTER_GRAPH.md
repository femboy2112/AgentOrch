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

## A node that needs a Furnace job

Add `"furnace": "python-tests"` to a node. That is the whole catalogue: the `python-unittest` recipe over
`tests/`, 60 s. The manifest names the profile. The model has no tool for it and is told nothing about it.

The node works as above, then writes a proposal (profile and changed files) into the run journal and the run
stops at `waiting_for_broker`. The broker is a separate operator command against a private grant:

```sh
python -m harness resurrectio --state-dir "$STATE" broker step --grant "$GRANT" RUN_ID
python -m harness resurrectio --state-dir "$STATE" broker cancel --grant "$GRANT" RUN_ID
python -m harness resurrectio --state-dir "$STATE" broker revoke --grant "$GRANT"
python -m harness resurrectio --state-dir "$STATE" resume RUN_ID
```

The grant is a 0600 JSON file of the operator's with `schema`, `grant_id`, `principal` (the local account
name), `campaign`, `furnace_principal`, `client_checkout`, `state_dir`, `repository`, `commit` (the pinned
base), `profile`, `count` and `expires_at`; the [run packet](JOINED_RUN_PACKET.md) says what one holds.

One `step` does one thing and exits: it sends the pending proposal through the
[bound handoff](FURNACE_ADAPTER.md), or reads back the job it already sent. The sent commit is the pinned base
with the proposal's files; the broker builds it and the graph rebuilds it, so neither takes the other's word.
The intent is in the journal before anything is prepared, and in the adapter's record before anything is sent.
A crash leaves one of those, and a later `step` reads back and never sends again. One gap stays for the
operator: a death between the adapter's record and the send leaves `unknown_effect` (`NO_RECORD`) for good.

A kill (`SIGTERM`) or a closed terminal takes the send client down with the broker, so it cannot place the job
afterwards. `SIGKILL` cannot be caught: after one, see that no send client is still running before a `cancel`.
A failed job whose receipt did not come down stays `waiting`, and the next `step` asks for it again. If it
never comes, `cancel RUN_ID` (not the broker's) ends the run.

The grant's `state_dir` is what remembers sends, counts and revocations. Before a send, `step` looks there for every
operation this run has recorded under this grant, of any node or attempt. If one is missing (a disk not mounted, a
folder emptied, moved or restored from an old copy), it stops with an error and sends nothing. `cancel`, and a `step`
that reads back, do the same for the operation in hand and settle nothing. Put the folder back and run the step again.

The journal knows operations and nothing else. So these are **not** recovered from a lost folder, and nothing warns:

- a revocation made while this run had recorded no operation under the grant, or after the copy that was restored.
  Revoke again once the folder is back;
- what another run sent under the same grant. Its count starts again. Give each run its own grant ID.

If the R420 restarted after the job ended and before its result was collected, the job settles as `interrupted`.
That says nothing about the candidate.

A new send happens only while the run is `waiting_for_broker`. Revocation, expiry, a cancelled run and a
passed run deadline each stop it. None stops reading back a job
already sent. A revocation that arrives after the client has answered `ready` may miss that send: cancel it.

On `resume` the graph checks the collected receipt against the commit it rebuilt and runs the node's oracle on
those bytes. A job that succeeded is not accepted unless the oracle is green. A rejection gets one repair
session and a new proposal, which needs another count in the grant. A cancelled, refused or unusable job, and
one that the guard, its memory limit or its wall limit ended, fails the node with no repair. The run's 600 s
deadline covers the broker and the job too.

The handoff records that NAS custody is required. Nothing in this path checks it: `review_required` means
reviewed by nobody yet.

The adopted client pin has the admission cutoff, so a bound send is no longer refused for want of one. A client without
it still is (`reviewed_admission_cutoff_required`). The joined path has run on fixtures only, the client and server of
that commit over their fake pipes included.

The offline checks run with a loopback model fixture and the kernel verifier. They cover read/write projection, scope and dependency refusal, no-op and green-baseline controls, restart after session completion, and separately green siblings whose interaction fails on the joined tree.

```sh
python -m unittest discover -s tests -p test_resurrectio_graph.py -v
python -m unittest discover -s tests -p test_resurrectio_joined.py -v
```

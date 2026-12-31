# Furnace adapter qualification

The operator CLI uses the scoped catalog in ToadstoolOS `ef6c3395c725ed146de6e5d46144a1dfeabd8288`. `git ls-remote --symref origin HEAD` reported that commit as `main` and the selected checkout matched. The catalog digest is `a863e1d007cdec28e7e5bc87f3afa6663cfd5de4bd99570a3821a7f1886e6f42`. The client came from blob `4c5cf53ea91d02d8fdcf7019b3153d1d8b9477f6`. [Furnace agent guide](https://github.com/femboy2112/ToadstoolOS/blob/ef6c3395c725ed146de6e5d46144a1dfeabd8288/docs/FURNACE-AGENTS.md) · [Client source](https://github.com/femboy2112/ToadstoolOS/blob/ef6c3395c725ed146de6e5d46144a1dfeabd8288/scripts/mycelium/toad-remote) · [Catalog](https://github.com/femboy2112/ToadstoolOS/blob/ef6c3395c725ed146de6e5d46144a1dfeabd8288/scripts/mycelium/job_catalog.py)

## Approved synthetic job

On the enrolled laptop, keep the reviewed ToadstoolOS checkout, approved fixture repository and private persistent state directory separate. The adapter asks `toad-remote` to use the standard scoped key and pinned-hosts files. Confirm physical qualification and enrollment with the operator first. Use a synthetic fixture commit containing a passing `unittest` case. Write an operator-owned JSON file and replace the example paths, full commit and job ID. Generate a new ID for each separately approved operation with `python -c 'import secrets; print(secrets.token_hex(16))'`.

```json
{
  "schema": 1,
  "client_checkout": "/absolute/path/to/reviewed-toadstool-checkout",
  "state_dir": "/absolute/path/to/private-persistent-state",
  "repo": "/absolute/path/to/approved-fixture-repo",
  "commit": "0123456789abcdef0123456789abcdef01234567",
  "job_id": "0123456789abcdef0123456789abcdef",
  "recipe": "python-unittest",
  "params": {"testdir": "tests"},
  "wall_seconds": 60,
  "required_outputs": []
}
```

Run from the AgentOrch checkout after approval and when the laptop can reach the R420.

```sh
python -m agy_orchestrator.execution.furnace operation.json preflight
python -m agy_orchestrator.execution.furnace operation.json submit
python -m agy_orchestrator.execution.furnace operation.json status
python -m agy_orchestrator.execution.furnace operation.json collect
```

`preflight` checks `doctor` for the job-only principal, ownership enforcement and pinned catalog, then `ready --for catalog`. The send repeats this check after sealing the local Git commit. The adapter stores a durable send intent before invoking `submit` with the pinned recipe, wall time and exact job ID. After a disconnect or uncertain result, run `status` and `collect` with the same file. `cancel` targets the original ID. `unknown_effect` and `interrupted` require operator reconciliation before any new submission. If readiness fails before the send intent exists, the same operation can be checked again.

The adapter accepts `smoke-c` with `{}` and `required_outputs` containing `build/smoke`. It accepts `cmake-build` with an explicit `target` from the catalog and one or more expected paths under `build/bin`. Each operation pins the source, recipe, parameters, wall time and expected artifacts. `collect` checks the receipt, source/spec/catalog digests, expected outputs and local file bytes. It asks `toad-remote` to keep the R420 copy. Review the local result in `STATE_DIR/results/JOB_ID` and arrange cleanup through the enrolled job-only client after review. Retained results consume the Furnace retention quota.

`collected_review_required` means a checked remote execution receipt exists. Candidate code controls the `python-unittest` output and can alter its own tests. Independent acceptance still requires an operator-pinned oracle on the exact candidate tree and the R03/R04 release gates. The adapter deliberately has no model tool, broker route, profile submission, key provisioning or R420 configuration action.

## Observed evidence

Run from AgentOrch with the selected ToadstoolOS checkout. The optional test uses local pipes.

```sh
AGY_TOADSTOOL_CHECKOUT=/workspace/femboy2112/toadstoolos \
  python -B -m unittest discover -s tests -p test_resurrectio_furnace.py -v
```

14 tests passed in 7.001 s. The optional test used the pinned real `toad-remote` client and real server through ToadstoolOS's fake pipe transport and simulated job principal, guard and systemd. The transport dropped the send reply and the adapter resumed collection by ID. One synthetic job was sent and collected once. The server's spec exactly matched the adapter's locally sealed source digest and parameters. Without `AGY_TOADSTOOL_CHECKOUT`, the 13 adapter tests run and this test is skipped.

From ToadstoolOS, `python -B -m unittest discover -s tests -p test_furnace_spec.py -v` passed 11 tests and `python -B -m unittest discover -s tests -p test_furnace_collect.py -v` passed 8 tests. `/usr/bin/python3 -IB scripts/mycelium/toad-remote {ready,submit,collect} --help` was inspected one verb at a time. The ToadstoolOS worktree stayed clean.

**NOT_RUN** on the physical R420. Job-only enrollment, `doctor`, `ready`, submission, checked collection, cancellation, retention cleanup, kernel isolation, boot interruption and thermal/lease behavior require actual access and operator approval. The fake transport runs a trusted synthetic fixture and does not establish deployed sandbox behavior.

## HEPHAESTUS offline handoff

`agy_orchestrator.execution.furnace_handoff` prepares a version-one descriptor against a controller-owned
`Grant`. Create the adapter `Operation` with `Operation.load` on the operator side. The handoff uses one
stable Furnace ID per principal, campaign, task, node and attempt. The descriptor binds the exact commit,
sealed archive digest, client and catalog identities, recipe, limits, output set, verifier and NAS custody
requirement. The controller supplies its independently authenticated principal and current time outside
the proposal. Prepared records contain opaque IDs and digests. The operator's checkout and state
paths stay on the operator side.

An exact repeat reads back the original prepared record. A conflicting binding for the same attempt
is refused. Malformed, mismatched and expired proposals leave no prepared record. The offline check is
`python3 -B -m unittest discover -s tests -p test_furnace_handoff.py -v`.

The handoff is an inert spool entry. The separate broker calls `submission_binding` following an
independent authorization check and passes the returned pins to the existing operator adapter. A shared
operation lock reserves the ID, checks the reviewed adapter operation against the prepared record, and
refuses overlap with a manual unbound operation. Before launching the client, the adapter checks sealed
archive bytes, the job-only principal and grant expiry. The original intent records the handoff digest.
`recover_binding` loads the original approved descriptor for status or collection after expiry. The adapter
refuses a changed binding and never resends an existing intent.

The pinned client lacks a reviewed admission deadline, so the adapter refuses a bound submit before client contact
or creation of a send intent. The adapter forwards the exact grant expiry to the candidate client's
`submit --admit-before` as UTC when the controller supplies a fixture client that supports it. The
candidate client uses the deadline both before starting the upload and when requesting server-side
admission. A local refusal can establish that this attempt wrote no submit bytes. A separate server
refusal can establish that this attempt saved no job. A disconnect or a response without an authoritative
status leaves the intent unknown. Reconcile the original ID in all three cases.

The proposed ToadstoolOS cutoff source is `c8a53f035002f313c7c054126af1abedf8678dfc`. It is selectable
only by the offline wire test through `AGY_TOADSTOOL_CUTOFF_FIXTURE`. The scoped fixture uses a simulated
job principal and local pipe. It covers expiry separately at the client and server, and one collection
after a lost reply to a timely send. Unbound operator submissions keep the existing client contract.
Live bound use still needs reviewed client and server source, pin reconciliation, and physical scoped
qualification. No model-facing submit route exists. Collection remains `collected_review_required` until
a separate verifier and NAS custody check attach their evidence.

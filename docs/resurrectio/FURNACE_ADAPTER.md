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

`collected_review_required` means a checked remote execution receipt exists. Candidate code controls the `python-unittest` output and can alter its own tests. Independent acceptance still requires an operator-pinned oracle on the exact candidate tree and the R03/R04 release gates. The adapter deliberately has no model tool, profile submission, key provisioning or R420 configuration action. Its command line sends nothing on a model's behalf; a graph node's job goes through the [operator's broker](MASTER_GRAPH.md).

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
or creation of a send intent. With a fixture client that declares support, the adapter forwards the exact grant
expiry as `submit --admit-before` in UTC. That client uses the deadline before starting the upload and asks the
server to hold its saving of the job to it. The expiry bounds when the job is saved on the server, not when it
starts or ends, and it is not an atomic expiry: see "When a job counts as saved" in ToadstoolOS
`docs/FURNACE-REFERENCE.md`. A job saved late ends `CANCELED (ADMISSION_CUTOFF)` without being launched, and the
adapter reports `cancelled` with that reason.

### What a submit can say

| Outcome | `status` / `reason` | How the adapter knows |
| --- | --- | --- |
| refused before sending | no record, or `blocked` / `handoff_expired_before_send`, `handoff_transport_cutoff` | its own check, or the client's exact non-send line for this job ID |
| refused by the server, nothing placed | `blocked` or `busy` / `handoff_server_admission_cutoff`, `server_refused_nothing_placed` | a known refusal word, then a `status` call that answers `UNKNOWN (NO_RECORD)` |
| unknown | `unknown_effect` | a lost reply, a lost or failed follow-up `status` (`server_refusal_unverified`), or any other answer |

A refusal word alone is never enough. Once an attempt is known to have placed nothing, a later `status` or `collect`
that also finds no job keeps that verdict. A later answer that shows a job replaces it, `UNKNOWN (UNIT_GONE)`
included. No outcome permits a second send under the same record: a `submit` for an operation that has one answers
`unknown_effect` / `existing_intent_resume_with_status`, also after the grant has expired. Reconcile the original ID. A server without the cutoff refuses the field
(`BAD_SPEC`) and the job is not sent again without it.

### Cancelling after the grant has expired

A bound `cancel` needs the grant to be unexpired, or a separate cancel permit. The operator records one with
`furnace_handoff.permit_cancel(grant, principal=..., now=..., expires_at=...)` and passes the result to
`furnace.run(op, "cancel", client, binding=binding, cancel_permit=permit)`.

- It names one handoff, one operation ID and one Furnace principal. It needs this grant's send record for that
  operation, and is refused while the record says that nothing was placed. A record left by a process that died
  before sending does not say so.
- It has its own expiry, at most four hours ahead. `revoke_cancel_permit` withdraws it for good.
- It works with `cancel` alone. It cannot submit, and it does not move the grant's expiry.
- The live caller must still be that job-only principal with ownership enforced. There is no administrator route.
- A lost cancel reply is `unknown_effect`. `status` settles it; cancelling again is safe.

The permit is the adapter's rule. The server does not know of it: there the job key may cancel its own jobs at any
time, and the console can always stop a job. There is no command line for bound operations.

### The candidate source, not adopted

`furnace.CANDIDATE_TOADSTOOL_COMMIT` is `535d3b1c6ab0aee3d5288cac6d77683e65d6bf10` (client blob
`187d043d290881a9c19f4473b832c32c795a74bb`, catalog unchanged). Only the offline wire tests use it, through
`AGY_TOADSTOOL_CUTOFF_FIXTURE`. `ToadRemote` still accepts `TOADSTOOL_COMMIT` alone and does not declare the
cutoff, so a bound submit is refused. Adopting it would need, in order:

1. That ToadstoolOS source reviewed and on `main`.
2. A server with the cutoff running on the R420. That is an image or candidate-server decision of the owner's.
3. Every operation recorded under the old pin collected or reconciled first. `TOADSTOOL_COMMIT` is part of each
   operation's pin, so after the change the adapter refuses the old records and prepared handoffs.
4. A reviewed change that sets `TOADSTOOL_COMMIT` to the adopted commit and `ToadRemote.supports_admission_cutoff`
   to true, with these tests run against it.
5. The job-only enrollment and physical qualification described above, which have not run.

The scoped fixture uses a simulated job principal and local pipes. Unbound operator submissions keep the existing
client contract. No model-facing submit route exists. A graph node can ask for a job through the
[operator's broker](MASTER_GRAPH.md), which uses this handoff. Collection remains `collected_review_required` until a
separate verifier and NAS custody check attach their evidence.

On 2026-12-31, on the laptop, `tests/test_resurrectio_furnace.py` and `tests/test_furnace_handoff.py` passed 48
tests with no skips, against clean checkouts of the pinned and the candidate source. This is fixture evidence.

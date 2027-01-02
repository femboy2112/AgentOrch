# Furnace adapter qualification

The operator CLI uses the scoped catalog in ToadstoolOS `1396862bc769d78e1cdab13729f1bed94238822b`. That commit was `main` there, as last fetched, on 2027-01-02. The catalog digest is `a863e1d007cdec28e7e5bc87f3afa6663cfd5de4bd99570a3821a7f1886e6f42`, the same as at the previous pin, `ef6c3395c725ed146de6e5d46144a1dfeabd8288`. The client is blob `3f07fb402f6bd4f85caece896559413712cbd34e`. [Furnace agent guide](https://github.com/femboy2112/ToadstoolOS/blob/1396862bc769d78e1cdab13729f1bed94238822b/docs/FURNACE-AGENTS.md) · [Client source](https://github.com/femboy2112/ToadstoolOS/blob/1396862bc769d78e1cdab13729f1bed94238822b/scripts/mycelium/toad-remote) · [Catalog](https://github.com/femboy2112/ToadstoolOS/blob/1396862bc769d78e1cdab13729f1bed94238822b/scripts/mycelium/job_catalog.py)

## Approved synthetic job

On the enrolled laptop, keep the reviewed ToadstoolOS checkout, approved fixture repository and private persistent state directory separate. All three are absolute paths without links or `~`. The folder above the state directory must exist: on a disk that is not mounted the adapter refuses (`state_parent_directory_missing`) instead of starting an empty state that remembers no send. The adapter asks `toad-remote` to use the standard scoped key and pinned-hosts files. Confirm physical qualification and enrollment with the operator first. Use a synthetic fixture commit containing a passing `unittest` case. Write an operator-owned JSON file and replace the example paths, full commit and job ID. Generate a new ID for each separately approved operation with `python -c 'import secrets; print(secrets.token_hex(16))'`.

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

14 tests passed in 7.001 s. The optional test used the real `toad-remote` client of the pin of that day (`ef6c3395`) and real server through ToadstoolOS's fake pipe transport and simulated job principal, guard and systemd. The transport dropped the send reply and the adapter resumed collection by ID. One synthetic job was sent and collected once. The server's spec exactly matched the adapter's locally sealed source digest and parameters. Without `AGY_TOADSTOOL_CHECKOUT`, the 13 adapter tests run and this test is skipped.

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

The pinned client has a reviewed admission deadline. The adapter forwards the exact grant expiry as
`submit --admit-before` in UTC. With a client that does not declare support, it refuses a bound submit before client
contact or creation of a send intent. The pinned client uses the deadline before starting the upload and asks the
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

### The client pin

The pin is one value, `furnace.CLIENT_PIN`: the commit, the SHA-256 over the name and bytes of every file under
`scripts/mycelium` (`client_digest`), the catalog digest and whether the client holds a submit to an admission
cutoff. Before each use `ToadRemote` checks the commit, a clean `git status` and then the digest. Git alone is not
enough: it can be told to overlook a changed file, and it does not name an ignored one. `preflight` checks the
catalog against what the server reports. Python's own `__pycache__` is outside the digest, and the client is started
with `-X pycache_prefix` on a folder that does not exist, so it reads no bytecode from beside the reviewed files.

`furnace.CANDIDATE_CLIENT_PIN` is `1396862bc769d78e1cdab13729f1bed94238822b` (client blob
`3f07fb402f6bd4f85caece896559413712cbd34e`, catalog unchanged), on ToadstoolOS `main`. It is **adopted**: `CLIENT_PIN` is
the same value, and no newer one is proposed. `ToadRemote` accepts `CLIENT_PIN` alone. The offline wire tests reach it
through `AGY_TOADSTOOL_CUTOFF_FIXTURE`.

Until 2027-01-02 the candidate was `8df5b858`. RC.9 was cut from the later commit, so the candidate moved with it. The
client did not change: read from the Git objects of both commits, `scripts/mycelium` is the same tree
(`3b5c700570fcd8f4bdbe32464b0422a501663a86`, 132 files), and `client_digest` of each is
`2ffd045469bac2f74b278846e45b20fe46adb0ec527bc4b47fbb30fedbcbc43f`. The nine files that differ are boot pictures, their
theme, and checks and tests of them. The wire tests passed at the new commit on 2027-01-02, on AgentOrch `28c399f0`
(198 passed, none skipped; the controller's report).

The commit that gives `CLIENT_PIN` this value may go to `main` when all of this holds, and not before:

1. That exact commit is on ToadstoolOS `main` and its full gate is green on that head. If the installed release is cut
   from another commit, the candidate changes first (commit and `client_digest` of a clean checkout) and the wire tests
   run again. *2027-01-02: on `main`, seen here. The gate is the controller's report.*
2. An image with the cutoff runs on the R420. RC.8 (`99770f0a`) has none and answers `BAD_SPEC`. The adapter speaks
   to the installed server only, so a candidate server in RAM does not count. *2027-01-02: the controller reports RC.9,
   built from this commit, running there. The adapter has not asked that server anything: NOT RUN.*
3. Every operation recorded under the old pin is collected or reconciled. The commit is part of each operation's
   pin, so afterwards the adapter refuses the old records and prepared handoffs. Every graph run has ended too:
   `furnace.py` is part of the runtime fingerprint, and a run from before the change cannot be resumed after it.
   *UNKNOWN here: for the controller to look.*
4. The tests below pass with no skips on the exact AgentOrch head, with clean checkouts of both commits. *2027-01-02:
   the controller reports them passed on `28c399f0`. NOT RUN on any later head.*
5. The owner says yes. The pin is the owner's to move. *2027-01-02: given, the controller reports.*

Adopting it enrolls no key and qualifies nothing on the server.

### The one commit that moves the pin

**MADE** on 2027-01-02, in the commit that wrote this line, and NOT TESTED by it: conditions 3 and 4 were open. This is the
whole change. Line numbers, and "now", are of the commit before it.

`agy_orchestrator/execution/furnace.py:35-49`, both pins and the comment between them, becomes:

```python
CLIENT_PIN = ClientPin(
    commit="1396862bc769d78e1cdab13729f1bed94238822b",
    files_sha256="2ffd045469bac2f74b278846e45b20fe46adb0ec527bc4b47fbb30fedbcbc43f",
    catalog_sha256="a863e1d007cdec28e7e5bc87f3afa6663cfd5de4bd99570a3821a7f1886e6f42",
    admission_cutoff=True,
)
CANDIDATE_CLIENT_PIN = CLIENT_PIN  # adopted: no newer one is proposed
```

`tests/test_resurrectio_furnace.py`, in `test_the_default_client_refuses_the_candidate_source`. Three of its four
assertions stop being true. The second one (`:508`, the two short names follow the pin) stays.

| Line | Now | Why it fails after the move | Becomes |
| --- | --- | --- | --- |
| `:507` | `assertNotEqual(furnace.CANDIDATE_CLIENT_PIN, furnace.CLIENT_PIN)` | the two are the same | `assertEqual(furnace.CANDIDATE_CLIENT_PIN, furnace.CLIENT_PIN)` |
| `:510` | `assertIs(furnace.ToadRemote.supports_admission_cutoff, False)` | the pinned client has the cutoff | `assertIs(furnace.ToadRemote.supports_admission_cutoff, True)` |
| `:512-516` | a checkout at `CANDIDATE_CLIENT_PIN.commit` is refused with `reviewed_toadstool_checkout_required` | that commit is now the right one, so the empty fixture folder gets one check further and is refused with `reviewed_client_files_changed` | the fake `HEAD` at `:514` is the old pin, `b"ef6c3395c725ed146de6e5d46144a1dfeabd8288"`; the expected word stays |

The test's name becomes `test_the_default_client_refuses_the_previous_source`. Do not mend the third one by expecting the
other word: then nothing would show that a wrong commit is refused.

Documents, in the same commit:

- here: the first paragraph (commit, catalog sentence, client blob `3f07fb40...`, three links), the paragraph that begins
  "The pinned client lacks a reviewed admission deadline", and the section above, which says "not adopted". Keep
  the words "`furnace.CANDIDATE_CLIENT_PIN` is" with the commit, which a test reads;
- [runbook](R420_RUNBOOK.md) section 3, the supported revision. `test_the_documents_name_the_pin_and_the_candidate_in_use`
  fails until it is right;
- [master graph](MASTER_GRAPH.md), "With the adopted client pin, a bound send is refused";
- [run packet](JOINED_RUN_PACKET.md), hold 2: "has **not** been moved" and what the broker answers today;
- [acceptance companion](REMOTE_COMPUTE_ACCEPTANCE.md): point A, "With the adopted client pin no bound job can be sent at
  all"; section 5, "after the client pin has moved"; and its line numbers `X/furnace.py:N` above 49, each 8 less, because
  the block above is 8 lines shorter;
- here too: "**NOT MADE.**" at the top of this section; "the pinned real `toad-remote` client" under "Observed evidence",
  which was the old pin; and "between the pinned client and the candidate" in the section below;
- the comment "the pin as it is today" at `tests/test_resurrectio_joined_run.py:93`. That test and
  `test_the_adopted_client_without_a_cutoff_sends_nothing` set the missing cutoff by themselves and go on passing.

[Campaign evidence](CAMPAIGN_EVIDENCE.md) and the [HEPHAESTUS order](../OPERATION-HEPHAESTUS.md) keep the old commit: they
say what was used, or ordered, that day.

After the move `AGY_TOADSTOOL_CHECKOUT` and `AGY_TOADSTOOL_CUTOFF_FIXTURE` both name a clean checkout of the new pin.
`test_reviewed_client_and_server_over_the_upstream_fake_transport` then drives an unbound send over the new client, which
no run has shown yet. Run it that way on the exact commit, before it lands. To go back, revert the commit, under
condition 3 again.

### What the two clients say differently

What the six verbs the adapter uses (`doctor`, `ready`, `submit`, `status`, `collect`, `cancel`) say differently
between the previous pin (`ef6c3395`) and the present one, read from the source and not yet seen in a test:

| Change | What the adapter makes of it |
| --- | --- |
| `submit` takes `--admit-before` and can answer `SEND_CUTOFF` or `ADMISSION_CUTOFF` | as in the table above |
| `status` of a job she lost in a restart, that this laptop had seen end, says how it ended: `SUCCEEDED  ID  last seen; she has restarted since; ...`, exit 0. It was `INTERRUPTED (REBOOT)` | `interrupted` / `ended_before_restart`. Never a success: the result is not with her |
| `status` may add a `COPIES` line | not read. It is her word, and no custody check |
| a refused key says `KEY_REFUSED`, not `UNREACHABLE`; still exit 69 | `unavailable`, or `unknown_effect` after a send |
| `collect` with a job key says what second copies she made | not read |
| the start of a job ID will do, and `TAKEN  ID` goes to stderr | never used: the adapter sends all 32 digits, and a shorter ID in a reply matches nothing |

A reply that matches none of the known lines is `unknown_effect`.

The scoped fixture uses a simulated job principal and local pipes. Unbound operator submissions keep the existing
client contract. No model-facing submit route exists. A graph node can ask for a job through the
[operator's broker](MASTER_GRAPH.md), which uses this handoff. Collection remains `collected_review_required` until a
separate verifier and NAS custody check attach their evidence.

On 2026-12-31, on the laptop, `tests/test_resurrectio_furnace.py` and `tests/test_furnace_handoff.py` passed 48
tests with no skips, against clean checkouts of the pinned source and of the candidate of that day (`535d3b1c`).
On 2027-01-01 the whole suite passed at `879a055` with clean checkouts of the pin and of `8df5b858`, these tests
among them and not skipped (2,458 passed, 4 skipped, none of them a wire test). This is fixture evidence.

# RESURRECTIO operator runbook

Use one unprivileged controller identity on a durable Linux volume. The preferred R420 layout
keeps AgentOrch and the loopback Ollama daemon on the Mint controller and sends separately
approved catalog jobs to ToadstoolOS through its job-only Furnace client. The R420 is diskless.
Run the controller there only when an owner-provisioned persistent local filesystem and compatible
Python, Bubblewrap and Ollama binaries have been checked on the installed image. The R420 has
x86-64, SSE4.2 and AVX. Select binaries that work without AVX2, FMA or F16C. Keep Ollama on
loopback and use the configured cloud tag without downloading local Flash weights.

## 1. Prepare the controller locally

Use the campaign revision and retain the exact commit, Python version and OS release with your
receipts. This path supports Python 3.10+, Git, root-owned non-setuid Bubblewrap and `prlimit`.
Use a private `0700` state directory on a verified local persistent volume. The live RAM filesystem,
overlay, and network filesystems fail this rollout's storage check. A mount type alone does not
prove durability. Confirm the volume backing with the operator before passing `--confirm-durable`.

From the reviewed AgentOrch checkout, as the controller user, set `STATE` and `FIXTURE` to absolute
paths on the approved volume. Use a fresh `FIXTURE` directory name.

```sh
umask 077
git rev-parse HEAD
git status --short
mkdir -m 700 "$STATE"
python3 -m scripts.resurrectio_preflight --state-dir "$STATE" --confirm-durable
python3 -m harness resurrectio --state-dir "$STATE" doctor
python3 -m compileall -q agy_orchestrator harness dashboard scripts tests
python3 -m unittest discover -s tests -p 'test_resurrectio_*.py' -v
python3 scripts/resurrectio_fixture.py --output "$FIXTURE" --id synthetic-smoke-1
```

Preflight is offline. Inspect its JSON and require `ready: true` and a successful strict `doctor`
under the actual controller identity. Check available memory and existing work before proceeding.
The fixture command creates a committed synthetic input and hashes its separate oracle. It makes
no model request. For routine offline replay, use `python3 -m scripts.resurrectio_replay --output
PATH_TO_NEW_PRIVATE_DIRECTORY`. It starts a scripted loopback fixture server and leaves raw
results for review. Replay results qualify only the exercised local paths.

## 2. Qualify Ollama and Flash separately

After explicit operator approval for live cloud inference, confirm the allowed loopback daemon
location, exact model tag, account authorization and source disclosure rules. Set up sign-in only
through the owner-approved Ollama workflow. Record `ollama --version`, `ollama list` and the
strict runtime capability evidence for `deepseek-v4.1-flash:1214-cloud`. Then run the synthetic
manifest from the previous step. Its oracle compares exact stdin/stdout cases under the sandbox.

```sh
python3 -m harness resurrectio --state-dir "$STATE" run "$FIXTURE/task.json"
python3 -m harness resurrectio --state-dir "$STATE" status synthetic-smoke-1
```

Require independent baseline, final-tree and artifact digests and a `review_required` outcome.
Inspect `$STATE/synthetic-smoke-1/artifact`, `artifact.diff` and `receipt.json` outside the
controller before accepting the result. Record the
daemon/model identifiers, observed capabilities, tool receipts, elapsed time and token counts
when the provider supplies them. Stop for unavailable capabilities, quota, wrong tag, or auth. Use
one inference request and one verifier globally through the controller account. Schedule other
clients of the same Ollama daemon/account separately. Measure remote cancellation before clearing
uncertain admission. Any further cloud task requires an approved source revision and scope.

## 3. Qualify a scoped Furnace job separately

Follow the current ToadstoolOS operating instructions from its clean checkout. The adapter's
supported ToadstoolOS source revision is `ef6c3395c725ed146de6e5d46144a1dfeabd8288`. This pin
identifies the client contract; record the installed image and actual server capabilities separately.
After owner approval for a hardware probe, use the enrolled job-only identity and inspect
`scripts/mycelium/toad-remote ready --for catalog`. Check required recipe, guard, memory and lease
state. Stop on missing enrollment, ownership mismatch, changed host key, heat, ECC, safe mode or
resource pressure. An installed-image mismatch goes back to the operator.

Prepare a separate synthetic repository with `python3 scripts/resurrectio_fixture.py --furnace
--output "$FURNACE_REPO"`. This command runs offline and emits two commits with the same tests and
separate red and green implementations. Pin `passing_commit` for the first approved drill. Use the
red control only for a separately approved submission with a fresh job ID. The adapter takes an
operator-authored JSON file containing `schema: 1`,
absolute `client_checkout`, private persistent `state_dir`, approved absolute `repo`, full `commit`,
unique 32-hex `job_id`, `recipe`, typed `params`, `wall_seconds` and `required_outputs`. For
`python-unittest`, use `{"testdir": "tests"}` for `params`, an empty output list, and review its
log and receipt. Supply the catalog's required parameters and keep the current hardware guard
limits. [Configuration example](FURNACE_ADAPTER.md#approved-synthetic-job)

```sh
python3 -m agy_orchestrator.execution.furnace "$FURNACE_CONFIG" preflight
python3 -m agy_orchestrator.execution.furnace "$FURNACE_CONFIG" submit
python3 -m agy_orchestrator.execution.furnace "$FURNACE_CONFIG" status
python3 -m agy_orchestrator.execution.furnace "$FURNACE_CONFIG" collect
```

Reattach with the existing configuration and job ID after a lost link. Collect and verify the
commit, recipe, result hashes and required outputs before recording success. A status query's
exit or printed `SUCCEEDED` is insufficient. Retain the verified copy off the R420 and the
controller-side receipt. The adapter is a separate operator gate. Its Furnace output does not
promote a strict runtime candidate or replace that candidate's pinned local oracle.

## 4. Service, recovery and rollback

The package ships a manual systemd task unit at
[`deploy/resurrectio/agentorch-resurrectio@.service`](../../deploy/resurrectio/agentorch-resurrectio@.service).
After offline and live gates pass, the owner can install it under the host's systemd policy.
Use a distinct `agentorch` identity with `/var/lib/agentorch` as its account home, a root-owned
reviewed release at `/opt/agentorch/current`, a durable `/var/lib/agentorch` volume and root-owned service-readable manifests under
`/etc/agentorch/tasks/`. Keep the approved Git input checkout owned by the service identity
and keep the operator-pinned oracle readable to it outside `/home`, for example under
`/srv/agentorch`. The admission gate uses the account home
from the system account database. Review the packaged limits of one CPU,
768 MiB memory, zero swap, 64 tasks and 15 minutes wall against actual host headroom. Its preflight
checks the cgroup caps before starting a task. The local verifier work remains independently
sandboxed. The Ollama daemon is a separate host service with its own resource and account controls.
Validate the exact unit and service identity on the target host before using it for engineering work.

- **Stop.** Stop issuing new runs. Request cancellation with `python3 -m harness resurrectio
  --state-dir "$STATE" cancel RUN_ID` using the same controller identity and state. Inspect
  status and process exit. For a service instance, use `systemctl stop agentorch-resurrectio@ID`.
  Reconcile any active Furnace job through its original scoped configuration.
- **Recover.** After an interruption, first inspect `status RUN_ID` and preserve the workspace
  and receipts. For resumable work, run `resume RUN_ID` under the same identity, version and state.
  If admission remains uncertain, confirm the daemon has no in-flight inference before running
  `clear-inference --confirm-quiescent` with the same state and identity. If a manifest, source or
  oracle pin changed, create a fresh approved run ID. Preserve any old unknown-effect record.
- **Roll back.** Stop the unit and preserve its durable state, workspace and receipts. Back up the
  quiescent state volume consistently before switching the release pointer to the last qualified
  revision. Verify compatibility with the old journal schema before reopening it. Keep the backup
  and restore from it if required, avoiding replay of any unconfirmed effect. Re-run offline
  preflight, then qualify one synthetic task before restoring admission. An OS/image rollback or
  R420 restart follows ToadstoolOS's owner procedure and separate approval.

Before sustained use, perform one separately authorized stop/resume and one installed-image
recovery drill. Record measured CPU, memory, temperatures, boot identity, admission and the
post-restart source and result digests. The Cloud campaign does not supply those measurements.

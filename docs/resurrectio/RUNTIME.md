# RESURRECTIO runtime

Use `python -m harness resurrectio` or the installed `harness resurrectio` command. The
campaign runtime uses native Ollama on literal IPv4 loopback and requires the exact model tag
`deepseek-v4.1-flash:1214-cloud`. The daemon must advertise completion and native tools.
Sessions preserve ordered context in memory within explicit limits. The strict runtime shares
inference, verifier and job admission under the dedicated Linux account. Operator approval is
required for each manifest's source disclosure. See the [R420 runbook](R420_RUNBOOK.md) for
offline and live qualification.

## Approve a task

Give each task a new ID. Pin the full Git commit and select exact UTF-8 paths. The runtime
materializes only those paths from the committed objects. A file the model should inspect and
modify belongs in both grants. Recipe, test and configuration files protected by the file
policy are ineligible for writes. Keep credentials and source that you have not approved for
disclosure outside the selected files.

```json
{
  "version": 1,
  "id": "synthetic-smoke-1",
  "repository": "/srv/agentorch/approved/fixture",
  "commit": "<40-character Git commit>",
  "objective": "Normalize the input line and print the result.",
  "read_paths": ["main.py"],
  "write_paths": ["main.py"],
  "allow_cloud_source": true,
  "oracle": {
    "path": "/srv/agentorch/oracles/normalize.json",
    "sha256": "<64-character SHA-256>"
  },
  "mode": "direct"
}
```

The `python-stdio-v1` oracle is a JSON object with `version: 1`, one scoped Python
`entrypoint` and an array of two to eight `cases`. Each case has a unique `stdin` string
and the exact expected `stdout` string. The oracle stays outside the checkout and state
directory. Keep expected output private. The trusted verifier compares bytes outside the
candidate process and requires its exit status to be zero. Sandbox and resource failures
stop the run. Standard Python errors and ordinary process failures produce red cases, so
faults such as a missing import can require operator diagnosis. Add cases that distinguish
plausible mutations and preserve required behavior. Include all inputs required by the
entrypoint in the verified source projection.

`direct` runs one implementation session. `feedback` can run a bounded repair session after
a red or unchanged candidate. `vote` explores two isolated candidates sequentially and selects
the first independently green candidate by index. `master` executes an
[operator-defined graph](MASTER_GRAPH.md). The final artifact is checked separately in each mode.
Optional `"critique": true` enables bounded read-only post-verification review. Its private
`critique.txt` is a model-authored note whose digest appears in the receipt. Model output never
changes the verifier's verdict.

## Direct cloud route

By default a task uses the daemon on loopback and no key. A manifest that says
`"route": "ollama-cloud-direct"` (and no `port`) speaks to `https://ollama.com/api` itself, with a bearer key
([Ollama's authentication page](https://docs.ollama.com/api/authentication)). Name a key file, or set
`OLLAMA_API_KEY`:

```sh
python -m harness resurrectio --state-dir "$STATE" --ollama-key-file "$KEY_FILE" run "$MANIFEST"
```

The file must be your own regular file, mode 0600 or 0400, not a link, and outside the source and run state.
`resume` and `work` need the same option. The variable is removed from the runtime's environment when it is
read; `/proc/<pid>/environ` still shows what the process started with to your own account, so prefer the file.

The host and port are fixed, certificates and the host name are checked, no proxy variable is read and no
redirect is followed. A 401 is `blocked` / `authorization`, a 429 `waiting_for_provider` / `rate_limited`,
a certificate failure `blocked` / `tls`; the reply body is not kept. Call, token and time limits are the same
as on loopback. The receipt's `model.route` says which route ran.

The model is asked for by its tag without `-cloud`, and `/api/version` is not asked. This route has met only a
loopback stand-in: that name and the hosted `/api/tags` and `/api/show` answers are not confirmed against
ollama.com. A difference stops the run before any chat call. The `harness do` workers have no direct route.

## Operate and recover

Supply a private absolute state directory on a verified durable local filesystem.

```sh
python -m harness resurrectio --state-dir "$STATE" doctor
python -m harness resurrectio --state-dir "$STATE" run "$MANIFEST"
python -m harness resurrectio --state-dir "$STATE" status RUN_ID --events
python -m harness resurrectio --state-dir "$STATE" cancel RUN_ID
python -m harness resurrectio --state-dir "$STATE" resume RUN_ID
```

Use `queue "$MANIFEST"` to persist an approved task without starting inference. Use `work`
to process one pending task in submission order. Up to eight pending tasks share a state
directory. Interrupted and uncertain outcomes stay available for operator review and explicit
`resume`. The run deadline starts on dispatch and persists across interruptions. Each run
has bounded session, turn, tool, byte and token allocations. Missing usage fields remain unknown.

Each run stores its private authorized manifest, SQLite event journal, effect receipts and
checkpoints. The verifier process receives a read-only scoped snapshot, fresh PID and network
namespaces, a cleared environment and a seccomp policy that blocks sockets and process
creation. Resource limits apply per case. Failed isolation attestation blocks execution. The
deployment unit adds aggregate cgroup limits. Use a dedicated account and approved source.
The kernel, installed system Python and libraries, operator manifest and oracle, and private
state volume are part of the trust boundary.

One admitted request per dedicated account is enforced across state directories and processes.
A provider refusal can impose cooldown. An interrupted request with possible remote inference
leaves a durable quarantine. Confirm the daemon is quiescent before using
`clear-inference --confirm-quiescent`. Schedule other clients using the same daemon separately.
The native client closes its connection on cancellation. Remote capacity recovery requires
live qualification.

Exit zero from `run`, `resume` or a completed `work` indicates the artifact reached
`review_required`. Inspect the private artifact tree, diff and receipt before accepting or
publishing. `status` checks the receipt, tree and diff hashes. Delivery and PR merge remain
separate operator actions. The scoped [Furnace adapter](FURNACE_ADAPTER.md) provides execution
receipts for separately approved jobs.

### Interrupted inference

Resume checks the pinned strict implementation and verifier executable fingerprint before reusing
a journal. Older or mismatched journals remain available through `status`; preserve them along with
their original release. Each verification receipt records its runtime fingerprint and oracle digest.

Once a turn intent is durable, an incomplete session does not automatically start another request.
Resume reconciles the recorded writes and may continue to final promotion if the changed candidate
independently passes. A pending inference quarantine, an unchanged candidate or a candidate that
remains red stops for operator reconciliation. A fresh attempt requires a new approved run identity.

Verification also pins the trusted system library bind trees. The fingerprint covers file identity, type,
size, modification and change times, and link targets. Resume and final promotion recheck it against the
original one. The executable bytes are hashed separately. Keep the verifier host and its mount sources
under the operator's control.

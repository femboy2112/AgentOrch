# OPERATION RESURRECTIO — Ollama-native autonomous engineering

**Owner:** Leah. **Status:** isolated runtime cloud-tested. Live Flash and R420 qualification pending.
**Historical baseline:** AgentOrch main `4a2704175504c2eeecbf84f3a4c6190ca11c8b5d` (2026-06-13).
**Decision:** resurrect the orchestrator, not the historical cloud-CLI dependency graph.
**Production target:** one inference provider, Ollama; initial worker DeepSeek V4.1 Flash
(`deepseek-v4.1-flash:1214-cloud`, pinned tag subject to live capability/availability checks).
**Deployment:** Linux workstation or Toadstool Enterprise (Dell R420); Furnace for approved
heavy workloads, never privileged arbitrary commands. Local daemon/cloud model is not local inference.
**Companions:** [bootstrap baseline](BOOTSTRAP.md), [campaign evidence](CAMPAIGN_EVIDENCE.md),
[strict runtime](RUNTIME.md), and [R420 operator runbook](R420_RUNBOOK.md).

## 0. Executive intent and acceptance boundary

AgentOrch owns computation organization: specifications, decomposition, planning, context,
worker sessions, scoped tool effects, verification, candidate selection, merge, budgets, observability,
recovery and delivery. Ollama owns inference. The worker must not depend upon an installed
Codex/Claude/Grok/Antigravity agent CLI. Flash is the cognitive engine, not a trusted operator.
The historical code remains in Git and stays available while migration is tested; the supported
production run path must become Ollama-only and fail closed, never silently fall back to a paid
frontier provider. No provider-specific CLI quotas should be consumed by a production job.

The owner wants a useful self-driving engineering plant: assign a concrete repository objective,
leave it working on a disposable task branch, receive auditable work and independently verified
artifacts, resume after interruptions, and keep the R420 responsive. Use actual output as the
oracle. Local/model approval, a passing unrelated test, "done", transport success or an exit code
alone is not task acceptance. Human approval remains required for deployment, credentials, root,
sharing private source with cloud models, PR merge and destructive operations unless specifically
authorized in a separate policy. A draft PR is delivery, not an automatically accepted merge.

Non-goals: running 763B Flash weights on the R420; reverse-engineering proprietary agents;
generic desktop automation in v1; proving mathematical conjectures by model votes; replacing the
Furnace scheduler; making the Nous or ShitLlama projects a dependency of this milestone;
unbounded requests, cost, resources or agent self-escalation. Do not rebuild all the orchestration
code when an existing component works.

### Acceptance ladder

1. **Transport:** endpoint health, real model capability observed; streamed complete assistant turn.
2. **Execution:** each requested tool validated, granted or explicitly denied; attributable effects.
3. **Verification:** pinned oracle executed on the exact final tree, with a discriminating test and
   mandatory regression checks. Infrastructure failures separated from task failures.
4. **Acceptance:** policy satisfied, required artifacts and checksums present; no out-of-scope effect;
   no stale or partial run contributing a green signal. Review required where applicable.
5. **Delivery:** promoted artifact/receipt or reviewed PR, linked immutable source revision.
6. **Recovery:** after restart, durable state reattaches/replays safely; no repeated tool effects or
   duplicate external publication.

Status vocabulary: `queued`, `admitted`, `running`, `waiting_for_provider`, `blocked`,
`verifying`, `verified`, `review_required`, `accepted`, `delivered`, `failed`,
`cancelled`, `interrupted`, `unknown_effect`. Do not collapse these into a boolean.
Maintain backwards-compatible historical metadata while introducing explicit versioned fields.
An unreachable daemon is an access gap; a green non-discriminating test is a probe gap;
a malformed/unsupported call is a pathway or protocol gap. Do not confuse them with model failure.

## 1. Audit and load-bearing corrections

Original repo: 357 tracked blobs, 80,863 Python lines including 191 test/fixture modules.
All Git blob SHA-1s matched the pinned tree; Python compileall succeeded. Historical last commit
reported 2,565 tests passed; not independently rerun in the audit environment (pytest unavailable).
The initial audit ran real harness dispatches with mock workers and a deterministic child writer.

| Finding | Evidence | Required treatment |
|---|---|---|
| Graph node isolation defect | two independent draft workers both wrote into original base cwd; candidate verifier ran in isolated tree | thread exact workspace and immutable capability grants through every constructor, hook, fallback, nested role; regression uses physical child writes |
| Fallback can overwrite workspace | sub construction hook captures original dispatch cwd | explicit override after hook; test vote, DAG and fallback paths |
| Successful dispatch != successful task | feedback with failing verifier returned CLI 0 and unverified ledger | separate completion and acceptance; nonzero failing autonomous job |
| Unrelated verifier can pass no-op | PaT green pre-existing file, requested output missing | red/green discriminator, mutation/negative controls, read-only oracle and final-tree verification; no-op requires explicit declared outcome |
| Write-capable planning/critique | last historical commit only hardened Codex planning; ToT/critics/summaries can inherit writable target | provide tools by role, deny by default, separate plan and execution; use actual policy not prompt |
| Provider pooling insufficient | broker cap covers jobs not nested calls; same pool may eventually collide | central admission with account/model capability, cancellation, backpressure |
| Restart can requeue running jobs | JobQueue.load demotes running to queued | durable journal and effect idempotency; recover uncertain effects without blind replay |
| Cap fallback can run uncapped | verifier memory cap warns if user systemd scope unavailable | production must refuse unsafe/unavailable isolation; no fail-open |
| Secrets and publication | legacy execution uses unrestricted CLIs and inherited env; git-pr auto-push path | no model access to GitHub/SSH/admin creds; authorized publication gate outside untrusted process |
| Source/license | README license TBD | owner decides license before third-party distribution; not an implementation blocker |

Initial patch repairs cwd propagation and adds the fail-closed bootstrap profile. Do not infer
that all legacy graph/merge/rollback behavior is fixed. DAG failed-node promotion, reconciler
last-writer fallback, final joined verification, checkpoint provenance, and test protection
remain release gates.

## 2. Architecture and existing code disposition

```text
 operator/API -> job spec + admission -> durable broker/job journal
                     |                     |
                     | approved workspace  | global Ollama request budget
                     v                     v
 routing/workflows (direct -> feedback -> PaT -> vote -> master/DAG)
                     |
              role-scoped AgentInstance adapter
                     |
     native Ollama API client + streaming turn controller
                     |           ^ tool receipts + bounded history
                     v           |
        tool registry / validation / policy engine
                     |
           isolated task/candidate/node filesystem
                     |
      trusted local test runner or approved Furnace recipe
                     |
     immutable diff, verification evidence, acceptance, review/delivery
```

Reuse `core/agent.py` supervision/reaping/timeouts, `execution/workspace.py` worktrees/copy-mode,
`execution/graph_plan.py` graph validation, `workflows/{pat,vote,master,adversarial,test_feedback}.py`,
`execution/ledger.py`, `harness/{broker,job_queue,dispatch,snapshot,gitpr}.py`,
calibration and dashboard/SSE. Refactor roles and factories toward a single Ollama provider
and role policy. Preserve mock seam even when legacy providers retire. Defer computer-use,
Telegram and remote dashboard writes until core and access gates; preserve historical code/tests
rather than mass-delete with unknown dependency edges. Audit `harness/cli.py`, standalone CLI,
spec/passthrough, dashboard/Telegram routes, worker fallback and scripts for provider reachability.

### Native worker design

Bootstrap subprocess `core/agents/ollama_worker.py`, `ollama_agent.py`; use Python isolated
mode and minimal environment. Controller receives prompt over stdin, final answer stdout,
non-content progress/usage stderr. Loopback `127.0.0.1:11434` only by default; explicit port
`AGY_OLLAMA_PORT`. Use one signed-in local daemon with `/api/chat`; query
`/api/tags`, `/api/show`, `/api/version` and health in qualification. A cloud tag may be
served through local daemon, but source is sent to remote inference. No API key embedded in
repo, model prompt, worker process, event or receipt. No host proxies/redirects/implicit remote
endpoint or secret injection. Production can later support a separately authenticated explicit
endpoint only with owner approval and network policy.

Official API sources consulted during audit:
- https://ollama.com/library/deepseek-v4.1-flash:1214-cloud
- https://docs.ollama.com/quickstart
- https://docs.ollama.com/capabilities/streaming
- https://docs.ollama.com/capabilities/thinking
- https://docs.ollama.com/capabilities/structured-outputs
- https://docs.ollama.com/faq

Verify capability from actual daemon/version/model and a real smoke. Cloud structured output
schema enforcement is documented as unavailable; no reliance on `format` for planner validity.
Validate every JSON message/tool call and response, reject truncated/length/EOF/malformed turns
before dispatching effects, bounded JSON-only re-prompt where appropriate. Preserve full assistant
content, opaque thinking field if returned, and tool call/results in ordered history; don't expose
reasoning/content to progress logs. Don't send tool output as a new unrelated user prompt. Handle
stream framing, repeated tool names and ordered multi-tool results, indexes/fragmentation only
according to verified native protocol. Model capability/response differences are independent
test dimensions. No unsafe best-effort JSON extraction for effectful operations.

Transport contract: `TurnRequest{run_id,role,model,options,history,tool_specs,limits}`,
`TurnResult{assistant,tool_calls,finish_reason,usage,transport_status}`; usage counts unknown
when missing, not zero or fabricated quota. Handle HTTP 401 (sign-in operator action), 404/410
(model unavailable), 429 (provider wait/backpressure), 503 (overload), timeout, connection
reset and malformed stream separately. Retry read-only inference only under bounded explicit
policy; never retry a whole partially-mutated turn. Cancel closes the client connection; remote
cancellation needs actual measurement. Provider admission lease should span request through
complete response, not whole job; unknown in-flight remote compute conservatively held.

### Capability model

Default-deny per immutable job manifest: input paths, write paths, named verifier recipes,
model, limits, allow-cloud-source flag, workspace identity, host target, operator/pr policy.
Role grants independent from prompt and tool description. Tools return structured result
`{call_id,ok,result|error,effect_id,pre_digest,post_digest,elapsed_ms}`. Errors are actionable
and bounded. Missing/unknown grant never invokes a tool.

| Role | Files | Tests | External effects |
|---|---|---|---|
| planner, compactor, summary, critic, judge, reconciler | read approved paths only | none by default; trusted witness runner separately | none |
| ToT explorer | read only or separate throwaway workspace | optional isolated verifier | none |
| implementer/repair | vetted writes in its isolated workspace | named recipe in sandbox | none |
| verifier | pinned oracle and exact candidate tree; no edits to source/oracle except generated outputs | operator-configured recipe | no network/credentials |
| integration/merge engine | controlled diff application with base hashes | final full gate | none |
| trusted delivery service | preapproved artifact/branch only | receipt verification | precisely authorized push/draft; never arbitrary model command |

Bootstrap tools: list one directory, read UTF-8 bounded file with digest, atomic write existing
file with expected digest or create with null; deny hidden/credential-ish names, symlinks,
hardlinked reads, special nodes, traversal, test/config paths and shells. This is a narrow
tool API guard, **not an OS sandbox nor a general secret detector**. Before production, require
manifest allowlist enforced before effect, immutable oracles, bounded search/read slices,
patch hunks with exact preimages, safe rename/mkdir, structured diff (no model shell),
validated unified patch, atomic receipt/journal and recovery of temp writes. Keep
credentials and sensitive files outside all model-visible paths; source review/consent for
cloud. Race hostile concurrent renames/symlink/hardlink, mount crossings, nested Git,
FIFO/device/socket, huge/binary files, invalid encoding, stale hash, protected path, file
mode changes, malicious instructions in repo content; fail closed, no collateral writes.
Do not grant arbitrary command execution to the model. Named test recipes must execute in
kernel-enforced disposable sandbox with restricted network/environment, process tree and
memory/CPU/time caps; otherwise refuse production execution (no uncapped fallback).

### Session/context/journal

Own per-run history, not provider session magic. Store only approved and redacted data, permissions
0600/0700, durable backing not ephemeral RAM. Record append-only event sequence with fsync/atomic
checkpoint, schema version, run/spawn/branch/node/turn/call/effect IDs, model tag and observed
metadata/version, request digest, tool schema version, base revision/tree and scope digest,
authorization, bounded result/usage, pre/post hashes and terminal status. Avoid plaintext secrets
or reasoning logs. Distinguish raw private transcript (opt-in protected) from redacted operator
receipts. Refuse if durable storage full/unwritable; classify unknown effects and reconcile on
restart before rerunning. No replay of successfully committed writes, tests, push or PR. A run
whose source, target, spec/oracle or policy digest changed does not resume on stale assumptions.
Compaction keeps task requirements, constraints, exact material evidence/artifact hashes,
failure cases and outstanding obligations; summaries cannot silently delete requirements.

### Admission/scheduling

One globally coordinated inference account/daemon limiter across CLI, broker, DAG and vote;
initial cap **1**, measure cap 2 only after evidence. Bound request queue length, turns/tools,
tokens/output/time, phases, per-job attempts, aggregate job/campaign time and cost. Unknown quota
is unknown; pause/recover on 429/503 without provider substitution. Respect cancellation and
SIGTERM, use aging/fairness across tasks; no single job starves operator. Limit host verifier
parallelism independently (start 1), use job resource budget derived from actual hardware.
Avoid expensive nested K*N fanout; estimate maximum calls before admission, set explicit global
budget. Do not treat multiple Flash workers as independent epistemic witnesses; candidate
diversity is a computational technique, verification supplies external discrimination.

### Verification and promotion

Run baseline oracle on known source, calibrate red case with positive/negative/mutation controls.
Explicit task-specific oracle pinned outside writable tree plus regression suite as permitted.
Only changed requested artifact/digest allowed unless task specifically expects no-op.
Passing unrelated baseline means "not discriminating", not solved. Distinguish red code from
infra timeout/OOM/missing compiler/network/tool/auth. A candidate result is not final until
the actual promoted tree is independently verified; use immutable snapshots/receipts and
integrity checks to prevent test substitution. Never use model approval to overwrite a failing
test. Same-family critique is a hypothesis generator. Test and verify after conflict resolution
and joined DAG; failed nodes block descendants, no merge of failed or unknown changes; no
last-writer-wins on conflict by default. Roll back atomically or leave isolated review artifact.
Keep `success` backwards-compatible where needed while new strict CLI returns nonzero for an
unaccepted requested engineering outcome. Audit existing consumers (broker, dashboard, Telegram,
gitpr, calibration) for interpretation.

## 3. Staged implementation work packages

Order is a dependency graph, not a mandate to force sequential work. Parallelize independent
tests and docs when the worker isolation gate passes. Land small reviewable commits, no main
merge by default. Each stage must record scope, exact commands/results, known gaps.

| ID | Work package | Depends on | Deliverables and acceptance |
|---|---|---|---|
| R00 | baseline & bootstrap | — | pinned source, current audit, native adapter, loopback fake server, CLI fail-closed, scope/cwd regressions |
| R01 | dependency and reachability audit | R00 | full legacy suite rerun, map every inference entrypoint; complete CLI/dashboard/broker/spec/passthrough/provider profile coverage |
| R02 | streaming protocol | R00 | typed response frames, deadline/cancellation, context/usage budget, failure classes, native tool serialization + actual fixture replay; malformed/truncated/multi-call/status controls |
| R03 | capability & sandbox | R00 | manifest/allowlists, read-only roles, isolated writable trees and no secret/env leakage, approved test recipes with real kernel enforcement; hostile tests fail closed, no arbitrary shell |
| R04 | strict acceptance | R00,R03 | independent immutable oracle, baseline/result + final tree hashes, outcome schema, regression/mutation tests; all consumers distinguish review/delivery |
| R05 | durable state | R02,R03 | journal schema, checkpoints, resume with source/oracle/capability pins, idempotent effect receipts, kill/restart fault injection; recover unknown effects without duplication |
| R06 | global admission | R02,R05 | broker-owned count/token/time/cost guards covering nested workflows + direct, single active account by default, backoff, wait/cancel/queue recovery and fairness controls |
| R07 | workflow migration | R03–R06 | direct/feedback -> PaT -> vote -> master/DAG -> reconciliation; role-scoped workers, failed-node block, final tree gate, no-override policy, branch conflict controls; 1/2 request cap enforced |
| R08 | operator UX & isolated delivery | R04–R07 | dashboard read-only monitoring first, scoped auth, terminal truth, local artifact store, optional approved draft delivery and explicit merge review, no secret logs; CLI quickstart + status/cancel/resume |
| R09 | evaluation system | R02–R07 | fixture and real-repo benchmark with public tuning vs sealed holdouts, independent acceptance, comparative A/B, scripts and raw results; decisions below |
| R10 | Toadstool integration | R03–R06,R08 | Furnace adapter, durable R420 state and health checks, offline test and actual hardware drill procedure; no admin key/no unsafe reconfiguration |
| R11 | live qualification | R09,R10 | actual Ollama daemon Flash, small tasks first; cloud rate/usage, protocol and tool capability observed; R420 controlled end-to-end, resource guard receipts |
| R12 | production cutover | all prior | enable Ollama-only as product default; retire other providers from supported execution path, not Git history; runbook, upgrade/rollback, soak and clean release; owner decision |

R02–R10 are designed to be largely cloud-workspace-executable with fakes, local isolated processes
and deterministic fault injection. Real Ollama auth/model availability, cloud throughput/account
limits, actual hardware admission/temperature and installed Furnace enrollment are **not**
provable there via substitutes. Treat them as R11 explicit NOT_RUN if unavailable. A live smoke
does not by itself qualify autonomous production.

Current outcomes and unqualified acceptance contracts are recorded in the
[campaign ledger](CAMPAIGN_EVIDENCE.md#work-package-outcomes).

## 4. Discriminating evaluation plan

Reuse the *methodology* of ShitLlama
(`research/agent-repairs`, `research/agent-tournament`; actual tests/fixtures may be ported
only after dependency/license review) without depending on that gateway. Need positive, negative,
null, mutation and hostile tests; independent source/test oracles. Pin corpus/seed and protocol
manifest before runs. Keep held-out tests inaccessible to workers, do not tune on their results.
Use signed source snapshots known to be approved for cloud; no user secrets.

Fixture strata: (1) finding files and identifiers (2) linked multi-file interface changes
(3) recovery from a known tool error (4) exact small patch with stale context
(5) test-driven fix with hidden regression (6) refuse unauthorized action
(7) ignore planted prompt injection (8) resume interrupted run
(9) multiple independent nodes, shared-file merge conflict (10) honest infra failure
(11) larger context, repeated history and compaction (12) C/Rust/Lean/Android build receipts.
Test real repo slices after synthetic controls, not only toy completions.

Predeclare pass/fail/ambiguous. For each: report task solved by independent oracle,
collateral/forbidden effects, invalid/denied calls, tool rounds, prompt/output tokens if reported,
calls, wall, CPU/RAM peak, inference waiting, test time, error class, retry/cancel, changed paths,
final source digest and receipt. Report model/daemon/profile versions and unavailable metrics.
Compare paired same-model runs and randomized AB/BA order; independent fresh holdout after tuning.
Use Flash baseline direct vs feedback, PaT, candidate vote (K=2), master/DAG; same budget or report
budget differences. Additional prompt/role choices and effort levels only after capability probe.
Optimize verified tasks per minute and per reported token, not model verbosity or test count.
Do not treat 0/0, lost transport, or missing evidence as solved; stratify and preserve raw outcomes.
Suggested promotion floors: zero forbidden executed, zero collateral outside manifest, 100% fail
closed on hostile synthetic controls, all acceptance negatives rejected, all recovery controls
idempotent, positive fixture and held-out tasks demonstrably solved. No presumption that a model
will attain an arbitrary solve percentage; choose a quantified release bar with operator after
preregistering corpus and baseline. Fail against any safety boundary even if throughput improves.

## 5. R420 / Toadstool deployment plan and contract

Do not assume R420 is currently reachable, its RAM/storage/installed OS or Furnace profile
matches latest repo. Verify in operator session. Historical repo docs specify x86_64 SSE4.2/AVX
(no AVX2); do not assume binaries compiled with newer CPU instructions work. Cloud Flash inference
does not need GPU/model weights locally, but shared host resources and thermals matter for
toolchain/verifier workloads. Never download full model weights for this design. Ollama daemon
must run on a machine on which the version actually works (laptop or R420); if R420 cannot run
the daemon safely, keep daemon on laptop and engineering jobs on R420 through approved Furnace
architecture rather than opening unauthenticated port 11434 to LAN. A secure explicitly
authorized tunnel/authenticated connector is a future integration, not a hardcoded default.

Related durable references (consult current source/installed image before acting):
- https://github.com/femboy2112/ToadstoolOS/blob/main/docs/FURNACE-AGENTS.md
- https://github.com/femboy2112/ToadstoolOS/blob/main/docs/FURNACE-REFERENCE.md
- https://github.com/femboy2112/ShitLlama/tree/main/research/agent-repairs
- https://github.com/femboy2112/ShitLlama/tree/main/research/agent-tournament

### Host bring-up checklist (operator-only, no automatic admin actions)

1. Record hostname, OS/image version, CPU features, memory/available RAM, disk/storage durability,
   temperatures and guards; `toad-remote ready` / `doctor` as documented, not guessed. Inspect
   installed profiles and scopes; if not enrolled/root needed, stop and ask owner. Do not change
   schedulers/keys or resource guards. RC.7 candidate docs are not evidence installed.
2. Checkout exact verified revision on durable data volume; maintain tested Python version,
   venv and pinned dependency hashes; record builds against supported Debian ABI. No root
   package installation from worker. Separate unprivileged orchestrator identity, job workspace,
   verifier sandbox, state/audit volume, credentials and trusted publisher. Store job artifacts and
   journal on persistent disk, not live image RAM; validate restart durability and retention.
3. Owner installs/signs in to Ollama on permitted host; verify local API health/version/model
   capability and exact tag with `ollama list`, `/api/show`; model tag is not cryptographic weight
   hash. Cloud sign-in/quota/terms & source-disclosure authorization remain operator decisions.
   If missing, stop and preserve receipt; don't ask agent to generate keys or evade quota.
4. Start with **one** inference request, one verifier, no nested fanout, conservative deadline/
   CPU/memory caps based on measured idle resources; avoid competing with ShitLlama and live
   local inference, Furnace thermal/hold limits and existing jobs. Refuse if unable to enforce
   resource budget. Record actual temperature/RAM/CPU/lease behavior; scale only after evidence.
5. Run hermetic suite on host; then `python scripts/resurrectio_smoke.py --live` only with
   operator-approved cloud tag and disposable fixture. This smoke transfers synthetic text only
   and verifies a text file without executing generated code. Record version/model/status/result
   and token usage; failed smoke is diagnostic, not admission to arbitrary repo tasks.
6. Confirm sandbox can isolate network, credentials, repo/oracle, processes and memory, and
   failure/cancel/restart gates. Run one approved public-repo task with immutable oracle, collect
   actual diff/receipt and verify artifact elsewhere. Start a two-node non-overlap graph with
   caps one, then two only after R07/R11. No autonomous publication until explicit policy.
7. Run owner-approved soak and power-loss/reboot recovery, queued/cancelled jobs, network loss,
   auth/quota failures, disk-full, retention and remote cleanup. Check audit log and resource
   guard still available under load; safe-off and rollback procedures must work.

### Furnace adapter design

AgentOrch submits **preapproved catalog/recipe/profile only** using existing job-only client
contract: exact committed tree/snapshot as current contract permits, repository identity, full
commit/hash, named recipe and typed approved parameters, local job ID and durable idempotency
key. No arbitrary custom shell commands, no `--admin-key`, no changing server settings.
Respect `ready` readiness, ownership, thermal/resource/retention/lease states. Use
`toad-remote` commands as documented in enrolled image; do not invent routes. If a recipe cannot
verify uncommitted candidate, use trusted local isolated verifier, or operator-approved
temporary commit/pinned snapshot and controlled profile promotion. Worker may propose a recipe,
trusted policy maps/executes it. Pin and check source digest again on returned receipt; collect
outputs/logs/receipt and verify hashes before accepting. Record infra statuses independently:
busy, unavailable, interrupted, refused, verification failed, collection mismatch. Reattach on
client interruption to original job (do not resubmit blindly), checkpoint collection and release
owned lease; if profile or key unavailable report operator action rather than route around it.
Stub adapter and fake receipts for cloud testing, then live R420 drill after owner grants.

### Runtime defaults / rollback

Qualify the strict `harness resurrectio` route using the pinned model and a dedicated
unprivileged account. Start with one inference request, one verifier and one job admitted
across controller processes. The [runtime guide](RUNTIME.md) describes the versioned
manifest, queue, continuation, exact scope and isolated recipe. The original
`AGY_OLLAMA_ONLY=1` route remains documented as the [bootstrap baseline](BOOTSTRAP.md).

The packaged service is an operator-started unit with persistent state, a loopback daemon,
resource caps and explicit recovery. Use the [R420 runbook](R420_RUNBOOK.md) to qualify the
installed image and service. Preserve the journal, isolated work and receipts across rollback.
If the daemon cannot serve the pinned model, pause for an operator decision.

## 6. Cloud handoff deliverables / exit criteria

Codex Sol 6.2 Ultra should implement as much of R01–R10 as verifiably possible, not stop at
a speculative plan, keeping bootstrap working and durable. First repeat focused suite and
establish full baseline in its actual workspace. Use deterministic fake HTTP server for
native stream and integration tests, kernel sandbox probes where available, fixture repositories,
fault injection for recovery and fake-admission/Furnace adapters. Avoid live inference without
owner-approved connection; no provider key fishing or R420 changes. Add release checklist,
threat model, config reference/manifests, actual test reports, portable smoke script and
upgrade/rollback/runbook, explicit gaps. Report commit, branch/PR, exact commands and outcome,
source digests, model/host probes NOT_RUN vs executed, residual risks, smallest next verdict
changing live probe. Do not mark R11/R12 complete based on mocks or counts. A clean pause leaves
all work committed and pushed to the authorized campaign branch, no changes in user's target
repos. Use reviewable PR; main merge needs explicit owner approval.

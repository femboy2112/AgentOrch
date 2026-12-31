# RESURRECTIO bootstrap: evidence and operator handoff

Read [operation roadmap](OPERATION_RESURRECTIO.md) first. This is a staged initial implementation,
not a finished agent runtime or production sandbox. Historical baseline `4a27041`, worktree
reconstructed from GitHub tree (357/357 verified blob hashes; direct clone failed TLS in this
environment). No actual Ollama server or account connected here. No R420 operation performed.

## Implemented

- Native `OllamaAgent` adapter over existing supervised process handling. Python isolated
  subprocess; literal loopback HTTP native NDJSON, no third-party CLI, no proxy or redirect.
  Pin `deepseek-v4.1-flash:1214-cloud`; `/api/tags` discovery; usage remains unknown if absent.
  Preserve thinking/tool result context in memory and suppress thinking progress logs.
- Validate complete stream before any effect. Bounded calls, turns, bytes, per-request timeout
  and existing supervisor. No blind whole-turn retries. Read-only is default, writer role
  explicitly granted by harness in feedback/vote. Bounded list/read/write with directory-fd
  traversal, no-follow, SHA-256 precondition and atomic writes. No arbitrary shell, patch
  application, directory creation, test execution inside model tool loop or publication.
- `AGY_OLLAMA_ONLY=1` bootstrap refuses other providers and restricts `harness` to
  `do --direct`, `runs`, `show`. Only feedback, vote (at most two serial candidates),
  and read-only master plan-only supported; legacy provider paths outside profile are preserved
  for regression/rollback. Standalone historical CLI refused in profile. Legacy benchmark substitution is refused and bootstrap runs do not train the historical calibration ledger. No broker, PR, automated
  reconciliation, setup, remote notifications or web search in profile. No process-global or
  cross-process Ollama scheduler yet.
- Bootstrap feedback/vote require operator verifier and explicit target directory, discriminating
  red non-infrastructure baseline, passing final-tree check, changed artifact and existing path
  policy. Failed/green-baseline/no-op work returns nonzero/not_accepted; verified fixture result is
  `fixture_verified_review_required` not automatic acceptance. Malformed/degraded plan fails
  review. Existing legacy CLI success semantics otherwise remain intact.
- Graph regression: actual worker cwd assigned after construction for draft, ToT, judge, critic
  and summary; exploratory roles read-only requested. Fallback wrapper explicit cwd/role/read-only
  wins after base hook. Important: legacy non-Codex adapters may not enforce role isolation; only
  Ollama native tool grants enforce this bootstrap's read/write table.

## What ran

```sh
python -m compileall -q agy_orchestrator harness dashboard scripts tests
python -m unittest discover -s tests -p test_resurrectio_bootstrap.py -v
AGY_OLLAMA_ONLY=1 python -m harness serve   # expected nonzero (disabled)
AGY_OLLAMA_ONLY=1 python -m harness do no --mode feedback --out-dir /tmp \
  --test-cmd true --generator codex --direct  # expected nonzero (provider refused)
```

14 focused tests passed (7.8 s observed on cloud host): fake HTTP daemon + actual child worker
red-to-green, verifier failure, green baseline pre-model refusal, plan-only attempted write refused,
two isolated vote candidates and final base recheck, operator live-smoke wrapper against a fake daemon, graph physical child cwd regression,
fallback hook-role/cwd/read-only propagation, discovery/default role/no fabricated usage,
mixed-provider refusal, workspace traversal/symlink/protection/stale hash and unauthorized tool
rejection, streamed thinking/tool-history roundtrip, truncated turn with no effect, malformed
batch with no effect. Compileall passed; both CLI negative controls returned 1.
Smoke wrapper without --live refused with exit 2. No model calls to real Ollama. Historical full pytest suite was NOT_RUN (pytest absent here).
Rerun on Codex workspace, install dev deps only through available approved package route. Don't
present these fixture checks as security proof or a benchmark of Flash.

## Live smoke (owner approval, synthetic data only)

Ensure daemon/version and cloud tag availability on a permitted host. Model may be remote;
only synthetic data is sent in this smoke. Do not launch production work, install/configure
services, or provide root/admin keys from this command.

```sh
ollama list
python scripts/resurrectio_smoke.py --live
```

The script creates a disposable directory, sets bootstrap profile and invokes feedback with a
fixed verifier reading text only. Run artifacts stay in AgentOrch runs directory. Review exact
diff/receipt. No generated code invoked. Missing daemon/auth/quota/capability is a live blocker,
not grounds to use another provider. For larger work, wait for R03 sandbox + R04 oracle gates.

## Boundaries / known debt

- Bootstrap tool scope guard is not OS isolation; assumes exclusively owned workspace and no
  hostile concurrent renames/mount changes. Path name denials do not detect arbitrary secrets.
  Never use with credentials/private source without owner consent. Parent harness snapshots/logs
  need independent redaction/isolation audit. The legacy verifier executes operator shell commands,
  potentially generated code; do not run untrusted code on a credentialed or unsandboxed host.
- Model may stream partial tool argument forms not yet implemented. Only complete structured
  native objects accepted; actual Flash protocol/usage/availability unknown. Error/status
  classification, schema repair/capability discovery, hard total budget, persisted journal,
  token/cost/account admission and remote cancellation still work packages.
- Graph workspace regression fixed in observed paths, not universal merge correctness. Failed
  node promotion, conflict fallback, rollback, final aggregate verify and graph checkpoint
  invariants still R07; graph execution disabled in Ollama profile. Existing legacy providers
  retained as historical rollback; no production cutover yet. Product default unchanged
  without env opt-in. New tools do not make model approval independent evidence.
- Explicit hard sandbox, immutable per-task verifier, read allowlist, typed recipe interface,
  secure data/credentials, phase qualification, R420 deployment/leases and durable state still
  open. No unattended autonomous work or automatic merge.
- No full historical pytest suite rerun here. Public repository license TBD.

## Codex Sol 6.2 Ultra continuation

Fetch the RESURRECTIO branch/PR from the owner, read AGENTS.md plus both docs in this directory,
verify HEAD, clean worktree and baseline. Execute R01–R10 in dependency order, preserving hard
profile restrictions until tests prove the next capability. Use actual tests, not plans alone.
Focus on isolated model-facing tool/runtime, kernel-enforced verifier sandbox and durable
receipt/admission contracts before enabling master/broker; then migrate workflows and operator
UI, performance-calibration harness and Furnace adapter. Run old suite as well as focused
unittest; add negative/mutation/restart/fault-injection/held-out tests. Build portable R420
runbook and synthetic smoke. No live hardware/admin keys/auth changes or real model requests
unless explicitly allowed and actually reachable. Record all NOT_RUN separately from passed,
no phantom tests. Commit and push clean, reviewable changes to campaign branch; no unauthorized
main merge. Report exact remaining R420 operator probes and bring-up steps.

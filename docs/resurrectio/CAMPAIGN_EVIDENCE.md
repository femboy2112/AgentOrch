# RESURRECTIO campaign evidence

Cloud verification on December 30, 2026 used the clean AgentOrch draft branch
`resurrectio/bootstrap` at `8512bc470a6c3f5c67c66939631f76a2068fc14a` as a detached
baseline. Draft PR [#95](https://github.com/femboy2112/AgentOrch/pull/95) targeted `main`.
The current ToadstoolOS checkout and its remote `main` both resolved to
`ef6c3395c725ed146de6e5d46144a1dfeabd8288`. The ToadstoolOS checkout was clean.

## Work package outcomes

| Package | Cloud evidence | Remaining acceptance |
| --- | --- | --- |
| R00 baseline | Exact branch pin, compileall, all 14 bootstrap controls and a complete baseline pytest run | Historical failures below remain outside the strict route |
| R01 reachability | One Ollama-native strict module and console entry point, recorded historical surface audit | Historical provider commands remain available outside the strict runtime. Cutover is R12 |
| R02 protocol | Native version/tags/show, bounded NDJSON, deadlines, cancellation, complete batch validation, tool receipts, usage and bounded repair. Nine loopback fixtures cover errors and framing | Actual Flash dialect, optional context capabilities, quota and remote cancellation |
| R03 isolation | Exact per-role grants, private committed projection, Bubblewrap attestations, read-only mount, seccomp, fresh PID/network namespaces and host-side time, memory and output limits | Target OS binary compatibility and installed-kernel controls. The trust boundary includes dedicated runtime identity and curated source |
| R04 acceptance | External pinned stdio vectors, discriminating red baseline, final independent verification and artifact digest validation on status. Negative controls include no-op, overfit and process exit zero | Supported oracle is bounded Python stdio over the approved source projection. Broader language and repository-native regression recipes await qualification |
| R05 durable state | Private SQLite journal, durable intent and recovery, idempotent writes, phase checkpoints, artifact integrity, hard-kill fault injection | Physical power-loss and storage-full drills. Local staged files and journals are retained for operator recovery |
| R06 admission | Cross-process/account-wide lock, one active inference and verifier, ordered bounded wait, cooldown and uncertain-effect quarantine, durable pending queue | Actual remote recovery, cost/quota measurement and any concurrency above one |
| R07 workflows | Direct, feedback, serial vote, disjoint operator-defined graph with dependency blocking and joined rechecks, optional read-only critique. One strict local queue worker | Autonomous plan synthesis, PaT escalation, shared-write graph reconciliation, and migration of historical broker workflows |
| R08 operation | Local status/events, run/queue/work/cancel/resume, protected and independently validated review artifacts | Authenticated dashboard, automated review publication and multi-service broker are outside the qualified surface |
| R09 evaluation | Eight reproducible scripted trials, two public tuning repositories, adversarial and mutation controls, sealed synthetic holdout generator and red calibrations | Live holdout solves, paired Flash comparisons, real-repository benchmarks and promotion throughput targets |
| R10 Toadstool | Current scoped client/server wire replay including lost submit response, exact source and checked collection. Resource-capped operator unit, offline preflight and recovery runbook | Running installed image, enrollment, thermal/lease checks, physical receipts and durable volume |
| R11 live qualification | `NOT_RUN` | Real Ollama/Flash and R420/Furnace require owner-approved access and the [operator checklist](R420_RUNBOOK.md) |
| R12 production cutover | `NOT_RUN` | Soak, live rollback and owner decision |

## Source identities

| Commit | Scope |
| --- | --- |
| `8512bc470a6c3f5c67c66939631f76a2068fc14a` | Requested clean start |
| `449c7b8a4aacc1ffc587ed7a7e646de91d2ab006` | Strict Ollama transport, discovery and entry point inventory |
| `c3b0b1c192ec2952f9703ff95032c34b05c6904e` | Scoped Furnace client, recovery and verification |
| `0e58cc6dfe6702038d33e05256d03df520745cc4` | R420 preflight, service, synthetic work and replay harness |
| `9b2eec322f88b2c084e718d476d3304e7cd8b504` | Operator-defined master graph |
| `df77927e3b4b93ea77e6980a0ca93d3de56cff51` | Strict runtime, isolation, verification, SQLite state, workflows and admission |
| `718557c0427cb9015e1d6f230b7ab24862dc368f` | Held-out generator and reproducible Furnace smoke fixtures. Clean replay and final suite source |
| `031dbba4ef1983375c328ba2c0d4a6a36389526d` | Preserved raw clean replay and holdout evidence |

## Baseline and legacy comparison

Python 3.12.14, pytest 9.2.0, psutil 7.2.2, FastAPI 0.170.8, HTTPX 0.29.0,
Bubblewrap 0.12.0, Linux x86-64. The managed Cloud PID 1 was `tail`. The legacy tests
that poll process IDs can see dead, unreaped descendants. No unrelated processes or host
configuration were changed.

```sh
git ls-remote https://github.com/femboy2112/AgentOrch.git refs/heads/resurrectio/bootstrap
git status --short --branch
git rev-parse HEAD
git worktree add --detach /workspace/femboy2112/AgentOrch-baseline 8512bc470a6c3f5c67c66939631f76a2068fc14a
python -m compileall -q agy_orchestrator harness dashboard scripts tests
python -m unittest discover -s tests -p test_resurrectio_bootstrap.py -v
python -m venv /workspace/femboy2112/agentorch-dev
/workspace/femboy2112/agentorch-dev/bin/python -m pip install '.[dev]'
/workspace/femboy2112/agentorch-dev/bin/python -m pip install psutil
/workspace/femboy2112/agentorch-dev/bin/python -m pytest -q
```

The initial development extras installed successfully. The first pytest invocation stopped
during collection because the historical computer-use tests import `psutil`, which is absent
from the extras. Installing it in the isolated development venv enabled the full run.
The baseline compiled and passed 14 bootstrap tests in 6.746 s. Baseline pytest exited 1
with **2,562 passed, 10 failed, 11 skipped and 8 xfailed** in 242.53 s.

The ten inherited failures were:

- `test_agent_timeout.py::test_timeout_reaps_whole_process_group_not_just_child`
- `test_computer_use_browser.py::test_b4_prior_computer_use_suite_pass_count_stays_exact`
- `test_computer_use_capability.py::test_missing_gi_via_monkeypatch_reports_atspi_false_degraded_functional`
- `test_computer_use_hardenings.py::test_h2_killable_tree_reaps_grandchild`
- `test_computer_use_process.py::test_killable_tree_reaps_grandchild`
- `test_computer_use_process.py::test_killable_tree_multiple_grandchildren_and_orphans`
- `test_computer_use_realgui.py::test_invariant_f_prior_suite_remains_green`
- `test_fuzz_agent_core.py::test_cancellation_reaps_grandchild`
- `test_issue61_verifier_process_group.py::test_timeout_reaps_grandchild`
- `test_worker_death_cascade.py::test_pdeathsig_kills_worker_when_orchestrator_is_sigkilled`

An interim full regression run recorded the same ten plus
`test_telegram_track.py::test_track_rejects_non_whitelisted_user`. Its failing assertion
included messages for a different, whitelisted fixture user. An immediate module rerun
passed 25/25 on both baseline and campaign. The strict route does not call Telegram.
The final full-suite result is recorded below.

## Final cloud checks

```sh
python -m compileall -q agy_orchestrator harness dashboard scripts tests
python -m unittest discover -s tests -p test_resurrectio_bootstrap.py -v
AGY_TOADSTOOL_CHECKOUT=/workspace/femboy2112/toadstoolos python -m unittest discover -s tests -p 'test_resurrectio_*.py' -v
AGY_TOADSTOOL_CHECKOUT=/workspace/femboy2112/toadstoolos /workspace/femboy2112/agentorch-dev/bin/python -m pytest -q
git diff --check
```

Compileall exited 0. The required bootstrap rerun passed 14/14 in 7.169 s. The full
campaign-focused unittest discovery passed **64/64** in 26.799 s with the opt-in upstream
Furnace wire replay enabled. A fresh no-dependency wheel install ran
`harness resurrectio --state-dir /workspace/femboy2112/resurrectio-package-state doctor`
and returned `sandbox: ready`. The clean replay passed **8/8** at `718557c` in
496.350–1277.535 ms per trial. Its preserved raw report hashes to
`e4ee9e2c90956c0fef8959a1fd99958ca2cd73cdd2f580f7999ba32369e1d48e`.

Final pytest exited 1 with **2,612 passed, 10 failed, 11 skipped, 8 xfailed and
31 subtests passed** in 256.74 s. The sorted-by-suite failure list was identical to the
pinned baseline, and the interim Telegram failure did not recur. Ruff passed on the new
and changed Python modules outside the three inherited import-order findings in
`harness/cli.py`. The bootstrap smoke script and bootstrap test module also have inherited
import-order findings.

Full run logs remain under `/workspace/femboy2112` in the campaign workspace.

| Log | SHA-256 |
| --- | --- |
| `resurrectio-baseline-pytest.log` | `79f64f2412df0383f01369ee1ea89f53d834989729bcabc6ee441991bc6b59b0` |
| `resurrectio-final-pytest.log` | `f5251e15605ee681947f6181a537dfb9ef427a221207ba294d9a489b4136986c` |
| `resurrectio-final-focused.log` | `ba5449b3defca5c775a8daf518767f442f97c229ad0077524eff81507f8e4e4b` |
| `resurrectio-final-bootstrap.log` | `04f7266aeee2d2c8a9226c534289eead3384ec2f7d6a8694f3eeb041577df4bb` |

The offline Furnace replay used the pinned actual client and server with a fake transport
and stand-in host guard/systemd; it recovered the original job after a dropped submit reply
and verified one checked collection. Physical SSH, installed Furnace, lease, thermals, hardware
recovery and administrative access were **NOT_RUN**. `doctor` exercised the actual cloud
kernel sandbox. The deployment preflight rejected the Cloud overlay for durable service state
as expected. Real Ollama discovery, authentication, cloud tag availability, model generation,
account quotas, remote cancellation and model throughput were **NOT_RUN**. No weights were
downloaded. See [Furnace evidence](FURNACE_ADAPTER.md) and [evaluation evidence](EVALUATION.md).

## Mint controller qualification · 2026-12-30

One separately approved synthetic normalization task ran through the existing Ollama daemon with
`deepseek-v4.1-flash:1214-cloud` at AgentOrch `0c59b2b959515dc765f9c701d284af928fd70917`.
The exact package manifest SHA-256 was
`d20f001d28fa82cf4bb9c227e6c5ed880146cd53f5eb0757020f50f399df7abb`. It is a cloud-backed
tag. The three native turns kept the scope to the synthetic fixture. The journal reports 2,710
prompt tokens, 342 completion tokens and 3.601 s for the attempt.

The installed entry point on Mint returned `review_required`. Applying its artifact to an independent
checkout produced the same sealed tree, SHA-256
`cf811e9b1bd4196994408a4af47e7a12075fb0baefe61fd51edbb3efea78d5ec`. The independent
Bubblewrap oracle passed 0/3 on the red baseline and 3/3 on the patched tree. The receipt SHA-256 is
`f32da56587f150eff3da3a35efc6212ee17cd7cd54d246e13061a6e8dd366f2a`. A quiescent native SQLite
backup restored all 26 events and the original terminal status.

The subsequent verifier identity closure `fff8b390338b8cbfdb2cb08f0abd155a15a9111a`
checks trusted Mint executable and mounted library identity before reusing a verification or promoting
the artifact. It passed 80 strict focused checks in 80.786 s, eight scripted native trial controls,
and an installed-wheel doctor against the local filesystem and kernel. The strict log SHA-256 is
`211bd9e5852f2a434847d6c8f16b60202d85da4efcce0e94482c5f9982ae256e`. The live receipt belongs
to the earlier source. This source has no live Flash result.

The comparable short-path Mint legacy baseline `8512bc470a6c3f5c67c66939631f76a2068fc14a`
had 2,578 passes, three skips, eight xfails and two failures. The failures were Telegram tracking and
legacy worker preexec. The older long-path attempt also exceeded the Unix socket pathname limit.
The controller retained both records and the interrupted comparisons. The completed comparison on
exact `fff8b390338b8cbfdb2cb08f0abd155a15a9111a` used the same short paths and isolated environment.
It recorded 2,645 passes, three skips, eight xfails, 31 passing subtests and one failure
in 373.84 s. The sole failure was the same legacy worker preexec assertion at
`tests/test_worker_death_cascade.py:124`. The baseline Telegram failure did not recur in this run.
The strict source qualified with this inherited legacy failure still open. This comparison only
covers the exercised Mint setup. Baseline log SHA-256
`69df251540fa99d9eca7de9514798de168c61f2eff65969a0200e84f9966be73`.
Candidate log SHA-256 `4c26a6e0a99edcdda58e3b57f7c7bd02aa92d696957469e98d4b4c55328f342b`.

The synthetic patch also went through the local Furnace pipe fixture on the separate integration branch.
The original red and green IDs each recovered once after a deliberately lost submit response. Red finished
`task_failed`, and green finished `collected_review_required`. Physical job enrollment, installed remote
execution, production service activation and live NAS custody remain separate gates.

The deadline-aware integration candidate `d53fff221ed1edf27fae1fe7f3f24e2cc2e68c06` passed
32 Mint fixture checks against the proposed ToadstoolOS client and server
`c8a53f035002f313c7c054126af1abedf8678dfc`. Their exact focused gates covered 21 cases on Mint
and 225 cases on the R420. The joined fixture reused the same synthetic model patch through both
deadlines, with two checked receipts after deliberately lost replies. The red receipt was
`756da59c1d7815ba17d5eb8fb027c34596ec41fc106b9a448cb706ba519759bb` for `task_failed`.
The green receipt was `ced37b7e621566d74fd2f7e49ce7fe45215c9324b31eeefcba857b2eec498ac7`
for `collected_review_required`. One submission and one collection for each ID. These fixtures
used a simulated job principal and local pipes. Physical scope, image and custody require their own receipts.

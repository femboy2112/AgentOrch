# Deterministic replay and deployment evidence

Run from a reviewed AgentOrch checkout on unprivileged x86-64 Linux with the verifier sandbox.

```sh
python -m unittest discover -s tests -p test_resurrectio_deployment.py -v
python -m scripts.resurrectio_replay --output runs/resurrectio-replay-cloud-v3
```

Use a new output path for each replay. `report.json` records the checked-out revision, dirty
flag, fixture commit and oracle per trial, raw CLI output, journal events, promoted receipt,
scripted request count and usage, and measured wall and child CPU time. Child RSS is unavailable.
The replay invokes the strict CLI with isolated fixture admission state and an actual loopback
NDJSON server. It uses the production kernel verifier. The synthetic cases run before inference
on the pinned baseline and again on the candidate and promoted tree.

The preregistered fixture order is direct/feedback for line normalization and feedback/direct
for the inventory CLI repair. The inventory entrypoint imports a separately scoped file and
checks purchase, zero-quantity and return behavior. The model-facing file grants omit both
oracles. The negative controls are a no-op, an overfit mutation that passes just the first
vector, a write outside the task capability, and an incomplete tool turn. Each trial checks
the exact outcome and committed write set. Fixture solutions are scripted and the corpus is
public.

## Operator holdouts

Prepare a private holdout pack before tuning. Supply a local file containing exactly 32 bytes
from the operator's random source and use a new directory.

```sh
python -m scripts.resurrectio_holdout --seed-file "$HOLDOUT_SEED" --output "$HOLDOUT_PACK"
```

The pack contains two committed engineering tasks with different objectives from replay.
Reservation accounting clamps remaining capacity across bookings and returns. Work-queue ordering
must preserve the input order of equal-priority labels. Each task has seven independently
constructed oracle vectors with fixed boundary cases and operator-seeded cases. Each oracle lives
outside its source repository and manifest grants. `index.json` records the source commits and
manifest/oracle digests without copying the seed or vectors. Retain the private seed and exact
generator revision to reproduce the oracles. Approve the synthetic source and individual live
requests separately before running the indexed manifests. Keep pack results sealed until the
predeclared evaluation is complete. The fixture families and generator are reviewable source.
These tasks exercise the synthetic protocol and verifier; real-repository generalization requires
a separate corpus and run.

## Cloud observations

The first replay reached the strict CLI and exposed `Journal.record() got multiple values for
argument 'detail'`. It hit the journal's first status change before any inference request. The
failure was corrected and the 8-trial rerun returned 0 on a dirty campaign worktree at
`c3b0b1c192ec2952f9703ff95032c34b05c6904e`, with Python 3.12.14. The raw observed
report was `runs/resurrectio-replay-cloud-v3/report.json` with SHA-256
`f73ddc8ca9fd632187fa9ceab3c90515a4f0ef9a7c80b0bb43e8690e47c604dd`.

| Trial | Outcome | Requests | Run wall, ms |
|---|---|---:|---:|
| Line normalization, direct | `review_required` | 2 | 1239.411 |
| Line normalization, feedback | `review_required` | 2 | 1059.928 |
| Inventory repair, feedback | `review_required` | 2 | 1382.810 |
| Inventory repair, direct | `review_required` | 2 | 1305.754 |
| No-op | `failed` | 1 | 525.935 |
| Overfit first vector | `failed` | 2 | 831.668 |
| Unauthorized path | `failed` | 2 | 540.087 |
| Truncated tool turn | `unknown_effect` | 1 | 549.269 |

The four successful candidates required the same number of scripted inference requests. These
are single Cloud observations and give no estimate of Flash solve rate, throughput or suitable
concurrency. All source checkouts remained clean. The unauthorized path and incomplete stream
committed zero writes.

In the same Cloud workspace the first five deployment tests passed. Running
`python -m scripts.resurrectio_preflight --state-dir STATE --confirm-durable` with a private
directory on the workspace overlay returned 1 as expected. The real Bubblewrap sandbox probe,
cgroup v2 and platform checks passed. The overlay failed the deployment volume check.
`systemd-analyze --user verify deploy/resurrectio/agentorch-resurrectio@.service` returned 0
with a private temporary `XDG_RUNTIME_DIR`. The service instance and capped unit-context probe
are `NOT_RUN`. A direct R420 deployment, actual hardware timings, live Ollama/Flash, a sealed
model holdout and a comparative real-repository benchmark are `NOT_RUN`.

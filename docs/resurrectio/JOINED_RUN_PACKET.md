# One joined run: the packet for the owner's yes

**NOT RUN.** No cloud call, no Furnace job and no R420 contact has been made for this. Everything behind it is
fixture evidence. A yes covers this one run: one run ID, one job. It does not cover a second try.

The question, to be asked once every HOLD below is closed: **May `joined-live-1` run once, as this page says: one
synthetic task, at most 16 calls to `deepseek-v4.1-flash:1214-cloud` and one 60 s job on the R420?**

## What it does

A synthetic task: `main.py` prints `UNQUALIFIED` and must instead read one line, strip it, upper-case it and
print it after `RESURRECTIO `. It is one graph node whose candidate needs a Furnace job.

1. The graph checks the pinned oracle is red on the baseline, then one Flash session edits `main.py`.
2. The graph writes a proposal (profile `python-tests`, the changed file) and stops at `waiting_for_broker`.
3. The broker checks the proposal against the grant, records the intent, builds the commit "pinned base plus
   that file" and sends it once. Run again, it reads the job back and records the outcome.
4. On `resume` the graph checks the receipt, runs the pinned oracle on the same bytes and decides.

## The exact inputs

| Item | Value |
| --- | --- |
| run ID | `joined-live-1` |
| repository | `$BASE/joined/repo`, made by `scripts/resurrectio_fixture.py` |
| base commit | `daae36c48be24f5fd1c2b2e78b3ead47d6373059` (fixed git dates: the same on any machine) |
| files | `main.py` (read and write), `tests/test_main.py` (in the commit; the model cannot read it) |
| oracle SHA-256 | `da2b9de10786bd17475c01b4c73e82aefcbef420a6634cc8f322e10bc4df3ad2`, three vectors, outside the commit |
| model | `deepseek-v4.1-flash:1214-cloud` through the signed-in daemon on loopback |
| job | recipe `python-unittest`, `testdir=tests`, wall 60 s, grant count **1** |

The commit that is sent cannot be named in advance: it holds the model's `main.py`. The grant pins its base,
its repository, its one profile and the count. The bytes are not approved one by one. If that is not enough,
say no.

## Ceilings

- Model sessions: at most **2**. The second happens only if the first candidate is rejected.
- Chat calls: at most 8 per session, **16** in all. No call is retried. Each session also asks the daemon for
  its version, tags and model details.
- Output tokens requested: at most 2,048 per call and 16,384 per session, **32,768** in all.
- Reported tokens (prompt and output): the session stops past 98,304, **196,608** in all. The count is checked
  after a reply, so the last reply can pass it. Missing usage is recorded as unknown.
- Time: 150 s per session and **600 s** for the whole run from the first `run`, the job and your typing included.
- Money: no price is on record here. The calls count against the plan of the signed-in Ollama account. The token
  ceilings above are the only limit this code enforces.
- Furnace jobs: **one**. With count 1, a repair after a rejection is proposed but cannot be sent. Its session
  still runs, so a rejected first candidate can cost the second 8 calls.

## What leaves the laptop

- To Ollama Cloud, through the daemon: the fixed system prompt, the objective, the file name `main.py`, its
  contents when the model reads it, the tool results and the model's own earlier replies. Not the oracle, the
  project test, the grant, a path, a host name or a key.
- To the R420, over the job-only route: the committed tree (`main.py` as the model left it and
  `tests/test_main.py`), the job ID, the recipe, its parameter and the 60 s limit, then the usual status and
  collect requests. `collect --keep` leaves a result copy on the server until you remove it.
  If the R420's own automatic copies are on, the result also goes to the boot stick and to the R420's folder on
  the NAS.
- The daemon holds its own login. This run reads no Ollama key and passes none to any child.

## Before it can run (each one is a HOLD)

1. This work reviewed and on `main`.
2. RC.9 installed and running on the R420: RC.8 has no admission cutoff. Then the AgentOrch client pin moved to
   the client of that release, by the one reviewed change and under the five conditions in the
   [adapter notes](FURNACE_ADAPTER.md#the-client-pin-and-the-candidate-that-is-not-adopted). The pin is protected
   and has **not** been moved. Today the broker answers `reviewed_admission_cutoff_required` before it
   counts or records anything, and sends nothing.
3. The job-only Furnace principal enrolled, ownership enforced, `doctor` and `ready` passing. Job keys are gone
   after each restart, so this comes after the RC.9 one.
4. On the laptop: `doctor` and `scripts/resurrectio_preflight.py` pass, the daemon is signed in and lists the
   exact tag, and nothing else is using the daemon.
5. The R420 is up and the physical lab protocol is followed for that window.

## Commands

`BASE` and `STATE` are private directories on a durable local disk, outside any checkout: absolute, no links, no
`~`, and mounted. Make `BASE` yourself (`mkdir -m 700`). The broker refuses a state folder whose parent is missing,
or one that no longer holds an operation it has recorded.

```sh
python scripts/resurrectio_fixture.py --joined --id joined-live-1 --output "$BASE/joined"
python -m harness resurrectio --state-dir "$STATE" doctor
```

Write `$BASE/grant.json`, mode 0600. `principal` must be the output of `id -un`, `furnace_principal` the value
`doctor` of the Furnace client reports for the job key, `expires_at` 15 minutes ahead
(`$(( $(date +%s) + 900 ))`). Paths are absolute. `state_dir` is new and used for nothing else.

```json
{
  "schema": 1,
  "grant_id": "joined-live-1",
  "principal": "<local account>",
  "campaign": "joined-live-1",
  "furnace_principal": "<16 hex digits>",
  "client_checkout": "<reviewed ToadstoolOS checkout>",
  "state_dir": "<BASE>/furnace-state",
  "repository": "<BASE>/joined/repo",
  "commit": "daae36c48be24f5fd1c2b2e78b3ead47d6373059",
  "profile": "python-tests",
  "count": 1,
  "expires_at": 0
}
```

```sh
python -m harness resurrectio --state-dir "$STATE" run "$BASE/joined/task.json"      # waiting_for_broker
python -m harness resurrectio --state-dir "$STATE" broker step --grant "$BASE/grant.json" joined-live-1
# again while it says "waiting"; then, when it says "settled":
python -m harness resurrectio --state-dir "$STATE" resume joined-live-1
python -m harness resurrectio --state-dir "$STATE" status joined-live-1 --events
```

To stop: `broker revoke --grant ...` bars any further send. `broker cancel --grant ... joined-live-1` cancels
the sent job under its own ID. `cancel joined-live-1` ends the run.

## Stop rules

Stop, keep the state directories and report, with no second run, when any of these happens:

- a precondition fails, or the model, the client pin, the principal or the catalogue differs from the above;
- the run says `unknown_effect`, `blocked`, `interrupted` or `waiting_for_provider`;
- the broker answers anything but `waiting`, `settled` or `idle` (never run the fixture or `run` again to get
  round it);
- the status shows attempt 2: do not call the broker for it;
- the R420 drops, its guard acts, or the 600 s run deadline passes.

## How it is judged

**Green** needs all of: run status `review_required`; in `receipt.json` the node `normalize` is `verified`, its
job `collected_review_required` and its commit the one the broker recorded; exactly one job ID on the server;
`artifact.diff` changes `main.py` alone and reads sensibly to a person.

**Red** is a decided rejection: the job ran, and the job failed or the oracle said no. The run has no artifact.
That is a result about the model or the task, and it is recorded as it stands.

**Neither** is anything else (unknown, refused, cancelled, out of time). It says nothing about the candidate.

This run does **not** show NAS custody (the handoff records that custody is required; nothing in the joined
path checks it), cancellation on the real server, a restart of either machine, or the direct cloud route.

## Not in this packet: the direct cloud route

A manifest may say `"route": "ollama-cloud-direct"` instead of `"port"` ([runtime](RUNTIME.md)). It is off
unless written there, and it has only met a loopback stand-in: the model name it would send
(`deepseek-v4.1-flash:1214`) and the hosted `/api/show` answer are not confirmed against ollama.com. It needs
its own yes.

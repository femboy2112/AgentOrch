# One joined run: the packet for the owner's yes

**NOT RUN.** No cloud call, no Furnace job and no R420 contact has been made for this. Everything behind it is
fixture evidence. A yes covers this one run: one run ID, one job. It does not cover a second try.

The question, asked in these words everywhere, once every HOLD below is closed:

**May joined-live-1 run once? It sends one made-up file to Ollama Cloud, at most 16 calls, stops at 196,608 tokens
(the last reply can pass it), price not known, and runs one 60 s job on the R420. No second try. yes/no**

The controller runs this. The owner answers, and types nothing.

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
  after a reply, so the last reply of each session can pass it. Missing usage is recorded as unknown and adds
  nothing: if the replies name no count, only the call, byte and time limits hold.
- Time: 150 s per session and **600 s** for the whole run from the first `run`, the job included. Nobody types in it.
- Money: no price is on record here. The calls count against the plan of the signed-in Ollama account. This code
  enforces the calls, the time and the counted tokens above, and no amount of money.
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

1. This work reviewed and on `main`, and `--rehearse` green on that commit.
2. RC.9 installed and running on the R420: RC.8 has no admission cutoff. The controller reports it running since
   2027-01-02, built from `1396862bc769d78e1cdab13729f1bed94238822b`; `--check` asks the R420 itself. The
   AgentOrch client pin is moved to the client of that release by the [one commit written out](FURNACE_ADAPTER.md#the-one-commit-that-moves-the-pin),
   which is the one that wrote this line. This hold closes when that commit is on `main`, under the five conditions
   above it. On a checkout from before it the broker answers `reviewed_admission_cutoff_required` before it
   counts or records anything, and sends nothing.
3. The job-only Furnace principal enrolled, ownership enforced, `doctor` and `ready` passing. Job keys are gone
   after each restart, so this comes after the RC.9 one.
4. On the laptop: `doctor` and `scripts/resurrectio_preflight.py` pass, the daemon is signed in and lists the
   exact tag, and nothing else is using the daemon.
5. The R420 is up and the physical lab protocol is followed for that window.

## Commands

One script does it: `scripts/resurrectio_joined_run.py`. It needs one of three flags and starts nothing without one.

```sh
python scripts/resurrectio_joined_run.py --rehearse
python scripts/resurrectio_joined_run.py --check --base "$BASE" --client-checkout "$CLIENT" --image "$IMAGE" \
  --confirm reviewed --confirm durable-disk --confirm signed-in --confirm daemon-free --confirm lab-window
```

After the yes, the second command again with `--live` in place of `--check`.

- `--rehearse` is the same code over the test fixtures: a scripted model on loopback and a stand-in for the client and
  the R420. No network. It shows the sequence, and nothing about the cloud, the real client or her. Run on
  the laptop on 2027-01-01 at 03a5269: exit 0, `green_unread`, two scripted model calls, one stand-in job.
- `--check` needs every `--confirm`, or she is not asked. It closes the holds before the owner is asked. It sends the R420 `doctor` and `ready`, asks the local daemon
  for its tags and starts nothing. Run it as often as needed.
- `--live` makes the same checks again and starts only if all of them pass: fixture, grant, `run`, `broker step` every
  5 s until it is settled, `resume`, verdict. A check that holds costs no call, no job and no yes.

`BASE` is a new private directory (`mkdir -m 700`) on a durable local disk, outside any checkout: absolute, no links,
no `~`, and mounted. `CLIENT` is a clean ToadstoolOS checkout at the pinned commit. `IMAGE` is the full commit the
installed release was built from; she must report the same one.

The script checks: this checkout is clean and on `origin/main` as last fetched, platform, disk, sandbox, paths, the
inputs and ceilings above against the code, the daemon lists the exact tag and no earlier call hangs, the client pin has
the cutoff, the job-only key, ownership, the catalogue, readiness, her image. It **cannot** see what `--confirm` names:
that is the controller's word, and is printed as that.

It writes `$BASE/grant.json` itself, mode 0600: this account, the principal `doctor` reported, campaign and grant ID
`joined-live-1`, the base commit above, profile `python-tests`, `count` 1, expiry 15 minutes ahead. It refuses a `BASE`
that holds anything of an earlier run. At the start it also leaves `joined-live-1.spent` in this account's admission
folder (`~/.local/state/agentorch-admission`), and refuses every later start, whatever its `BASE`. Do not remove it.

Each step prints one JSON line. The last one has the verdict by the rules below, the calls made and the tokens, or
`unknown` where a reply named no count. It reads and prints no key.

By hand, to look at it or end it, with `STATE="$BASE/state"`:

```sh
python -m harness resurrectio --state-dir "$STATE" status joined-live-1 --events
python -m harness resurrectio --state-dir "$STATE" broker revoke --grant "$BASE/grant.json"
python -m harness resurrectio --state-dir "$STATE" broker cancel --grant "$BASE/grant.json" joined-live-1
python -m harness resurrectio --state-dir "$STATE" cancel joined-live-1
```

`broker revoke` bars any further send, `broker cancel` cancels the sent job under its own ID, and the last one ends the
run. If the script is killed, the job may still run: look with `status` first. No second `--live`.

## Stop rules

The script stops by these itself and keeps the folders. Before the start it says `held`, after it `neither`. Report
it, with no second run:

- a precondition fails, or the model, the client pin, the principal or the catalogue differs from the above;
- the run says `unknown_effect`, `blocked`, `interrupted` or `waiting_for_provider`;
- the broker answers anything but `waiting` or `settled` (never start again to get round it). One exception: once the
  send has begun, `unavailable` and `busy` are looked at again until the run's time is over, since reading back sends
  nothing;
- the send itself was cut off: by Ctrl-C, by a kill of the script or of its client, by a lost connection, or by any
  end of the client without a clear answer about the job. The job may still be there;
- the 600 s run deadline passes. An R420 that drops after the send is looked for until then.

A job that the R420's guard, the job's memory limit or its 60 s wall limit ended is `infrastructure_failed`: it is not
judged, gets no repair session, and the script says `neither`. It is no `red`, also when the candidate itself ran
too long or took too much memory. `reason` in `$BASE/furnace-state/results/JOB_ID/receipt.json` says which:
`GUARD`, `OOM` or `TIMEOUT`. Every reason but `EXIT` counts the same.

If the status shows attempt 2, the first candidate was rejected: do not call the broker for it.

## How it is judged

**Green** needs all of: run status `review_required`; in `receipt.json` the node `normalize` is `verified`, its
job `collected_review_required` and its commit the one the broker recorded; exactly one job ID on the server;
`artifact.diff` changes `main.py` alone and reads sensibly to a person. The script says `green_unread`: it
counts the job its own journal recorded, and cannot do the server's count or the reading.

**Red** is a decided rejection: the job ran to its own end, and its tests failed (`task_failed`, reason `EXIT`) or the
oracle said no. The run has no artifact. That is a result about the model or the task, and it is recorded as it stands.

**Neither** is anything else: unknown, refused, cancelled, out of time, a job ended by the guard, its memory limit or
its wall limit, or a first session that changed nothing. It is no verdict on the candidate, and no second run follows.

This run does **not** show NAS custody (the handoff records that custody is required; nothing in the joined
path checks it), cancellation on the real server, a restart of either machine, or the direct cloud route.

## Not in this packet: the direct cloud route

A manifest may say `"route": "ollama-cloud-direct"` instead of `"port"` ([runtime](RUNTIME.md)). It is off
unless written there, and it has only met a loopback stand-in: the model name it would send
(`deepseek-v4.1-flash:1214`) and the hosted `/api/show` answer are not confirmed against ollama.com. It needs
its own yes.

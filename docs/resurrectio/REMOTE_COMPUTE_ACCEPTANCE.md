# Remote compute readiness — daily-use acceptance companion

2027-01-02 · Design-only, generic operator-facing follow-up to [R420_RUNBOOK](R420_RUNBOOK.md), [FURNACE_ADAPTER](FURNACE_ADAPTER.md), [MASTER_GRAPH](MASTER_GRAPH.md) and [JOINED_RUN_PACKET](JOINED_RUN_PACKET.md). No new command, provider, network operation, release, pin, credentials or run approval. This public page contains only generalized workflow and synthetic test guidance. Real project identities, private state, host addresses, receipts and user data remain operator-local.

## 1. Product outcome
Use the existing controller to delegate a precise bounded engineering task from an ordinary project checkout, receive an independently verified diff and artifact, and resume after a disconnect without duplicate execution or manual admin intervention. Keep orchestration and independent verification in a qualified durable controller/storage environment. The compute appliance is not the controller's persistent database merely because it has ample RAM. Worker receives only approved workspace/capability and never administrative or job credentials. Broker is sole holder of approved scoped execution identity; existing remote scheduler owns admission, resource controls and terminal verdict. No alternate execution route, new arbitrary command mechanism, second scheduler, automatic fallback/egress or bypass of provider policy.

## 2. Order of qualification
- Read current repository head, installed client compatibility, protected pin, controller preflight and actual capability catalogue. Preserve current one-shot JOINED_RUN_PACKET semantics and its exact separate approval. A guard-ended job, unknown outcome or interrupted send is not successful verification; reconcile existing job ID and preserve ambiguity, never retry automatically. Check the packet and script semantics agree before the trial; correct mismatch with tested documentation/code, not a changed verdict. Do not trigger the packet just to test this page.
- Rehearse with synthetic model and independent red baseline/green candidate fixture through same controller and broker logic, no live effect. Negative or withheld job result must never produce a qualified candidate. Review existing grant sequence, count/deadline and durable intent before submission, scope-bound result and terminal cancellation, authority and pin mismatch. Keep original exact expected oracle outside candidate writes; oracle checks the bytes actually tested.
- One independently authorized live joined run only after original holds resolved. Preserve the single run ID and spending limit. Receipt names exact source/model/client/profile and verified artifact; provider usage may be unknown. No second run under same consent. Controller retains private receipt, candidate diff and failure record.
- After qualification, exercise ordinary project task: exact existing project/main revision, limited editable path(s), immutable acceptance oracle, pinned recipe and input; show proposal, admit or refuse through scoped broker, detach/reattach, verify and collect output off the compute host, review diff. Do not waive operator source disclosure rules or assume cloud authorization. Local provider or other route requires its own compatible and approved profile. Never publish private task inputs or receipts.
- Test routine coexistence: scheduler legitimately busy, queue unavailable, no inference model ready, revoked/expired grant, disconnect while load, stale receipt or canceled result. Surface reason and next legitimate step; never route around guard or network policy. Verify stop, restart recovery only under host's separate approval; authoritative durable journal and original job ID prevent duplicate effects.

## 3. Acceptance checklist (all proposed)
A. One normal user workflow from task specification to reviewable result with no hidden administrative step; document canonical existing entry point, prerequisites and supported modes.
B. Actual independently pinned oracle red/green and source/artifact identity, not model-reported success or result exit alone.
C. No credentials in worker, grants/limits unchanged, unknown stays unknown, no duplicate submit, exact terminal cancellation/custody proof.
D. Client reports actual job IDs, offered/held/running/verification/custody/failure states to approved read-only consumers without private prompts or artifacts. A monitor is not an executor. Keep version compatibility.
E. Recover from interrupted controller/client and, under separate host authorization, restart where useful. Preserve original durable journal and result verification. No claim about data survived without a readback.
F. Report actual timings, accepted useful tasks, cost if known, failed/unknown/refused counts, skipped and scope limitations; fixture success cannot promote live. Generalized independent test findings only may be shared publicly; no private program links/source/logs.

Controller follows current local gate, isolated branch and handoff process. No hosted test or live operation from this document. Qualification of a narrow joined run is not qualification of arbitrary repositories or autonomous merges.

## 4. What exists today, point by point

Read from the source on 2027-01-02. **No point is met.** This repository records no live run of the joined path: no cloud
call by it, no job, no contact with the R420. "Fixture" means a scripted model on loopback and a stand-in for the client and the server.
"Pipes" means the real ToadstoolOS client and server code over local pipes, with a pretended principal, guard and systemd.
The verifier sandbox (Bubblewrap) and the SQLite journal are the real ones in all of these tests. Short paths:
`R/` is `agy_orchestrator/resurrectio/`, `X/` is `agy_orchestrator/execution/`, `S` is `scripts/resurrectio_joined_run.py`.

| Point | What exists | Evidence | Missing |
| --- | --- | --- | --- |
| **A** one workflow, from task to reviewable result | One entry point, `harness resurrectio` (`harness/__main__.py:6`, `R/cli.py:26-51`): `run`, `broker step`, `resume`, `status`. One script does the whole sequence for **one made-up task** (`S:329`), with its checks first (`S:237`). Modes `direct`, `feedback`, `vote`, `master` (`R/spec.py:167`); a job only in a `master` node (`R/graph.py:42`). Prerequisites: [runbook](R420_RUNBOOK.md), [packet](JOINED_RUN_PACKET.md) | Fixture | The same for an ordinary task: by hand it needs a written grant and repeated `broker step`. Design in section 5. One job profile, standard-library `unittest` under `tests/`, 60 s (`R/joined.py:18`). The adopted client pin has the cutoff a bound send needs (`X/furnace.py:39`, `R/broker.py:332`); no bound job has been sent to the R420 |
| **B** pinned oracle, red then green, identity of source and artifact | Oracle pinned by digest and outside the repository (`R/spec.py:185`); red on the baseline or no model call (`R/runtime.py:530`, `R/graph.py:84`); the graph rebuilds the sent commit itself (`R/joined.py:85`, `:116`) and checks the receipt against it (`R/joined.py:95`, `X/furnace.py:476`); then the oracle on the same bytes (`R/joined.py:135`) and again on the final tree (`R/runtime.py:579`) | Fixture; the receipt over pipes too, at `1396862b`. The oracle and its sandbox are real, on made-up programs | A real candidate and a real job. The oracle form is stdin to stdout of one Python file over the scoped files alone: no other language, no installed package. The job's own log is written by code the candidate controls, so it never decides alone |
| **C** no credentials, limits kept, unknown stays unknown, one send, cancel and custody | The model has three file tools (`ollama_worker.py:600`), the script drops the cloud key unread (`S:387`); the broker takes the system account as principal (`R/broker.py:98`) and counts before it prepares (`R/broker.py:119`); a send record first, then one send and never a second (`X/furnace.py:615`, `:640`); a refusal word alone proves nothing (`X/furnace.py:451`); cancel under the original ID with its own permit (`X/furnace.py:567`) | Fixture; lost reply, cutoff and cancel over pipes too, at `1396862b` | **Custody is a word, not a check**: the handoff says `verified_nas` (`X/furnace_handoff.py:101`) and nothing reads it back. A cancel on the real server. `SIGKILL` of the broker can leave its client running |
| **D** job IDs and states for read-only consumers | `status RUN_ID --events` (`R/cli.py:61`) has run state, job ID, job state and receipt digest; it checks the artifact before it prints (`R/runtime.py:287`). `broker step` prints queued, admitted or running (`R/broker.py:307`, `X/furnace.py:56`). One JSON line per step from the script (`S:101`) | Fixture | A view for somebody else: this output is the private journal, file paths included. No cleaned projection, no state for "offered" or "custody", no promise of a stable format beyond `"schema": 1` (`R/state.py:169`). The dashboard reads none of it |
| **E** recovery of controller, client and host | Durable journal and run lock (`R/state.py:91`), `resume` from the last checkpoint (`R/runtime.py:337`), read-back of the original job ID without a live grant (`R/broker.py:322`), a stop if the grant's folder is not the one that counted the send (`R/broker.py:249`), a result from before a restart is no success (`X/furnace.py:61`) | Fixture; a crash after every durable step, a real `SIGTERM` of the client and broker processes; the restart case over pipes at `1396862b` | A restart of either machine, a full disk, a power cut. The script does not pick up a run again: if it is killed, `status` and `resume` are by hand. **Detach is bounded by the 600 s run deadline** (`R/runtime.py:53`, `:399`): a job that ends later is never judged. No readback of the result from a second place |
| **F** timings, counts, cost | The last line has calls, tokens or `unknown`, rejections and job states (`S:322`). Every event has its time (`R/state.py:139`), every oracle check its `elapsed_ms` (`R/runtime.py:440`) | Fixture numbers, which say nothing about speed | Time of model, job, queue and whole run in the last line. Cost: no price is on record, so it stays `unknown`. A count over several runs of accepted, rejected, neither and refused |

The packet and the code disagreed on one point, found as section 2 asks: a job ended by the guard, its memory limit or
its wall limit was called a failed job, which would be `red`. The code says `neither`, with no repair, and was right. The
packet is corrected, and the tests have all three cases and the contrast (`EXIT`).

What ran, as the controller reports it, on 2027-01-02 at `28c399f0`: the whole suite, 2,477 passed, 4 skipped (the browser
end-to-end test, two GUI end-to-end tests, cgroup delegation), 8 expected failures; and the wire tests over the client and
server of ToadstoolOS `1396862b`, 198 passed, none skipped. All of it is fixtures and pipes. The code was also broken on
purpose in two ways. One was caught. The other made the graph judge a job with `infrastructure_failed`, and
`test_only_a_job_whose_tests_failed_is_red` stayed green: its first candidate was a good one, so the oracle had nothing to
reject. The test now begins with a candidate the oracle rejects. The repaired test is **NOT RUN**, with the code as it is
or with it broken.

## 5. Design: the joined script on an ordinary project task

**Design only. No code for this exists, no flag below works, and no run is allowed by it.** It comes after `joined-live-1`
has run and been read. The client pin has moved; that run has not been made.

### Use

```sh
python scripts/resurrectio_joined_run.py --check --task "$TASK" --base "$BASE" --client-checkout "$CLIENT" \
  --image "$IMAGE" --confirm reviewed --confirm durable-disk --confirm signed-in --confirm daemon-free --confirm lab-window
```

After the yes, the same with `--live --yes-for DIGEST` in place of `--check`. Without `--task` the script stays what it is:
`joined-live-1`, its packet and its question. `--rehearse` stays fixtures only and takes no task.

### The manifest

`TASK` is the task manifest of the [runtime](RUNTIME.md) as it is today. No new format, and no field for a limit. The
script holds, before anything else, unless:

| It needs | Because |
| --- | --- |
| a private file (0600) of this account, outside every checkout | as the grant is |
| `mode` `master` with exactly **one** node, which says `"furnace": "python-tests"` | one job, and the 16 calls that were asked for |
| no `route` and no `critique` | the direct route needs its own yes; a critique is a further session |
| an `id` that is also a valid grant label (lower case), not used before by this account | the ID names the run, the grant and the mark of its one try |
| a `commit` on `origin/main` of that project as last fetched | a reviewed revision, not whatever is checked out |
| the whole commit passes the adapter's own sealing (size, file types, no secret names, no private key) | `seal_source` does this at the send; here it costs no try |
| `tests/` in the commit, and not in `write_paths` | the job runs it; the file policy already refuses writes there |
| the oracle red on the baseline, checked in the sandbox | today it is checked only inside the run, after the try is spent |

What does not fit is refused and not made to fit: a task in another language, one whose tests need an installed package or
more than 60 s, or one whose oracle needs a file the model may not see. A further profile is its own reviewed change.

### One run, and a yes for exact bytes

- `--check` prints the question with the SHA-256 of the manifest, which covers the run ID, the commit, the objective, the
  paths and the oracle. `--live` needs the same value as `--yes-for`, and reads the manifest once: the bytes it hashed
  are the bytes it runs. It is the controller's word that the owner answered for this digest; no program can see that.
- The mark is the present one, `ID.spent`, made before anything else. A second try of the same task needs a new ID, so a
  new digest, so a new question and a new yes.
- So that a new ID cannot hide a second try, the mark also holds a digest of the task without its ID. When another mark
  has the same one, the question begins "This task ran before as OTHER_ID". It informs, and refuses nothing by itself.

### Budgets

The same numbers, from the same constants, compared with the code before the start as now: at most 2 sessions, 16 calls,
32,768 requested output tokens, 196,608 reported tokens, 600 s for the whole run, one 60 s job, grant count 1, grant expiry
15 minutes. No flag and no manifest field changes one. A larger task does not get more; it ends as `neither` or `red`.

### The question

Built from the manifest and the sealed commit, never typed. It is printed on the controller's own machine only.

> May ID run once? It sends up to N files (B bytes) of PROJECT at COMMIT to Ollama Cloud, at most 16 calls, stops at
> 196,608 tokens (the last reply can pass it), price not known. It sends the **whole commit** (F files, M bytes) to the
> R420 for one 60 s job. No second try. Manifest DIGEST. yes/no

Above it stand the N paths, one per line. Two disclosures differ and both are said: the cloud gets the scoped file
names, the `read_paths` the model opens and what it wrote itself; the R420 gets every file of the commit. `allow_cloud_source: true` in the manifest is needed and is
not the yes.

### The run and its verdict

The sequence, the stop rules, `green_unread`, `red` and `neither` stay those of the [packet](JOINED_RUN_PACKET.md). Two lines
are made general: `is_green` compares the changed files with `write_paths` (not empty, and nothing outside) in place of
`main.py`, and the grant takes its repository and commit from the manifest. The project's checkout is never written to:
the result is `artifact.diff`, for a person to read and apply. No commit, no push, no merge.

- A busy server, a server in safe mode or one without room places nothing and the run ends as `neither`. The try is
  spent. `--check` asks `ready` just before, which makes this rare and not impossible. There is no waiting line and no retry.
- The deadline of 600 s stays, so this is no way to detach for an hour. Reading back after it is safe and is done by hand
  with `broker step`, but the run can no longer be judged. A longer deadline is a changed limit and the owner's to give.

### What the code change would be

In `scripts/resurrectio_joined_run.py` alone: `RUN_ID`, `NODE`, `QUESTION` and the commit and oracle in `ASKED` become
fields of one value made either by the fixture or from `TASK`; two checks are added (`task`, `baseline`); `--task` and
`--yes-for` are added. Nothing changes in the broker, the graph, the adapter, the grant or a limit.

Tests to write first, all fixtures, each with its contrast:

1. An ordinary manifest over the stand-ins ends `green_unread` with one send, and its project checkout is unchanged.
2. Each row of the table above, broken one at a time, holds with no chat, no grant, no job and no mark.
3. `--live` without `--yes-for`, or with the digest of a manifest that differs by one byte, starts nothing.
4. A used ID holds with another base. The same task under a new ID says which run came before.
5. A manifest with a field for a limit is refused as it is today (`invalid task manifest fields`).
6. The question names every path and both sizes, and the same words come out for the same manifest.
7. `joined-live-1` without `--task` behaves and asks exactly as before.

### Open, for the owner

- May source of an ordinary project go to Ollama Cloud at all, and of which projects? This design asks for each run and
  assumes no general yes.
- Who writes the oracle for an ordinary task? It must not be the model that solves it.

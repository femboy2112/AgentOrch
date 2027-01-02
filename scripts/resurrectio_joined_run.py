#!/usr/bin/env python3
"""The one joined run, `joined-live-1`, from its checks to its verdict. The controller runs this; the owner types
nothing. The packet is docs/resurrectio/JOINED_RUN_PACKET.md.

  --rehearse  the same code over the test fixtures: a scripted model on loopback, a stand-in for the R420
  --check     the checks alone. Asks the R420 `doctor` and `ready` and the local daemon for its tags
  --live      the checks, then the run. Only after the owner said yes to QUESTION, and then once

One JSON line per step. It reads and prints no Ollama key: the run goes through the signed-in daemon."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import traceback
from contextlib import redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))  # this checkout's code, not an installed copy

from agy_orchestrator.core.agents.ollama_worker import (  # noqa: E402
    DEFAULT_MODEL,
    KEY_VARIABLE,
    OllamaClient,
)
from agy_orchestrator.execution import furnace  # noqa: E402
from agy_orchestrator.resurrectio import broker, cli, runtime  # noqa: E402
from agy_orchestrator.resurrectio.joined import MAX_ATTEMPTS, PROFILES, WAITING  # noqa: E402
from agy_orchestrator.resurrectio.spec import Task, load_json, regular_bytes  # noqa: E402
from agy_orchestrator.resurrectio.state import private_dir, sync_dir  # noqa: E402
from scripts.resurrectio_fixture import NORMALIZE_SOLUTION, prepare_joined  # noqa: E402
from scripts.resurrectio_preflight import (  # noqa: E402
    check_cgroup,
    check_platform,
    check_sandbox,
    check_state,
)

RUN_ID = "joined-live-1"
NODE, PROFILE = "normalize", "python-tests"
QUESTION = ("May joined-live-1 run once? It sends one made-up file to Ollama Cloud, at most 16 calls, stops at "
            "196,608 tokens (the last reply can pass it), price not known, and runs one 60 s job on the R420. "
            "No second try. yes/no")
# What the question and the packet promise. The code must still agree, or nothing starts.
ASKED = {
    "commit": "daae36c48be24f5fd1c2b2e78b3ead47d6373059",
    "oracle": "da2b9de10786bd17475c01b4c73e82aefcbef420a6634cc8f322e10bc4df3ad2",
    "model": "deepseek-v4.1-flash:1214-cloud",
    "calls": 16, "tokens": 196608, "job_seconds": 60, "run_seconds": 600,
}
# No program here can see these. --confirm is the controller's word for each, and no check.
CONFIRMATIONS = {
    "reviewed": "the AgentOrch commit in use was reviewed",
    "durable-disk": "--base is on a disk that survives a restart",
    "signed-in": "the daemon is signed in to the account that is meant",
    "daemon-free": "nothing else uses the daemon",
    "lab-window": "the physical lab protocol is followed for this window",
}
PORT = 11434
GRANT_SECONDS = 900
STOPPED_BY_HAND = "local_operation_interrupted_or_unreadable"  # the broker's word for an interrupt
POLL_SECONDS = 5


@dataclass(frozen=True)
class Place:
    base: Path
    checkout: Path
    image: str
    port: int = PORT
    confirmed: frozenset = frozenset()
    real: bool = True  # False in a rehearsal

    @property
    def state(self) -> Path:
        return self.base / "state"

    @property
    def grant_file(self) -> Path:
        return self.base / "grant.json"

    @property
    def grant_state(self) -> Path:
        return self.base / "furnace-state"

    @property
    def task(self) -> Path:
        return self.base / "joined"

    @property
    def checks(self) -> Path:
        return self.base / "checks"


def say(**line) -> None:
    print(json.dumps(line, sort_keys=True), flush=True)


def spent_mark() -> Path:
    """One for the account, not for a base: a second base must not be a second try."""
    return cli.admission_root() / f"{RUN_ID}.spent"


def spend() -> None:
    """Use up the one try, before anything is made. Only one caller ever gets past this."""
    mark = spent_mark()
    private_dir(mark.parent)
    handle = os.open(mark, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)
    sync_dir(mark.parent)


def send_record(place: Place) -> dict | None:
    """The adapter's own record of the one send. None until the send was about to begin."""
    found = [path for path in place.grant_state.glob("*.json") if len(path.stem) == 32]
    return load_json(regular_bytes(found[0], runtime.MAX_FILE)) if found else None


def command(place: Place, *words: str) -> dict:
    """One `harness resurrectio` command, the same as by hand, and the JSON it prints."""
    out = StringIO()
    with redirect_stdout(out):
        cli.main(["--state-dir", str(place.state), *words])
    return json.loads(out.getvalue())


def grant_fields(place: Place, furnace_principal: str) -> dict:
    return {"schema": 1, "grant_id": RUN_ID, "principal": broker.principal_name(), "campaign": RUN_ID,
            "furnace_principal": furnace_principal, "client_checkout": str(place.checkout),
            "state_dir": str(place.grant_state), "repository": str(place.task / "repo"),
            "commit": ASKED["commit"], "profile": PROFILE, "count": 1,
            "expires_at": int(time.time()) + GRANT_SECONDS}


def operation(place: Place, state_dir: Path) -> furnace.Operation:
    """The job's shape before its commit and ID exist."""
    return furnace.Operation.load({
        "schema": 1, "client_checkout": str(place.checkout), "state_dir": str(state_dir),
        "repo": str(place.state / RUN_ID / f"candidate-{NODE}-1"), "commit": ASKED["commit"],
        "job_id": "0" * 32, **PROFILES[PROFILE]})


# --- The checks. Each returns what it found or raises. None starts the run or asks the model anything. ---

def confirmed(place: Place) -> str:
    missing = sorted(CONFIRMATIONS.keys() - place.confirmed)
    if missing:
        raise ValueError("not confirmed: " + "; ".join(f"{name} ({CONFIRMATIONS[name]})" for name in missing))
    return "the controller's word, not checked here"


def on_main(place: Place) -> str:
    if furnace.git(ROOT, "status", "--porcelain"):
        raise ValueError("this AgentOrch checkout has uncommitted changes")
    try:
        furnace.git(ROOT, "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main")
    except furnace.FurnaceError:
        raise ValueError("HEAD is not on origin/main as last fetched here") from None
    return furnace.git(ROOT, "rev-parse", "HEAD").decode().strip()


def laptop(place: Place) -> dict:
    return {"platform": check_platform(), "state": check_state(place.base, True), "cgroup": check_cgroup(False)}


def unused(place: Place) -> str:
    if os.path.lexists(spent_mark()):
        raise ValueError(f"{RUN_ID} was started before, on this or another base, and there is no second try")
    left = [path.name for path in (place.task, place.state, place.grant_file, place.grant_state)
            if os.path.lexists(path)]
    if left:
        raise ValueError(f"this base has been used ({', '.join(left)}), and there is no second try")
    return "nothing of a run in it"


def paths(place: Place) -> str:
    if place.base.is_relative_to(ROOT):
        raise ValueError("the base is inside the AgentOrch checkout")
    operation(place, place.grant_state)
    broker.JobGrant.parse(furnace.encode(grant_fields(place, "0" * 16)))
    return "usable"


def inputs(place: Place) -> dict:
    furnace.private_directory(place.checks)
    with tempfile.TemporaryDirectory(dir=place.checks) as scratch:
        task = Task.parse(prepare_joined(Path(scratch) / "joined", RUN_ID, place.port).read_bytes())
    limits = runtime.WORKER_LIMITS
    found = {"commit": task.commit, "oracle": task.oracle.sha256, "model": DEFAULT_MODEL,
             "calls": limits.max_turns * MAX_ATTEMPTS, "tokens": limits.max_reported_tokens * MAX_ATTEMPTS,
             "job_seconds": PROFILES[PROFILE]["wall_seconds"], "run_seconds": runtime.MAX_RUN_SECONDS}
    wrong = sorted(name for name in ASKED if found[name] != ASKED[name])
    if wrong:
        raise ValueError(f"not what the owner was asked: {', '.join(wrong)}")
    return found


def sandbox(place: Place) -> dict:
    return check_sandbox()


def daemon(place: Place) -> str:
    admission = cli.admission_root()
    if os.path.lexists(admission / "inference.pending"):
        raise ValueError("an earlier call to the daemon may still be running (clear-inference)")
    cooldown = admission / "inference.cooldown"
    if cooldown.exists() and time.time() < load_json(cooldown.read_bytes())["until"]:
        raise ValueError("the provider asked for a pause that is not over")
    if DEFAULT_MODEL not in OllamaClient(place.port).tags(deadline=time.monotonic() + 10):
        raise ValueError(f"the daemon does not list {DEFAULT_MODEL}")
    return "lists the model. Whether it is signed in is not seen here"


def server(place: Place) -> str:
    """The pinned client, and then the R420 through it. Returns the job key's principal, for the grant."""
    furnace.private_directory(place.checks)
    client = furnace.ToadRemote(operation(place, place.checks))
    furnace.require(client.supports_admission_cutoff is True, "reviewed_admission_cutoff_required")
    principal = furnace.preflight(client)
    code, data = client(("doctor",))
    image = (furnace.decode(data).get("environment") or {}).get("image") if code == 0 else None
    if image is None or image != place.image:
        raise ValueError(f"she runs image {image or 'unreported'}, not the one named with --image")
    return principal


# (name, check, whether a rehearsal can only leave it unasked)
CHECKS = (("confirmed", confirmed, True), ("on-main", on_main, True), ("laptop", laptop, True),
          ("unused", unused, False), ("paths", paths, False), ("inputs", inputs, False),
          ("sandbox", sandbox, False), ("daemon", daemon, False), ("server", server, False))


def holds(place: Place) -> dict | None:
    """Ask every check and say each answer. None if one holds."""
    found, held = {}, False
    for name, check, real_only in CHECKS:
        if real_only and not place.real:
            say(check=name, result="not_asked", why="rehearsal")
            continue
        if name == "server" and place.real and "confirmed" not in found:
            say(check=name, result="not_asked", why="not every confirmation was given, so she is left alone")
            continue
        try:
            found[name] = check(place)
        except Exception as exc:  # a check that breaks has not passed
            held = True
            say(check=name, result="HOLD", why=f"{type(exc).__name__}: {exc}"[:400])
        else:
            say(check=name, result="ok", found=found[name])
    return None if held else found


# --- The run ---

def drive(place: Place, principal: str) -> int:
    manifest = prepare_joined(place.task, RUN_ID, place.port)
    furnace.save_record(place.grant_file, grant_fields(place, principal))
    broker.load_grant(place.grant_file)
    view = command(place, "run", str(manifest))
    say(step="run", status=view["status"], detail=view.get("detail"), error=view.get("error"))
    if view["status"] != WAITING:
        return finish(place, stopped="the graph did not get as far as a proposal")
    events = command(place, "status", RUN_ID, "--events")["events"]
    expires = next(event["detail"]["expires"] for event in events if event["kind"] == "started")
    while True:
        reply = command(place, "broker", "step", "--grant", str(place.grant_file), RUN_ID)
        say(step="broker", **reply)
        sent = send_record(place)
        if sent is not None and sent.get("send_cut_off"):
            return finish(place, stopped="the send was cut off: somebody said stop, or the client did not answer")
        # Once the send has begun, a look that fails is looked at again: reading back sends nothing.
        look_again = (sent is not None and reply["status"] in ("unavailable", "busy")
                      and reply.get("reason") != STOPPED_BY_HAND)
        if reply["status"] not in ("waiting", "settled") and not look_again:
            return finish(place, stopped="the broker answered neither waiting nor settled")
        if reply["status"] == "settled":
            break
        if time.time() + POLL_SECONDS >= expires:
            return finish(place, stopped="the run's time is over and the job is not settled")
        time.sleep(POLL_SECONDS)
    view = command(place, "resume", RUN_ID)
    say(step="resume", status=view["status"], detail=view.get("detail"), error=view.get("error"))
    return finish(place)


def is_green(place: Place, sent: list) -> bool:
    receipt = load_json(regular_bytes(place.state / RUN_ID / "receipt.json", runtime.MAX_FILE))
    node = receipt["candidate"]["nodes"][NODE]
    return (node["status"] == "verified" and node["furnace"]["job_status"] == "collected_review_required"
            and [node["furnace"]["commit"]] == [job["commit"] for job in sent]
            and receipt["changed"] == ["main.py"])


def finish(place: Place, stopped: str | None = None) -> int:
    """The verdict by the packet's rules, read from the journal. Anything not decided is `neither`."""
    view = command(place, "status", RUN_ID, "--events")
    events = view.get("events", [])

    def told(kind):
        return [event["detail"] for event in events if event["kind"] == kind]

    sent, turns = told("furnace_intent"), told("turn")
    outcome, then = "neither", "Says nothing about the candidate. Keep the folders. No second run."
    if stopped is None and view["status"] == "review_required" and is_green(place, sent):
        outcome, then = "green_unread", "A person must still read artifact.diff. Until then it is not green."
    elif stopped is None and view["status"] in ("failed", WAITING) and told("furnace_repair"):
        outcome, then = "red", "The job's tests failed or the oracle said no. No artifact. Do not call the broker again."
    if len(sent) > len(told("furnace_settled")):
        then += " The job may still be there: look by hand, as the packet says."
    counts = [count for turn in turns for count in turn["usage"].values()]
    calls = len(told("turn_intent"))
    whole = len(turns) == calls and None not in counts
    say(outcome=outcome, then=then, stopped=stopped, rehearsal=not place.real, status=view["status"],
        detail=view.get("detail"), rejected=[entry["error"] for entry in told("furnace_repair")],
        jobs_recorded=[job["operation_id"] for job in sent], job=[entry["status"] for entry in told("furnace_settled")],
        chat_calls=calls, reported_tokens=sum(counts) if whole else "unknown", kept=str(place.base))
    return 0 if outcome == "green_unread" else 1


def execute(place: Place, *, start: bool) -> int:
    found = holds(place)
    if found is None:
        say(outcome="held", started=False, then="No chat call, no grant, no job. The owner's yes is not used up.")
        return 1
    if not start:
        say(outcome="checks_passed", started=False, question=QUESTION)
        return 0
    try:
        spend()
    except Exception as exc:
        say(outcome="held", started=False, why=f"the one try could not be marked as used: {type(exc).__name__}",
            then="No chat call, no grant, no job.")
        return 1
    try:
        return drive(place, found["server"])
    except (Exception, KeyboardInterrupt) as exc:
        traceback.print_exc()
        return finish(place, stopped=f"this script broke off: {type(exc).__name__}")


def rehearse() -> int:
    """execute() as it is, with the tests' loopback model and their stand-in for the client and the R420. It shows
    that the sequence works. It says nothing about the cloud, the real client or her."""
    from unittest.mock import patch

    sys.path.insert(1, str(ROOT / "tests"))
    from test_resurrectio_joined import IMAGE, Daemon, Wire
    from test_resurrectio_runtime import write

    wire = Wire(finishes="RUNNING")

    def end_the_job(_args):  # by the second look, so that the wait is rehearsed too
        if len(wire.verbs("status")) > 1:
            wire.jobs = dict.fromkeys(wire.jobs, "SUCCEEDED")

    wire.on["status"] = end_the_job
    with tempfile.TemporaryDirectory(prefix="joined-rehearsal-") as scratch, \
            Daemon([[write(NORMALIZE_SOLUTION.encode())], None]) as model:
        base = Path(scratch).resolve()
        with patch.object(furnace, "ToadRemote", lambda _op: wire), \
                patch.object(cli, "admission_root", lambda: base / "admission"):
            return execute(Place(base, base / "client", IMAGE, model.server.server_port, real=False), start=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    how = parser.add_mutually_exclusive_group(required=True)
    how.add_argument("--rehearse", action="store_true", help="fixtures only; takes no other option")
    how.add_argument("--check", action="store_true", help="the checks alone; starts nothing")
    how.add_argument("--live", action="store_true", help="the owner said yes: check, then run once")
    parser.add_argument("--base", type=Path, help="private folder (0700) on a durable local disk, new for this run")
    parser.add_argument("--client-checkout", type=Path, help="clean ToadstoolOS checkout at the pinned commit")
    parser.add_argument("--image", help="full commit of the image she must be running")
    parser.add_argument("--confirm", action="append", default=[], choices=sorted(CONFIRMATIONS),
                        help="your word for what no program here can see; once for each")
    args = parser.parse_args(argv)
    os.environ.pop(KEY_VARIABLE, None)  # dropped unread: nothing here uses it, and no child inherits it
    if args.rehearse:
        return rehearse()
    if not (args.base and args.client_checkout and args.image):
        parser.error("--base, --client-checkout and --image are needed")
    return execute(Place(args.base, args.client_checkout, args.image, confirmed=frozenset(args.confirm)),
                   start=args.live)


if __name__ == "__main__":
    raise SystemExit(main())

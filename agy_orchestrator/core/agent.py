import asyncio
import atexit
import ctypes
import logging
import os
import random
import shlex
import signal
import sys
import threading
import time
from abc import ABC, abstractmethod
from typing import Callable, Dict, List, Optional, Tuple

from agy_orchestrator.core import reaper

logger = logging.getLogger(__name__)

# Watchdog trip reasons exposed via AgentInstance._watchdog_reason after run_async
# returns or raises. FallbackAgent reads these to choose rule-based re-route targets.
WATCHDOG_VERBOSE = "verbose"   # output bytes > per-config budget (rambling/looping)
WATCHDOG_STALLED = "stalled"   # no output for > stall_seconds and nothing produced
WATCHDOG_TRANSPORT_STALL = "transport_stall"  # only transport-noise on stderr, no forward progress
WATCHDOG_MARKER = "[watchdog:"  # carried in self.stderr for downstream pattern matching

# Default absolute-timeout multiple of `timeout` when AGY_ABSOLUTE_TIMEOUT is
# unset: a streaming worker that keeps emitting output can extend its idle
# deadline up to this many `timeout` windows before the hard wall-clock cap
# fires. Bounds a worker that streams forever while still letting a legitimately
# long slow-gate turn run several idle-windows past the base ceiling. (Issue #28)
ABSOLUTE_TIMEOUT_FACTOR = 4.0

# Substrings (lowercased) in stderr that indicate a usage/quota wall rather than
# a transient error. Such a failure will NOT clear within a few seconds, so the
# base run loop fails fast (no retry/backoff) and lets the fallback layer roll to
# the next provider immediately. Imported by core.agents.fallback_agent too.
#
# NOTE: markers must be SPECIFIC to quota — a bare "exceeded" used to live here
# and silently swallowed codex's "context_length_exceeded" (a context-window
# overflow, NOT a quota wall), making operators/telemetry believe codex was
# quota-walled when the very next smaller step would serve fine (issue #47).
# Keep quota markers qualified ("... exceeded") so they can't match an overflow.
USAGE_MARKERS = (
    "usage limit", "rate limit", "rate_limit", "quota", "out of credits",
    "insufficient_quota", "too many requests", "429", "plan limit",
    "quota exceeded", "limit exceeded", "usage exceeded", "balance",
)

# Substrings (lowercased) that indicate the prompt OVERFLOWED the model's context
# window (codex's own remote compaction failed), as distinct from a quota wall.
# Correct response differs: a quota wall = "provider unavailable for a while"; a
# context overflow = "this ONE prompt was too big" — the same provider can serve
# the next, smaller step. Both fail fast (an immediate retry of the identical
# oversized prompt won't help), but they are labelled and categorised separately
# so telemetry stops mis-attributing overflows as quota outages (issue #47).
CONTEXT_OVERFLOW_MARKERS = (
    "context_length_exceeded", "exceeds the context window", "context window",
    "remote compaction failed", "compact_remote", "maximum context length",
)


# --------------------------------------------------------------------------- #
# Worker death-cascade hardening
#
# When the orchestrator is killed FROM OUTSIDE, its spawned worker trees must not
# be left running. Python destructors (__del__), atexit, and signal handlers are
# the wrong/insufficient tools here: a SIGKILL (`kill -9`/`pkill -9`) runs NO
# in-process code at all, and a default SIGTERM (`kill`/`pkill`) terminates with
# no handler installed — in both cases the worker (spawned start_new_session, so
# in its OWN session, NOT the orchestrator's group) is orphaned, reparents to
# init, and keeps burning CPU/quota. Three complementary layers close this:
#
#   Layer A (kernel, survives even SIGKILL of the orchestrator):
#     PR_SET_PDEATHSIG in the worker preexec_fn asks the kernel to SIGKILL the
#     direct worker the instant THIS process dies, however it dies.
#   Layer B (orderly, common `kill`/`pkill` case, full group):
#     install_process_cleanup_handlers() arms SIGTERM/SIGHUP + atexit hooks that
#     killpg every registered LIVE worker group, reaping the whole tree.
#   Layer C (kernel cgroup + detached trigger, survives SIGKILL):
#     core.reaper holds the whole worker subtree in a cgroup-v2 umbrella and a
#     detached helper writes cgroup.kill on orchestrator pipe EOF.
#
# These layers ONLY ever touch workers WE spawned — never another orchestrator
# instance.
# --------------------------------------------------------------------------- #

PR_SET_PDEATHSIG = 1  # from <sys/prctl.h>

# Resolve libc.prctl ONCE in the parent, at import. The preexec_fn runs post-fork
# in the child where a dlopen (its lock state inherited from the forking thread)
# could deadlock; by binding the function pointer now the child only invokes an
# already-resolved syscall wrapper + getppid + _exit, all async-signal-safe.
_PRCTL = None
if sys.platform.startswith("linux"):
    try:
        _libc = ctypes.CDLL("libc.so.6", use_errno=True)
        _PRCTL = _libc.prctl
        _PRCTL.restype = ctypes.c_int
        _PRCTL.argtypes = (ctypes.c_int, ctypes.c_ulong,
                           ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)
    except Exception:
        _PRCTL = None


def _pdeathsig_enabled() -> bool:
    """Layer A is default-ON on Linux; ``AGY_WORKER_PDEATHSIG=0`` opts out (and it
    is a silent no-op where ``prctl`` is unavailable, e.g. off Linux)."""
    return os.environ.get("AGY_WORKER_PDEATHSIG", "1").strip().lower() not in {"0", "false", "no"}


def _worker_preexec_impl(enable_pdeathsig: bool) -> None:
    """Run in the forked worker child, AFTER setsid (start_new_session) and BEFORE
    execve. Join the cgroup umbrella when active. When PDEATHSIG is selected,
    (1) ask the kernel to SIGKILL this worker the moment the orchestrator dies,
    and (2) close the fork/exec race: if the orchestrator ALREADY died before we
    got here, getppid() reads 1 (reparented to init) and the death signal will
    never arrive, so exit now. Best-effort — any failure leaves the remaining
    cleanup layers as the reaper."""
    reaper.join_reap_cgroup_in_child()
    try:
        if enable_pdeathsig and _PRCTL is not None:
            _PRCTL(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
    except Exception:
        pass
    try:
        if enable_pdeathsig and os.getppid() == 1:
            os._exit(0)
    except Exception:
        pass


def _worker_preexec() -> None:
    _worker_preexec_impl(True)


def _worker_cgroup_preexec() -> None:
    _worker_preexec_impl(False)


def _build_worker_preexec():
    """Return the preexec_fn for a worker spawn, or None when disabled/unavailable
    — None preserves the prior spawn behavior byte-for-byte."""
    if _PRCTL is not None and _pdeathsig_enabled():
        return _worker_preexec
    if reaper.reap_cgroup_path() is not None:
        return _worker_cgroup_preexec
    return None


# Process-wide registry of LIVE worker process-group ids. Each worker leads its
# own session (start_new_session=True), so its pgid == the worker pid. Only groups
# WE spawned are ever registered, so the teardown hooks can never signal another
# orchestrator instance or any unrelated process.
_LIVE_WORKER_PGIDS = set()
_LIVE_WORKER_LOCK = threading.Lock()


def _register_worker_pgid(pgid: Optional[int]) -> None:
    if pgid is None:
        return
    with _LIVE_WORKER_LOCK:
        _LIVE_WORKER_PGIDS.add(pgid)


def _unregister_worker_pgid(pgid: Optional[int]) -> None:
    if pgid is None:
        return
    with _LIVE_WORKER_LOCK:
        _LIVE_WORKER_PGIDS.discard(pgid)


def kill_all_live_workers(sig: int = signal.SIGKILL) -> int:
    """SIGKILL (default) every registered live worker GROUP, best-effort. Returns
    the count attempted. Reads the registry lock-free: it is only called from a
    signal handler / atexit (main thread, no concurrent mutation at that instant),
    and taking the lock there could deadlock against an interrupted registrar."""
    try:
        pgids = list(_LIVE_WORKER_PGIDS)
    except RuntimeError:  # set mutated mid-iteration (defensive); one retry
        pgids = list(_LIVE_WORKER_PGIDS)
    for pgid in pgids:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    reaper.reap_created_cgroup()
    return len(pgids)


_CLEANUP_HANDLERS_INSTALLED = False


def install_process_cleanup_handlers() -> None:
    """Arm SIGTERM/SIGHUP + atexit hooks that reap any live worker trees when THIS
    orchestrator process is terminated from outside. Idempotent; call from every
    entrypoint. SIGINT is deliberately left alone — Python turns it into
    KeyboardInterrupt, which the run_async finally-blocks already use to kill the
    current worker, with atexit backstopping. Without this a default `kill`
    (SIGTERM) or `pkill` of the orchestrator runs NO cleanup at all and orphans the
    worker tree. (SIGKILL of the orchestrator is covered by Layer A / PDEATHSIG.)"""
    global _CLEANUP_HANDLERS_INSTALLED
    if _CLEANUP_HANDLERS_INSTALLED:
        return
    _CLEANUP_HANDLERS_INSTALLED = True
    atexit.register(kill_all_live_workers)

    def _handler(signum, _frame):
        try:
            kill_all_live_workers()
        finally:
            # Restore the default disposition and re-raise so the process still
            # terminates with the conventional signal status — we only interposed
            # to reap the worker tree first.
            try:
                signal.signal(signum, signal.SIG_DFL)
            except Exception:
                pass
            os.kill(os.getpid(), signum)

    for _sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if _sig is None:
            continue
        try:
            signal.signal(_sig, _handler)
        except (ValueError, OSError):
            # Not the main thread / unsupported: atexit still covers normal exit.
            pass


def is_context_overflow(stderr: str) -> bool:
    s = (stderr or "").lower()
    return any(marker in s for marker in CONTEXT_OVERFLOW_MARKERS)


def is_usage_wall(stderr: str) -> bool:
    s = (stderr or "").lower()
    # A context overflow is never a quota wall, even if a future marker overlaps.
    if is_context_overflow(s):
        return False
    return any(marker in s for marker in USAGE_MARKERS)


# Substrings (lowercased) that indicate the requested MODEL is not available to
# this account — a per-account access failure, NOT a quota wall and NOT a transient
# error. codex reports this only in its --json stdout error event (empty stderr):
#   {"type":"error","message":"...400...The 'gpt-5.2' model is not supported when
#    using Codex with a ChatGPT account."}
# The correct response is to STOP offering that model and try a different one
# (dynamic model detection / operator request): retrying the same model never
# clears, and a sibling model on the same provider may serve fine. Distinct from a
# usage wall so the fallback layer PRUNES the model rather than waiting on a quota
# window that isn't the problem.
MODEL_UNAVAILABLE_MARKERS = (
    "is not supported when using", "model is not supported", "model not supported",
    "does not have access", "model_not_found", "unsupported_model",
    "does not exist or you do not have access", "invalid_request_error",
)


def is_model_unavailable(stderr: str) -> bool:
    """True when stderr indicates the requested model is inaccessible to this
    account (distinct from a quota wall / context overflow / transport blip).

    Conservative: a usage wall or context overflow is never a model-unavailable
    error, even if a marker overlaps, so a real quota outage can't be mis-pruned."""
    s = (stderr or "").lower()
    if is_usage_wall(s) or is_context_overflow(s):
        return False
    return any(marker in s for marker in MODEL_UNAVAILABLE_MARKERS)


# Substrings (lowercased) that indicate a TRANSPORT/network blip — a websocket
# reset, a dropped connection, a transient 502/503 — rather than the provider
# itself being out of quota or the prompt being malformed. Kept deliberately
# conservative (a transport blip clears on a short retry; a quota wall does not),
# so a misclassification can't silently swallow a real quota outage. Reused by
# both the streaming watchdog's stderr-liveness gate (issue #53) and
# FallbackAgent's reason classifier (issue #57) — ONE marker list, no duplicate.
TRANSPORT_MARKERS = (
    "connection reset", "econnreset", "websocket", "stream error",
    "temporarily unavailable", "503", "502",
)


def is_transport_error(stderr: str) -> bool:
    """True when stderr looks like a transient transport/network failure (issue #57).

    Distinct from a quota wall: the PROVIDER is fine, the connection blipped, so
    the right response is a bounded same-provider retry — not advancing to the
    next provider. Conservative on purpose: a quota wall or a context overflow is
    NEVER a transport error, even if a future marker overlaps."""
    s = (stderr or "").lower()
    if is_usage_wall(s) or is_context_overflow(s):
        return False
    return any(marker in s for marker in TRANSPORT_MARKERS)


# Substrings (lowercased) that mark a stderr line as transport/network NOISE — the
# chatter a worker emits while retrying a blipped connection. A line matching one
# of these is NOT forward progress, so the stall watchdog must NOT treat it as
# liveness (issue #53). Superset of TRANSPORT_MARKERS plus codex's own noise
# patterns ("network"/"timeout", mirrored from CodexAgent.filter_stderr) and the
# generic reset/retry chatter, so a websocket that resets every few seconds with
# zero real progress can no longer hold the worker alive until the hard timeout.
_TRANSPORT_NOISE_MARKERS = TRANSPORT_MARKERS + (
    "network", "timeout", "reset", "retry", "retrying",
)


def _is_transport_noise_line(line: str) -> bool:
    """True when a single stderr line is transport-retry noise (not real progress)."""
    s = (line or "").lower()
    return any(marker in s for marker in _TRANSPORT_NOISE_MARKERS)


# Substrings (lowercased) that mark a verifier failure as INFRA-class — the host
# environment is broken (a sibling left the venv half-installed, the build tool
# isn't on PATH, the disk filled, a permission flipped, conftest couldn't import)
# rather than the generated CODE being defective (issue #58). #50 already branches
# the adversarial loop on a verifier TIMEOUT / OOM, but any OTHER infra failure
# returns ok=False with a NORMAL returncode and falls through to "regenerate" —
# regenerating code against a problem the code can't fix. Kept deliberately
# conservative: these are heuristic, so the loop treats a hit as a SOFT signal
# (one regenerate then bail), never as ground truth.
_INFRA_MARKERS = (
    "command not found", "no module named", "no space left",
    "permission denied", "importerror while loading conftest",
)


def looks_like_infra(stderr_tail: str) -> bool:
    """True when a verifier failure looks like a broken HOST env, not bad code (issue #58).

    Conservative on purpose — the markers are heuristic ("No module named" can be
    a genuine missing-import bug in the project as easily as a half-installed
    harness venv) — so the adversarial loop uses this only as a SOFT signal:
    surface the real cause, allow exactly ONE regenerate, then bail rather than
    burn the whole iteration budget regenerating against an infra problem."""
    s = (stderr_tail or "").lower()
    return any(marker in s for marker in _INFRA_MARKERS)


# Substrings (lowercased) marking a WEDGED agent SESSION — the worker process is
# alive but its session is unrecoverably stuck, so it will never make progress and
# will eventually be stall-killed (-9). codex's exec_command tool emits this when
# its session stdin was closed and the model keeps trying to drive an interactive
# command: "write_stdin failed: stdin is closed for this session; rerun
# exec_command with tty=true to keep stdin open" (issue #62). Retrying the SAME
# wedged provider just re-wedges and burns another full AGY_STALL_SECONDS cycle, so
# this is treated as a FAST-FAIL marker (like a usage wall): fail the call now and
# let the fallback layer roll to the next provider instead of looping.
_WEDGED_SESSION_MARKERS = (
    "stdin is closed for this session",
    "rerun exec_command with tty=true",
)


def is_wedged_session(stderr: str) -> bool:
    """True when stderr shows an unrecoverably wedged agent session (issue #62).

    A wedged session never recovers and is futile to retry on the same provider —
    callers should fail fast and fall over, not consume the retry/stall budget."""
    s = (stderr or "").lower()
    return any(marker in s for marker in _WEDGED_SESSION_MARKERS)


def _post_exit_drain_grace() -> float:
    """Seconds to keep draining a worker's stdout/stderr AFTER it has exited before
    abandoning the read (issue #66). A live worker's buffered output flushes
    near-instantly once it exits and closes its pipe ends; the read only lingers
    when an orphaned grandchild (e.g. a self-check `pytest > out.txt` reparented to
    init) still holds the inherited write-end, so a few seconds is ample. Tunable
    via AGY_WORKER_DRAIN_GRACE (0 disables the bound — not recommended)."""
    try:
        return float(os.environ.get("AGY_WORKER_DRAIN_GRACE", "5") or 0)
    except Exception:
        return 5.0


# BLAS/numeric thread pools that each oversubscribe cores if left at their
# library default (= one thread per core). Pinned to 1 in worker child envs so a
# worker-spawned numeric job (and each of its xdist workers) stays bounded.
_THREAD_PIN_VARS = (
    "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS",
)


def _resource_bound_disabled() -> bool:
    val = (os.environ.get("AGY_WORKER_RESOURCE_BOUND", "1") or "1").strip().lower()
    return val in ("0", "no", "false", "off")


def apply_worker_resource_bounds(env: Dict[str, str]) -> Dict[str, str]:
    """Inject conservative resource bounds into a worker child env (issue #48).

    ``--test-cmd ... -n 2`` bounds only the orchestrator's OWN verifier. It does
    NOT constrain commands a generation/refinement step runs itself: a build step
    that runs its own ``pytest`` inherited the target repo's ``-n auto`` addopts
    (one xdist worker per core) with no BLAS thread pins, hitting ~5.6 GB inside
    the build scope. The worker CLI subprocess is the single choke point every
    such command descends from, so bounding its env propagates the
    RESOURCE-DISCIPLINE intent to everything the worker spawns.

    Bounds (all opt-out via ``AGY_WORKER_RESOURCE_BOUND=0``):
      - ``{OPENBLAS,OMP,MKL,NUMEXPR}_NUM_THREADS`` pinned to 1 — only when ABSENT,
        so an operator/parent value is respected.
      - ``PYTEST_ADDOPTS`` gains ``-n <K>`` (K = ``AGY_WORKER_PYTEST_XDIST``,
        default 2; K<=0 -> ``-p no:xdist`` serial). Appended after any existing
        value so this bound wins over a repo's ini ``-n auto`` (pytest takes the
        last ``-n``), while preserving the operator's other addopts.
      - ``PYTEST_ADDOPTS`` also gains ``-m <expr>`` when ``AGY_WORKER_PYTEST_MARKERS``
        is set (issue #49) — propagating the in-loop verifier's selection policy
        (e.g. ``not slow``) to worker-spawned bare ``pytest`` so a refinement step
        doesn't run the at-scale suite the loop excludes. Opt-in (default unset),
        because "slow" is a per-repo convention. CAVEAT: addopts is lower
        precedence than an explicit command-line ``-m`` (pytest takes the last
        ``-m``), so a worker that *explicitly* runs ``pytest -m slow`` still wins;
        the wall-clock kill (``AGY_WORKER_CMD_TIMEOUT``) is the backstop for that.

    Returns ``env`` unchanged (same object) when bounding is disabled.
    """
    if _resource_bound_disabled():
        return env
    out = dict(env)
    for var in _THREAD_PIN_VARS:
        out.setdefault(var, "1")
    try:
        k = int(os.environ.get("AGY_WORKER_PYTEST_XDIST", "2") or "2")
    except ValueError:
        k = 2
    fragments = [f"-n {k}" if k > 0 else "-p no:xdist"]
    markers = (os.environ.get("AGY_WORKER_PYTEST_MARKERS") or "").strip()
    if markers:
        fragments.append(f"-m {shlex.quote(markers)}")
    existing = (out.get("PYTEST_ADDOPTS") or "").strip()
    parts = ([existing] if existing else []) + fragments
    out["PYTEST_ADDOPTS"] = " ".join(parts)
    return out


class AgentInstance(ABC):
    """
    Abstract base class representing a single execution of an AI agent CLI.
    """
    def __init__(
        self,
        prompt: str,
        model: Optional[str] = None,
        additional_flags: Optional[Dict[str, str]] = None,
        **kwargs
    ):
        self.prompt = prompt
        self.model = model
        self.additional_flags = additional_flags or {}
        for k, v in kwargs.items():
            setattr(self, k, v)

        self.stdout = ""
        self.stderr = ""
        self.returncode: Optional[int] = None
        self.max_retries = 3
        # The live child process, tracked so it is always killed on timeout,
        # exception, or task cancellation (a losing ToT/swarm branch) instead of
        # leaking an orphaned worker CLI.
        self._current_process = None
        # The live worker's registered process-group id (Layer B teardown), so it
        # can be unregistered the moment the worker is reaped.
        self._registered_pgid = None
        # Wall-clock ceiling for a single subprocess call. A worker CLI that
        # stalls on a network read (no timeout of its own) would otherwise hang
        # the whole dispatch indefinitely. On timeout we kill it and fail fast so
        # the fallback chain can roll to the next provider. 0/unset disables.
        # Override per run with AGY_TIMEOUT (seconds).
        #
        # In streaming mode `timeout` is reinterpreted as the IDLE ceiling: the
        # deadline is extended as long as the child keeps emitting output, so a
        # legitimately long turn on a slow-test-gate repo (which streams edit/
        # verify traces the whole time) is no longer discarded mid-progress. The
        # extension is hard-capped by `absolute_timeout` below, and a full
        # `timeout` window with NO new output is still treated as a kill. The
        # non-streaming path keeps the flat wall-clock semantics. See issue #28.
        self.timeout = float(os.environ.get("AGY_TIMEOUT", "2400") or 0)
        # Absolute wall-clock ceiling for a single streaming call — the hard cap
        # on liveness-based extension. 0/unset => default to ABSOLUTE_TIMEOUT_FACTOR
        # x timeout. Override with AGY_ABSOLUTE_TIMEOUT (seconds).
        self.absolute_timeout = float(os.environ.get("AGY_ABSOLUTE_TIMEOUT", "0") or 0)
        # Hard per-worker-call wall-clock kill that fires even while the child is
        # actively emitting output (issue #49). The orchestrator cannot wrap a
        # command the worker CLI runs *internally* (e.g. a step running its own
        # `pytest -m slow`) in `timeout`, but it CAN bound the worker call that
        # contains it: the idle watchdog (AGY_STALL_SECONDS) never fires on a
        # long-but-chatty command, so without this a single such command can block
        # a step for the better part of an hour. 0/unset disables (no regression of
        # the #28 long-active-turn allowance); set AGY_WORKER_CMD_TIMEOUT (seconds)
        # on small/mission-critical hosts. Composes with absolute_timeout: the
        # TIGHTER of the two wins (see _absolute_cap).
        self.worker_cmd_timeout = float(os.environ.get("AGY_WORKER_CMD_TIMEOUT", "0") or 0)
        # Last time the child emitted output on either stream (monotonic). Shared
        # between the stream drain, the watchdog, and the liveness-aware wait.
        self._last_progress: float = 0.0
        # Whether THIS attempt has ever produced real forward-progress output
        # (stdout, or non-transport-noise stderr). Set by _mark_progress, reset at
        # each attempt start. Read by the idle-timeout handler so a SILENT
        # (zero-output) wedge that hits the idle ceiling — with both the silence
        # ceiling and stall_seconds disabled (the #75 OLD gap) — is classified as
        # a distinct WATCHDOG_STALLED rather than folded into a generic idle
        # timeout, so the fallback layer can route it on the stall rule and
        # telemetry can tell it apart from an emit-then-hang call.
        self._any_output: bool = False

        # Streaming watchdog budgets (opt-in; 0/unset disables that signal).
        # max_output_bytes: kill if the child has emitted more than this on stdout.
        # stall_seconds: kill if no output has been observed for this many seconds.
        # Per-call callers can also set self.max_output_bytes / self.stall_seconds
        # directly (e.g. orchestration picks per-config budgets from a CalibrationTable).
        self.max_output_bytes = int(os.environ.get("AGY_MAX_OUTPUT_BYTES", "0") or 0)
        self.stall_seconds = float(os.environ.get("AGY_STALL_SECONDS", "0") or 0)
        # Transport-degradation bound (issues #72/#73). The #53 transport-stall
        # heuristic is gated on transport_noise_only / _last_progress, both of
        # which a busy-failing provider RESETS by interleaving ordinary stdout
        # chatter between its websocket-reset stderr lines — so a chatty-but-wedged
        # codex (sustained "Connection reset by peer (os error 104)", subprocess
        # alive retrying internally for ~72 min) never trips either stall and the
        # call never terminates, so FallbackAgent never advances and AGY_STALL_SECONDS
        # never fires. This tracker is DECOUPLED from _last_progress / stdout resets:
        # it counts genuine transport errors (is_transport_error, NOT the broader
        # noise list) across a degraded "spell" that survives interleaved progress.
        # Default-ON and conservative — a HEALTHY call emits ZERO transport errors,
        # so a default-on bound can never trip on it. 0 disables each signal.
        #   transport_max_errors:     cumulative transport-error lines that trip a spell.
        #   transport_max_seconds:    max wall-clock a degraded spell may persist.
        #   transport_recovery_window: seconds with NO transport error that clears a spell.
        self.transport_max_errors = int(os.environ.get("AGY_TRANSPORT_MAX_ERRORS", "25") or 0)
        self.transport_max_seconds = float(os.environ.get("AGY_TRANSPORT_MAX_SECONDS", "300") or 0)
        self.transport_recovery_window = float(
            os.environ.get("AGY_TRANSPORT_RECOVERY_WINDOW", "60") or 0)
        # CUMULATIVE transport-degradation signal (long-run fuzz-harden). The
        # per-SPELL bounds above measure only the CURRENT contiguous spell and are
        # HARD-RESET to zero on every recovery window of clean output. Two chronic
        # wedge cadences dodge that reset forever and stay invisible to the spell:
        #   (a) a provider that flaps ONE transport error then a clean gap just OVER
        #       recovery_window, repeated indefinitely — each gap closes the spell and
        #       zeroes the count, so the count never accumulates and never trips; and
        #   (b) a provider that degrades for nearly max_seconds, recovers for one
        #       window, then re-degrades, for hours — no single contiguous spell ever
        #       exceeds either per-spell bound while it is operationally broken.
        # The cumulative signal SURVIVES single recovery windows: it counts genuine
        # transport errors AND degraded wall-clock across the WHOLE call and DECAYS
        # SLOWLY (not a hard reset) during sustained clean output, so a chronic
        # flapper net-accumulates and eventually trips WATCHDOG_TRANSPORT_STALL while
        # a genuine one-off blip followed by SUSTAINED clean output decays back toward
        # zero and never trips. Decay begins only AFTER a full recovery window of
        # clean output (so a brief interleaved gap can't erase the accumulation) and
        # then removes `transport_decay_per_window` of accumulated weight per FURTHER
        # recovery window of clean time. A flapper whose clean gaps barely exceed one
        # window therefore decays far less than the +1 each error adds (net positive);
        # a blip that truly recovers sees many clean windows and decays to nothing.
        # The cumulative bounds REUSE transport_max_errors / transport_max_seconds, so
        # there is no new bound to tune; the decay rate is the only addition. A HEALTHY
        # call emits ZERO transport errors, so this can never arm or trip on it.
        # Tunable via AGY_TRANSPORT_DECAY_PER_WINDOW (0 disables decay = pure
        # cumulative, never forgiving — not recommended).
        self.transport_decay_per_window = float(
            os.environ.get("AGY_TRANSPORT_DECAY_PER_WINDOW", "1.0") or 0)
        # SILENCE ceiling (issue #75). The watchdog's STALLED trip (no output at
        # all) is gated on stall_seconds>0, so a SILENTLY wedged worker (emitted
        # NOTHING — no stdout, no transport errors) with stall_seconds unarmed
        # (env unset, calibration miss, or a FallbackAgent sub the post-construct
        # arm hook never reached) trips NOTHING and runs to the idle ceiling /
        # absolute cap / the run-level backstop, discarding healthy completed
        # steps. This DEFAULT-ON ceiling trips WATCHDOG_STALLED when a call has
        # emitted NOTHING for this many seconds, INDEPENDENT of stall_seconds. The
        # watchdog already loops by default via the transport bound, and the sub
        # reads this env default in __init__, so it protects the fallback path
        # with no propagation. It fires ONLY when no output was EVER produced — an
        # emit-then-quiet call (reasoning between bursts) is governed by
        # stall_seconds / the idle timeout, not this. Default 600s = codex's
        # calibration default, far above any healthy first-output latency. 0
        # disables.
        self.silence_max_seconds = float(
            os.environ.get("AGY_SILENCE_MAX_SECONDS", "600") or 0)
        # Set by the watchdog when it trips so callers (and FallbackAgent) can
        # distinguish a runaway from a normal failure. Cleared at each run start.
        self._watchdog_reason: Optional[str] = None
        # Telemetry recorded for every completed call (wall_ms always; out_bytes
        # only when streaming). Sinks (ledger, calibration) read these.
        self.last_wall_ms: Optional[float] = None
        self.last_out_bytes: Optional[int] = None
        self.last_usage: Optional[Dict[str, object]] = None
        # Optional dashboard/event-bus callback. Best-effort only: failures in
        # observability must never affect execution.
        self.event_callback: Optional[Callable[[dict], None]] = None
        # Working directory the worker child process runs in. None = inherit
        # whatever cwd the parent (harness/dashboard) was launched in. The
        # harness sets this to its --out-dir so a worker invocation from
        # another repo doesn't pollute AgentOrch itself.
        self.cwd: Optional[str] = None
        # Extra environment variables to inject into the child subprocess. Empty
        # by default (child inherits the parent env unchanged). Subclasses set
        # this to override/add vars for their CLI (e.g. AgyAgent neuters BROWSER
        # so an expired-token OAuth flow can't pop a browser inside a headless run).
        self.extra_env: Dict[str, str] = {}

    @classmethod
    @abstractmethod
    async def get_available_models(cls) -> List[str]:
        """
        Dynamically query the CLI for available models.
        """
        pass

    @classmethod
    @abstractmethod
    async def get_model_usage(cls, model: str) -> float:
        """
        Dynamically query the CLI for remaining usage percentage of a model.
        Returns a float between 0.0 and 100.0.
        """
        pass

    @abstractmethod
    def build_command(self, piped_input: Optional[str] = None) -> List[str]:
        """
        Build the command line arguments for the agent CLI execution.
        """
        pass

    def filter_stderr(self, stderr: str) -> str:
        """
        Filter out expected network errors or verbosely piped logs.
        Can be overridden by subclasses.
        """
        return stderr

    # --- template-method hooks (override per agent) ----------------------------
    # These let every agent share the one hardened run loop below (retry/timeout/
    # backoff/kill/cancel) while customizing only how the prompt is delivered and
    # how the raw stdout is interpreted.

    def _stdin_bytes(self, piped_input: Optional[str] = None) -> Optional[bytes]:
        """Bytes to feed the child on stdin, or None to pass nothing on stdin.

        Default: None (prompt is carried in argv / a file by build_command).
        Override (e.g. ClaudeAgent) to deliver the prompt via stdin and dodge
        ARG_MAX limits on large prompts."""
        return None

    def _postprocess(self, raw_stdout: str) -> str:
        """Transform decoded stdout into the final result string.

        Default: return it unchanged. Override (claude/grok) to unwrap a JSON
        envelope and capture a resumable session id for warm-cache reuse."""
        return raw_stdout

    def _augment_failure_stderr(self, raw_stdout: str, stderr: str) -> str:
        """Hook: fold OUT-OF-BAND failure telemetry into ``stderr`` on a non-zero
        exit, BEFORE the usage-wall / context-overflow / wedged classification.

        Default: return ``stderr`` unchanged (byte-identical for every agent that
        does not override). ``CodexAgent`` overrides this to read its rollout JSONL
        — the ONLY place codex reports a real quota wall (rate_limits.used_percent),
        invisible to the stderr-only classifier (issue #78) — and append a synthetic
        ``usage limit`` marker so ``is_usage_wall`` fires and the fallback layer
        demotes/cycles the walled provider instead of retrying it 3x/step."""
        return stderr

    def _cleanup(self) -> None:
        """Release any per-call resources (e.g. a temp prompt file). No-op by default."""
        pass

    def _worker_name(self) -> str:
        name = self.__class__.__name__.lower()
        for worker in ("codex", "claude", "agy", "grok"):
            if worker in name:
                return worker
        return "agy"

    # ------------------------------------------------------------------ #
    # Resolved (effective) identity for observability.
    #
    # The configured ``model``/``effort`` can be an INTERNAL ALIAS that the
    # CLI command-builder rewrites before exec (e.g. codex maps "standard" ->
    # gpt-5.3-codex-spark and "max" -> reasoning_effort=xhigh). An observer
    # (dashboard/meta) that prints the raw alias shows the operator
    # something they didn't pick and can't recognise. These resolvers surface
    # the value the CLI will ACTUALLY run with. The base is identity; only the
    # providers that alias override the classmethods.
    # ------------------------------------------------------------------ #
    @classmethod
    def resolve_effective_model(cls, model: Optional[str]) -> Optional[str]:
        return model

    @classmethod
    def resolve_effective_effort(cls, effort: Optional[str]) -> Optional[str]:
        return effort

    def effective_model(self) -> Optional[str]:
        """The model the worker CLI will actually run (aliases resolved)."""
        return type(self).resolve_effective_model(self.model)

    def effective_effort(self) -> Optional[str]:
        """The reasoning-effort the worker CLI will actually use (aliases resolved)."""
        return type(self).resolve_effective_effort(getattr(self, "effort", None))

    def _emit_event(self, event: dict) -> None:
        cb = self.event_callback
        if cb is None:
            return
        try:
            cb(dict(event or {}))
        except Exception:
            pass

    def _events_from_stdout_line(self, line: str) -> List[dict]:
        return []

    def _events_from_stderr_line(self, line: str) -> List[dict]:
        txt = line.rstrip("\n")
        if not txt:
            return []
        return [{"kind": "stderr", "text": txt, "data": {}}]

    def _events_from_stdout_complete(self, raw_stdout: str) -> List[dict]:
        return []

    def _child_env(self) -> Optional[Dict[str, str]]:
        """Environment for the child subprocess: parent env, plus conservative
        worker resource bounds (issue #48), plus self.extra_env (which always
        wins) and minus the Ollama key, which no CLI worker uses. Returns None to
        inherit the parent env unchanged when there is no key to drop and
        nothing to add — i.e. no extra_env AND resource bounding is disabled —
        preserving prior behavior exactly on that path."""
        # Imported here because that package imports this module.
        from agy_orchestrator.core.agents.ollama_worker import KEY_VARIABLE

        parent = {name: value for name, value in os.environ.items() if name != KEY_VARIABLE}
        if _resource_bound_disabled():
            return {**parent, **self.extra_env} if self.extra_env or KEY_VARIABLE in os.environ else None
        return {**apply_worker_resource_bounds(parent), **self.extra_env}

    @staticmethod
    def _to_int_token(value: object) -> Optional[int]:
        if value is None or isinstance(value, bool):
            return None
        try:
            iv = int(value)
        except Exception:
            return None
        return iv if iv >= 0 else None

    def _extract_usage(self, raw_stdout: str, raw_stderr: str) -> Dict[str, object]:
        """Best-effort token usage extraction from normal CLI output.

        Subclasses override this when their CLI emits usage counts in
        non-interactive output. Failures must degrade to "unavailable".
        """
        return {
            "token_source": "unavailable",
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_tokens": None,
            "total_tokens": None,
        }

    def _emit_usage_event(self, raw_stdout: str, raw_stderr: str, *,
                          attempt: int, success: bool) -> None:
        usage: Dict[str, object]
        try:
            usage = dict(self._extract_usage(raw_stdout, raw_stderr) or {})
        except Exception:
            usage = {}
        token_source = str(usage.get("token_source") or "unavailable")
        if token_source not in {"cli", "unavailable"}:
            token_source = "unavailable"
        usage_data = {
            "usage_kind": "call",
            "token_source": token_source,
            "input_tokens": self._to_int_token(usage.get("input_tokens")),
            "output_tokens": self._to_int_token(usage.get("output_tokens")),
            "cache_read_tokens": self._to_int_token(usage.get("cache_read_tokens")),
            "total_tokens": self._to_int_token(usage.get("total_tokens")),
            "attempt": attempt,
            "success": bool(success),
            "worker": self._worker_name(),
            "model": self.model,
        }
        self.last_usage = dict(usage_data)
        self._emit_event({"kind": "usage", "data": usage_data})

    async def _stream_communicate(self, process, stdin_bytes: Optional[bytes] = None,
                                  *, max_output_bytes: int = 0,
                                  stall_seconds: float = 0) -> Tuple[bytes, bytes]:
        """Drain stdout+stderr concurrently, echoing stderr live to our stderr.

        Returns the full (stdout_bytes, stderr_bytes) so callers behave exactly
        as with ``process.communicate()`` — the only difference is that the
        child's stderr is mirrored to our own stderr line-by-line as it arrives,
        which makes a long build's progress tailable instead of buffered. Feeds
        ``stdin_bytes`` (if any) concurrently so stdin-delivered prompts also stream.

        When ``max_output_bytes`` or ``stall_seconds`` is set, a streaming watchdog
        kills the child if the corresponding budget is exceeded and records the
        trip reason on ``self._watchdog_reason`` so the caller can distinguish a
        runaway from a hard failure. The watchdog is conservative — defaults are
        disabled, thresholds are intended to come from a per-config CalibrationTable.
        """

        async def _feed() -> None:
            if stdin_bytes is None or process.stdin is None:
                return
            try:
                process.stdin.write(stdin_bytes)
                await process.stdin.drain()
            except Exception:
                pass
            finally:
                try:
                    process.stdin.close()
                except Exception:
                    pass

        # Mutable state shared with the watchdog: byte tally on stdout (for the
        # verbose-runaway budget), and a single last-progress timestamp that
        # advances on output from EITHER stream. Stderr is where workers do
        # most of their visible work (codex exec lines + apply_patch traces,
        # claude/agy/grok status, network-retry messages); treating its silence
        # as "stalled" was a false-positive farm — codex's normal recovery from
        # network blips looks like a stall under stdout-only progress tracking.
        out_total = [0]
        any_output = [False]
        # Whether any TRANSPORT-NOISE stderr line has been seen since the last real
        # progress. A worker can stay alive emitting "connection reset / retrying"
        # on stderr every few seconds while making zero forward progress; that is a
        # transport STALL, not liveness. We label such a trip distinctly so
        # FallbackAgent can re-route immediately rather than burn the hard timeout
        # (issue #53). Reset whenever real progress (stdout, or non-noise stderr)
        # advances the stall clock.
        transport_noise_only = [False]
        # Transport-degradation "spell" state (issues #72/#73). DELIBERATELY NOT
        # reset by _mark_progress / stdout: a chatty-but-wedged provider interleaves
        # ordinary stdout between its websocket-reset stderr lines, which is exactly
        # what defeats the transport_noise_only heuristic above. We count GENUINE
        # transport-error lines (is_transport_error) across a spell that survives
        # that interleaving, and let a recovery window of clean output clear it.
        #   transport_err_count: cumulative transport errors in the active spell.
        #   transport_spell_start: monotonic time the active spell began.
        #   last_transport_err: monotonic time of the most recent transport error.
        #   transport_spell_active: whether a degraded spell is currently open.
        transport_err_count = [0]
        transport_spell_start = [0.0]
        last_transport_err = [0.0]
        transport_spell_active = [False]
        # CUMULATIVE transport state — survives single recovery windows (the spell
        # state above does NOT, by design). Decoupled from the spell so a chronic
        # flapper that keeps closing+reopening spells still accumulates here, and
        # decays slowly (never hard-resets) during sustained clean output.
        #   transport_cum_errors:   weighted cumulative transport-error count.
        #   transport_cum_degraded: cumulative degraded wall-clock seconds.
        #   last_cum_event:         monotonic time the cumulative state last moved
        #                           (an error counted, or decay applied) — so clean
        #                           time since then can be measured at each tick.
        transport_cum_errors = [0.0]
        transport_cum_degraded = [0.0]
        last_cum_event = [0.0]
        # Reset the shared last-progress clock at the start of this attempt so a
        # stale value from a prior attempt can't make the liveness wait think the
        # child is already idle.
        self._last_progress = time.monotonic()

        def _mark_progress() -> None:
            self._last_progress = time.monotonic()
            any_output[0] = True
            self._any_output = True
            transport_noise_only[0] = False

        def _emit_line(line: bytes, echo: bool, stream: str) -> None:
            if echo:
                sys.stderr.buffer.write(line)
                sys.stderr.buffer.flush()
            text = line.decode(errors="replace")
            # stdout is always forward progress. A stderr line counts as progress
            # only when it is NOT transport-retry noise: real worker chatter
            # (codex exec lines, apply_patch traces, status) advances the stall
            # clock, but "connection reset / retrying" spam does not (issue #53).
            # Transport-degradation tracking (issues #72/#73): a GENUINE transport
            # error on stderr opens or extends a degraded spell. CRITICAL: this is
            # independent of _mark_progress / stdout — it must NOT be reset by the
            # interleaved progress that a chatty-but-wedged provider emits (that
            # interleaving is the whole bug). Use is_transport_error (the conservative
            # COUNTING helper) so generic "timeout"/"retry"/"network" chatter — which
            # the broader noise list matches — does not over-count. A usage wall /
            # context overflow is never a transport error (excluded in the helper).
            if stream == "stderr" and is_transport_error(text):
                now_te = time.monotonic()
                if not transport_spell_active[0]:
                    transport_spell_active[0] = True
                    transport_spell_start[0] = now_te
                    transport_err_count[0] = 1
                else:
                    transport_err_count[0] += 1
                # CUMULATIVE accrual (survives recovery windows). Each genuine
                # transport error adds 1 to the cumulative error weight, and the
                # wall-clock GAP since the previous transport error is credited to
                # cumulative degraded time when that gap is short (still inside the
                # recovery window) — i.e. the provider stayed degraded through it.
                # A gap LONGER than the recovery window is treated as genuine clean
                # time, not degraded, so it doesn't inflate the degraded total.
                if last_transport_err[0] > 0:
                    gap = now_te - last_transport_err[0]
                    if (self.transport_recovery_window <= 0
                            or gap <= self.transport_recovery_window):
                        transport_cum_degraded[0] += gap
                transport_cum_errors[0] += 1.0
                last_cum_event[0] = now_te
                last_transport_err[0] = now_te
            if stream == "stdout":
                _mark_progress()
            elif _is_transport_noise_line(text):
                transport_noise_only[0] = True
            elif is_wedged_session(text):
                # A wedged-session error line (codex stdin-closed, #62) is NOT
                # forward progress — counting it as liveness would keep a frozen
                # session alive past the stall budget. Leave the stall clock alone
                # so genuine silence trips on schedule and the call fails over.
                pass
            else:
                _mark_progress()
            try:
                if stream == "stdout":
                    events = self._events_from_stdout_line(text)
                else:
                    events = self._events_from_stderr_line(text)
            except Exception:
                events = []
            for event in events:
                self._emit_event(event)

        async def _drain(reader, chunks, echo: bool, count: bool, stream: str) -> None:
            if reader is None:
                return
            # Read fixed-size chunks instead of readline(): readline() on the
            # default 64 KiB StreamReader raises LimitOverrunError ("Separator is
            # not found, and chunk exceed the limit") on any single line longer
            # than 64 KiB with no newline — common for claude emitting one long
            # JSON payload — failing the attempt deterministically on every retry.
            # Chunked reads are immune to line length. We still re-split on '\n'
            # before dispatching to the per-line event consumers, because the
            # stream-json adapters (load_json_line) require exactly one JSON
            # object per line. The full byte stream is reconstructed identically
            # from `chunks`, so raw_stdout / usage extraction are byte-for-byte
            # unchanged. See issue #30.
            buf = bytearray()
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                chunks.append(data)
                # NOTE: progress is no longer bumped per-chunk. It is bumped
                # per-LINE in _emit_line, because a stderr line is only liveness
                # when it is NOT transport-retry noise (issue #53) — a decision
                # that can only be made after the line is decoded. stdout always
                # counts (see _mark_progress in _emit_line).
                if count:
                    # Byte budget tallies stdout only: runaway-verbose tax
                    # (e.g. claude:haiku spitting 4528 tokens on calc3) lands
                    # on stdout. Stderr volume is normal worker chatter.
                    out_total[0] += len(data)
                buf.extend(data)
                # Emit every complete (newline-terminated) line; keep the partial
                # remainder buffered for the next read.
                nl = buf.find(b"\n")
                while nl >= 0:
                    _emit_line(bytes(buf[: nl + 1]), echo, stream)
                    del buf[: nl + 1]
                    nl = buf.find(b"\n")
            # Flush any trailing newline-less final segment at EOF (matches the
            # final non-terminated chunk readline() used to return).
            if buf:
                _emit_line(bytes(buf), echo, stream)

        # Signalled the instant the child is reaped, so the watchdog stops waiting
        # immediately on a finished call instead of holding it for up to a full 2s
        # poll slice (the residual streaming tail — issue: single-run speed). The 2s
        # cadence is PRESERVED for the stall/verbose budget checks via the timeout.
        exited = asyncio.Event()

        async def _await_exit() -> None:
            # Detect the worker's REAL exit by polling the child-watcher-set
            # returncode, NOT `await process.wait()`. asyncio couples an
            # already-awaiting wait() to pipe EOF (it resolves only at
            # connection-lost), so an orphaned grandchild holding the inherited
            # stdout pipe would make wait() — and thus this watcher and the whole
            # gather — block until that orphan dies (the #66 deadlock). returncode
            # flips the instant the process is reaped, independent of the pipes.
            try:
                while process.returncode is None:
                    await asyncio.sleep(0.1)
            finally:
                exited.set()

        # Transport-degradation bound is armed when either of its bounds is set
        # (issues #72/#73). It is INDEPENDENT of max_output_bytes / stall_seconds,
        # so the watchdog must run even when those are disabled.
        transport_max_errors = self.transport_max_errors
        transport_max_seconds = self.transport_max_seconds
        transport_recovery_window = self.transport_recovery_window
        transport_armed = transport_max_errors > 0 or transport_max_seconds > 0
        # SILENCE ceiling (issue #75): default-on, fires INDEPENDENT of
        # stall_seconds when the call has emitted NOTHING at all.
        silence_max_seconds = self.silence_max_seconds
        silence_armed = silence_max_seconds > 0

        async def _watchdog() -> None:
            # Wake on child-exit OR every 2s, whichever comes first; 2s is cheap
            # relative to subprocess scheduling, fine-grained enough that a runaway
            # emitting 10KB/s trips within one tick of budget.
            if (max_output_bytes <= 0 and stall_seconds <= 0
                    and not transport_armed and not silence_armed):
                return
            while process.returncode is None:
                try:
                    await asyncio.wait_for(exited.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
                # Child finished within the slice — exit now, no spurious budget
                # check, no tail. (process.wait() in _await_exit set the returncode.)
                if process.returncode is not None:
                    return
                if max_output_bytes > 0 and out_total[0] > max_output_bytes:
                    self._watchdog_reason = WATCHDOG_VERBOSE
                    logger.warning("watchdog: VERBOSE trip — %d bytes > budget %d; killing",
                                   out_total[0], max_output_bytes)
                    self._killpg_tree(process)
                    return
                # Transport-degradation trip (issues #72/#73): a degraded spell that
                # accumulates too many genuine transport errors or persists too long.
                # INDEPENDENT of stall_seconds and of transport_noise_only — the spell
                # state is NOT reset by the interleaved stdout chatter that a busy-
                # failing provider emits, which is exactly why the #53 heuristics miss
                # the chatty-but-wedged case. A recovery window of clean output (no
                # transport error) clears the spell first, so a transient blip that
                # recovers can never trip (no false positive on a healthy/recovered call).
                if transport_armed and transport_spell_active[0]:
                    now_wd = time.monotonic()
                    if (transport_recovery_window > 0
                            and (now_wd - last_transport_err[0]) > transport_recovery_window):
                        # No transport error for the recovery window -> genuine
                        # recovery; close the spell so it can't trip on stale state.
                        transport_spell_active[0] = False
                        transport_err_count[0] = 0
                    elif ((transport_max_errors > 0
                           and transport_err_count[0] >= transport_max_errors)
                          or (transport_max_seconds > 0
                              and (now_wd - transport_spell_start[0]) > transport_max_seconds)):
                        self._watchdog_reason = WATCHDOG_TRANSPORT_STALL
                        which = ("error-count %d>=%d" % (transport_err_count[0], transport_max_errors)
                                 if (transport_max_errors > 0
                                     and transport_err_count[0] >= transport_max_errors)
                                 else "spell-duration %.0fs>%.0fs" % (
                                     now_wd - transport_spell_start[0], transport_max_seconds))
                        logger.warning(
                            "watchdog: TRANSPORT DEGRADATION trip — %s of sustained "
                            "transport errors (chatty-but-wedged provider); killing", which)
                        self._killpg_tree(process)
                        return
                # CUMULATIVE transport-degradation trip (long-run fuzz-harden).
                # INDEPENDENT of the spell above: the spell hard-resets on every
                # recovery window, so two chronic cadences dodge it forever — a
                # slow flapper (one error then a clean gap just OVER the recovery
                # window, repeated) and a degrade/recover/re-degrade provider broken
                # for hours with no single contiguous spell exceeding a bound. The
                # cumulative weight survives single recovery windows and only DECAYS
                # SLOWLY during SUSTAINED clean output, so a chronic flapper net-
                # accumulates and trips while a genuine one-off blip that truly
                # recovers (many clean windows) decays back to zero and never trips.
                if transport_armed and (transport_cum_errors[0] > 0
                                        or transport_cum_degraded[0] > 0):
                    now_cum = time.monotonic()
                    # Apply decay for clean time accrued since the last cumulative
                    # event, but ONLY for clean time BEYOND the first recovery window
                    # (a brief interleaved gap must not erase the accumulation — that
                    # is precisely the interleaving that defeats the spell). Beyond
                    # that grace window we remove transport_decay_per_window of weight
                    # per recovery window of sustained clean time. Default-on; with
                    # the decay knob 0 the cumulative weight never forgives.
                    rw = transport_recovery_window
                    decay = self.transport_decay_per_window
                    if rw > 0 and decay > 0:
                        clean = now_cum - (last_cum_event[0] or now_cum)
                        if clean > rw:
                            windows = (clean - rw) / rw
                            shed = windows * decay
                            transport_cum_errors[0] = max(0.0, transport_cum_errors[0] - shed)
                            transport_cum_degraded[0] = max(
                                0.0, transport_cum_degraded[0] - shed * rw)
                            last_cum_event[0] = now_cum
                    if ((transport_max_errors > 0
                         and transport_cum_errors[0] >= transport_max_errors)
                            or (transport_max_seconds > 0
                                and transport_cum_degraded[0] > transport_max_seconds)):
                        self._watchdog_reason = WATCHDOG_TRANSPORT_STALL
                        which = (
                            "cumulative-errors %.0f>=%d" % (
                                transport_cum_errors[0], transport_max_errors)
                            if (transport_max_errors > 0
                                and transport_cum_errors[0] >= transport_max_errors)
                            else "cumulative-degraded %.0fs>%.0fs" % (
                                transport_cum_degraded[0], transport_max_seconds))
                        logger.warning(
                            "watchdog: TRANSPORT DEGRADATION trip — %s across recovery "
                            "windows (chronic flapping provider); killing", which)
                        self._killpg_tree(process)
                        return
                if stall_seconds > 0 and (time.monotonic() - self._last_progress) > stall_seconds:
                    # `_last_progress` advances on REAL progress only (stdout, or
                    # non-noise stderr); transport-retry noise does not move it.
                    # Two stall shapes trip here:
                    #   (a) classic STALL — no real progress has EVER occurred (the
                    #       worker froze before producing anything). A worker that
                    #       emitted, then went briefly silent, may be reasoning
                    #       between bursts, so we don't trip in that case — the hard
                    #       wall-timeout (AGY_TIMEOUT) still catches genuine hangs.
                    #   (b) TRANSPORT stall — the only thing on stderr since the last
                    #       real progress is "connection reset / retrying" spam, which
                    #       previously kept the worker alive until the hard timeout
                    #       (~40 min wasted, issue #53). Trip distinctly so the
                    #       fallback layer can re-route NOW.
                    if transport_noise_only[0]:
                        self._watchdog_reason = WATCHDOG_TRANSPORT_STALL
                        logger.warning(
                            "watchdog: TRANSPORT STALL trip — only transport-retry "
                            "noise for %.0fs, no forward progress; killing",
                            stall_seconds)
                        self._killpg_tree(process)
                        return
                    # NOTE: the plain "no output at all" STALLED case is handled by
                    # the silence guard below (silence_bound == stall_seconds when
                    # stall_seconds>0), so it is not duplicated here.
                # SILENCE ceiling (issue #75): a call that has emitted NOTHING at
                # all for the silence bound trips WATCHDOG_STALLED, INDEPENDENT of
                # whether stall_seconds was armed. When stall_seconds>0 it acts as
                # the bound (subsuming the old plain-STALL branch); otherwise the
                # default-on silence_max_seconds bounds an unarmed silent wedge
                # (the #75 root condition: stall_seconds==0 and no transport
                # errors). It fires ONLY when no output was EVER produced — an
                # emit-then-quiet call (reasoning between bursts) keeps any_output
                # True and is left to stall_seconds / the idle timeout.
                silence_bound = stall_seconds if stall_seconds > 0 else silence_max_seconds
                if (silence_bound > 0 and not any_output[0]
                        and (time.monotonic() - self._last_progress) > silence_bound):
                    self._watchdog_reason = WATCHDOG_STALLED
                    logger.warning(
                        "watchdog: SILENCE STALL trip — no output at all for "
                        "%.0fs; killing", silence_bound)
                    self._killpg_tree(process)
                    return

        out_chunks: List[bytes] = []
        err_chunks: List[bytes] = []
        # Capture the worker's process-group id while it is ALIVE so its orphaned
        # descendants can be reaped after it exits — by then proc.pid is gone and
        # getpgid would fail (#66).
        try:
            worker_pgid = os.getpgid(process.pid)
        except Exception:
            worker_pgid = None
        # Capture the stdout/stderr pipe inodes NOW (while the transports are live)
        # so that if a grandchild escapes the worker's process group and orphans
        # past exit, we can still find and kill the actual fd-holder by inode (#80).
        pipe_inodes = [
            self._pipe_inode(process.stdout),
            self._pipe_inode(process.stderr),
        ]

        feed_task = asyncio.ensure_future(_feed())
        out_task = asyncio.ensure_future(
            _drain(process.stdout, out_chunks, echo=False, count=True, stream="stdout"))
        err_task = asyncio.ensure_future(
            _drain(process.stderr, err_chunks, echo=True, count=False, stream="stderr"))
        wd_task = asyncio.ensure_future(_watchdog())
        exit_task = asyncio.ensure_future(_await_exit())

        # Wait for the worker to exit — its own completion, or a watchdog kill. The
        # _feed and _watchdog tasks wind down on their own around that point.
        await exit_task

        # #66: the worker is dead, but a grandchild it spawned (e.g. an `agy
        # --print` self-check `pytest > out.txt`) can be reparented to init while
        # still holding the inherited stdout/stderr pipe write-end. The _drain
        # reads would then NEVER see EOF and this gather would hang forever — the
        # orchestrator wedged in ep_poll on a pipe held only by an orphan (a hard
        # deadlock, strictly worse than the #61 verifier leak). Reap the whole
        # process group so those fds close; then BOUND the drains so even a
        # grandchild that escaped the group (its own setsid) can't wedge the call.
        if worker_pgid is not None:
            try:
                os.killpg(worker_pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        grace = _post_exit_drain_grace()
        try:
            if grace > 0:
                await asyncio.wait_for(asyncio.gather(out_task, err_task), timeout=grace)
            else:
                await asyncio.gather(out_task, err_task)
        except asyncio.TimeoutError:
            logger.warning(
                "worker pipe still open %.1fs after exit (orphan holding the fd?); "
                "abandoning the drain so the call can return (#66)", grace)
            # #80: don't just abandon the drain — KILL the orphan that's holding the
            # fd. killpg(worker_pgid) above missed it because it ran in its own
            # session/group (a worker-spawned `make check` -> `pytest -n auto` tree).
            # Match by the shared pipe inode so the actual fd-holder dies regardless
            # of session escaping, instead of running unbounded post-exit.
            try:
                self._kill_pipe_fd_holders(pipe_inodes, reason="post-exit drain timeout")
            except Exception as _exc:  # never let cleanup block the return
                logger.debug("#80 fd-holder kill raised: %s", _exc)
            out_task.cancel()
            err_task.cancel()
        # Wind down the helper tasks and collect everything (swallow cancellations).
        if not feed_task.done():
            feed_task.cancel()
        if not wd_task.done():
            wd_task.cancel()
        await asyncio.gather(
            out_task, err_task, feed_task, wd_task, return_exceptions=True)
        await process.wait()
        # Verbose-runaway is a trip even when the child dumped a pathological amount
        # of output and then EXITED before a 2s poll tick caught it (the watchdog now
        # wakes immediately on exit, so it no longer trips post-hoc inside the loop).
        # out_total is fully drained here, so do the final budget check — preserves
        # the FallbackAgent re-route on a completed runaway. Stall is deliberately
        # NOT re-checked: a child that exited is not stalled.
        if (not self._watchdog_reason and max_output_bytes > 0
                and out_total[0] > max_output_bytes):
            self._watchdog_reason = WATCHDOG_VERBOSE
            logger.warning("watchdog: VERBOSE trip (post-exit) — %d bytes > budget %d",
                           out_total[0], max_output_bytes)
        # #69: close the subprocess transport IN-loop so its pipe fds are released
        # now and it is not left for the garbage collector to finalize AFTER the
        # event loop has been torn down — the source of the "RuntimeError: Event
        # loop is closed" noise from BaseSubprocessTransport.__del__ at master-run
        # teardown. (Child reaping itself is handled by the group kill above / #66.)
        self._close_transport(process)
        self.last_out_bytes = out_total[0]
        return b"".join(out_chunks), b"".join(err_chunks)

    @staticmethod
    def _close_transport(proc: "asyncio.subprocess.Process") -> None:
        """Close a finished subprocess's transport in-loop (best-effort, #69).

        asyncio.subprocess leaves a BaseSubprocessTransport whose __del__ logs
        "RuntimeError: Event loop is closed" if it is garbage-collected after the
        loop is gone. Closing it here releases the pipe fds and avoids that noise."""
        try:
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()
        except Exception:
            pass

    @staticmethod
    def _killpg_tree(proc: "asyncio.subprocess.Process") -> None:
        """SIGKILL the child's ENTIRE process group, not just the child.

        The worker is spawned with start_new_session=True, so it leads its own
        process group and every descendant (e.g. a `codex exec` grandchild
        running `make check`) shares that pgid. Killing the group reaps the whole
        tree; killing only the child lets the grandchild escape, reparent to init,
        and keep running — the runaway-codex failure mode. Falls back to a plain
        child kill if the group lookup/kill fails (e.g. it already exited)."""
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.kill()
        except Exception:
            pass

    @staticmethod
    def _pipe_inode(stream) -> Optional[str]:
        """Return the 'pipe:[N]' inode string for an asyncio subprocess read
        stream, or None. Used to identify orphans still holding the write-end."""
        try:
            transport = stream._transport  # type: ignore[attr-defined]
            pipe = transport.get_extra_info("pipe")
            fd = pipe.fileno()
            return os.readlink(f"/proc/self/fd/{fd}")
        except Exception:
            return None

    @staticmethod
    def _kill_pipe_fd_holders(inodes, reason: str = "") -> int:
        """SIGKILL every process (other than us) still holding one of ``inodes`` —
        the write-end of the worker's stdout/stderr pipe (issue #80).

        ``os.killpg(worker_pgid)`` only reaches descendants that stayed in the
        worker's process group; a worker CLI that runs a build command (e.g. a
        `make check` -> `pytest -n auto` tree) in its OWN session/group escapes that
        kill, reparents to init, and keeps running unbounded — #66 then merely
        ABANDONS the drain instead of terminating it. Matching by the SHARED pipe
        inode finds the actual fd-holder regardless of session/group escaping, and is
        safe: only a process that inherited THIS worker's pipe can hold the inode, so
        no unrelated process is ever touched. Linux-only (/proc); a graceful no-op
        elsewhere. Returns the number of processes signalled."""
        targets = {i for i in (inodes or []) if i}
        if not targets or not os.path.isdir("/proc"):
            return 0
        me = os.getpid()
        killed = 0
        seen_pgids: set = set()
        try:
            pids = [d for d in os.listdir("/proc") if d.isdigit()]
        except OSError:
            return 0
        for pid_s in pids:
            pid = int(pid_s)
            if pid == me:
                continue
            fd_dir = f"/proc/{pid_s}/fd"
            try:
                fds = os.listdir(fd_dir)
            except OSError:
                continue  # process gone or not ours to inspect
            holds = False
            for fd in fds:
                try:
                    if os.readlink(f"{fd_dir}/{fd}") in targets:
                        holds = True
                        break
                except OSError:
                    continue
            if not holds:
                continue
            # Kill the holder's whole group first (reaps its xdist/execnet workers),
            # then the pid itself as a belt.
            try:
                pgid = os.getpgid(pid)
                if pgid not in seen_pgids:
                    seen_pgids.add(pgid)
                    os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except (ProcessLookupError, PermissionError, OSError):
                pass
        if killed:
            logger.warning(
                "#80: killed %d orphaned process(es) still holding the worker pipe "
                "fd%s — they escaped the worker's process group and would otherwise "
                "run unbounded after the worker exited.", killed,
                f" ({reason})" if reason else "")
        return killed

    def _track_worker_pgid(self, process) -> None:
        """Record the live worker's group in the process-wide registry (Layer B)."""
        try:
            pgid = os.getpgid(process.pid)
        except Exception:
            pgid = None
        self._registered_pgid = pgid
        _register_worker_pgid(pgid)

    def _untrack_worker_pgid(self) -> None:
        """Drop this worker's group from the registry once it has been reaped."""
        pgid = getattr(self, "_registered_pgid", None)
        if pgid is not None:
            _unregister_worker_pgid(pgid)
            self._registered_pgid = None

    async def _kill_current(self) -> None:
        """Kill and reap the tracked child TREE if it is still running.
        Best-effort, bounded so a wedged process can't hang the reaping itself."""
        proc = self._current_process
        self._current_process = None
        if proc is None:
            self._untrack_worker_pgid()
            return
        if proc.returncode is None:
            self._killpg_tree(proc)
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except Exception:
                pass
        self._untrack_worker_pgid()
        # #69: close the subprocess transport in-loop so it isn't left for the GC
        # to finalize after the event loop is gone ("Event loop is closed").
        self._close_transport(proc)

    def _absolute_cap(self) -> float:
        """Hard wall-clock ceiling for a streaming call (0 = uncapped); fires even
        while the child is actively emitting output. The TIGHTEST set ceiling wins:
        an explicit per-call ``AGY_WORKER_CMD_TIMEOUT`` (#49) and/or
        ``AGY_ABSOLUTE_TIMEOUT`` are combined by min; with neither set, default to
        a multiple of ``timeout``."""
        caps = [
            c for c in (getattr(self, "worker_cmd_timeout", 0.0), self.absolute_timeout)
            if c and c > 0
        ]
        if caps:
            return min(caps)
        if self.timeout and self.timeout > 0:
            return self.timeout * ABSOLUTE_TIMEOUT_FACTOR
        return 0.0

    async def _await_with_liveness(self, comm, attempt_start: float):
        """Await a streaming call, extending the deadline while the child keeps
        emitting output. Raises asyncio.TimeoutError when the child has produced
        NO new output for a full `timeout` (idle) window, or when the absolute
        wall-clock cap is reached — whichever comes first. This replaces the flat
        `wait_for(comm, timeout)` for streaming runs so a legitimately long turn
        that is still making visible progress isn't discarded mid-flight. (#28)"""
        idle_window = self.timeout if self.timeout and self.timeout > 0 else 0.0
        hard_cap = self._absolute_cap()
        if idle_window <= 0 and hard_cap <= 0:
            return await comm  # no ceiling at all
        task = asyncio.ensure_future(comm)
        try:
            while True:
                now = time.monotonic()
                last = self._last_progress or attempt_start
                if hard_cap > 0 and (now - attempt_start) >= hard_cap:
                    # Active-but-too-long: the child may still be emitting output
                    # (e.g. a worker running `pytest -m slow`), so only the hard
                    # wall-clock cap can stop it (#49).
                    self._timeout_kind = "wallclock"
                    raise asyncio.TimeoutError
                if idle_window > 0 and (now - last) >= idle_window:
                    self._timeout_kind = "idle"
                    raise asyncio.TimeoutError
                slice_s = 2.0  # poll cadence; matches the watchdog tick
                if idle_window > 0:
                    slice_s = min(slice_s, max(idle_window - (now - last), 0.05))
                if hard_cap > 0:
                    slice_s = min(slice_s, max(hard_cap - (now - attempt_start), 0.05))
                # asyncio.wait does NOT cancel the task on timeout (unlike
                # wait_for), so the streaming call survives each poll slice.
                done, _pending = await asyncio.wait({task}, timeout=max(slice_s, 0.05))
                if task in done:
                    return task.result()
        finally:
            if not task.done():
                # Teardown must be reliable now that the transport bound is
                # default-ON: with it armed, _stream_communicate's watchdog task
                # always loops (its early-return guard no longer short-circuits), and
                # cancelling the streaming coroutine while that watchdog is mid-loop
                # leaves the watchdog orphaned and wedges the teardown (the coroutine
                # never finishes unwinding). So when there is a REAL child, KILL it
                # and let the coroutine COMPLETE NATURALLY: the reap flips
                # process.returncode, the inner _await_exit returns, and
                # _stream_communicate runs its own cleanup (cancelling the watchdog/
                # feed tasks, gathering the drains) and returns the partial bytes.
                # Bounded so a child that refuses to die can't hang the teardown; on
                # that timeout (or when there is no real process to reap — e.g. a
                # unit test driving this with a bare coroutine) fall back to a direct
                # cancel. (issues #72/#73)
                proc = getattr(self, "_current_process", None)
                if proc is not None:
                    self._killpg_tree(proc)
                    try:
                        await asyncio.wait_for(asyncio.shield(task), 10)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        pass
                    except BaseException:
                        pass
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass

    async def run_async(self, piped_input: Optional[str] = None) -> str:
        """Run the agent CLI, retrying only on transient errors.

        Fails fast (no retry, no backoff) on a timeout or a usage/quota wall —
        neither recovers within a few seconds, so retrying just burns time before
        the fallback layer can advance to the next provider. Transient errors get
        a short jittered backoff. The child is always killed on exit (timeout,
        exception, or cancellation) so no orphaned worker CLI leaks.
        """
        cmd = self.build_command(piped_input)
        stdin_bytes = self._stdin_bytes(piped_input)
        logger.info("Executing agent command: %s", cmd[0] if cmd else "?")
        # Force streaming mode when any watchdog budget is set — the watchdog
        # needs line-by-line visibility to count bytes and detect stalls. Stays
        # opt-in: with no budgets set, behaviour is identical to the prior path.
        # The transport-degradation bound (issues #72/#73) also requires streaming
        # so the watchdog gets line-by-line stderr to count transport errors. It is
        # default-ON, so a worker call now streams by default — but a healthy call
        # emits ZERO transport errors, so the tracker can never trip on it and the
        # only added cost is the (already cheap) line-by-line drain path.
        transport_bound_armed = self.transport_max_errors > 0 or self.transport_max_seconds > 0
        # Silence ceiling (issue #75) is default-on; arming it makes a silent call
        # stream so the watchdog loops even if the transport bound were disabled.
        silence_armed = self.silence_max_seconds > 0
        watchdog_armed = (
            self.max_output_bytes > 0 or self.stall_seconds > 0
            or transport_bound_armed or silence_armed)
        stream_mode = bool(os.environ.get("AGY_STREAM")) or watchdog_armed or self.event_callback is not None

        # Stamp the agent's ROLE (set by the orchestrator at construction, e.g.
        # "draft"/"critic"/"summary"/"compact"/"plan") into the spin-up event so a
        # consumer can tell distinct codex jobs apart — a per-step summarizer and
        # the next step's generator are both codex and otherwise render as two
        # identical, confusing "spun up" lines. Stays a DICT detail (un-roled
        # agents keep the byte-identical empty {} → canonical; per-turn adapter
        # noise stays a non-empty STRING and is still gated out downstream).
        _role = getattr(self, "role", None)
        self._emit_event({
            "kind": "lifecycle",
            "data": {"event": "agent_started", "detail": {"role": _role} if _role else {}},
        })
        finished: Optional[bool] = None
        try:
            for attempt in range(1, self.max_retries + 1):
                self._watchdog_reason = None
                self._timeout_kind = None
                self._any_output = False
                attempt_start = time.monotonic()
                self._last_progress = attempt_start
                try:
                    process = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        # Raise the StreamReader buffer well above the 64 KiB
                        # default so a long single-line worker payload never
                        # overflows even on the rare code path that still buffers
                        # a whole line (the chunked _drain is immune regardless).
                        limit=8 * 1024 * 1024,
                        cwd=self.cwd,
                        env=self._child_env(),
                        # Own session/process group so the WHOLE worker tree is
                        # reapable on timeout/watchdog kill. Without this, killing
                        # the wrapper (e.g. `codex`) leaves its heavy grandchild
                        # (`codex exec` running `make check`) to reparent to init
                        # and keep burning CPU, starving the real verifier. See
                        # _kill_current()/_killpg_tree().
                        start_new_session=True,
                        # Layer A: kernel SIGKILLs this worker if the orchestrator
                        # dies (survives even SIGKILL of the orchestrator).
                        preexec_fn=_build_worker_preexec(),
                    )
                    self._current_process = process
                    # Layer B: register the worker GROUP so an external kill of the
                    # orchestrator reaps the whole tree via the entrypoint hooks.
                    self._track_worker_pgid(process)

                    # Live mode: drain both pipes line-by-line, echoing the child's
                    # stderr as it arrives (tailable progress) while accumulating
                    # the full streams. (codex writes work to stderr live; claude
                    # --output-format json emits only at the end.) The watchdog
                    # rides this path and trips on per-config budgets.
                    if stream_mode:
                        comm = self._stream_communicate(
                            process, stdin_bytes,
                            max_output_bytes=self.max_output_bytes,
                            stall_seconds=self.stall_seconds,
                        )
                    else:
                        comm = process.communicate(input=stdin_bytes)

                    try:
                        if stream_mode:
                            # Liveness-aware: extend while the child streams output,
                            # capped by the absolute ceiling (#28).
                            stdout_bytes, stderr_bytes = await self._await_with_liveness(
                                comm, attempt_start)
                        elif self.timeout and self.timeout > 0:
                            stdout_bytes, stderr_bytes = await asyncio.wait_for(comm, self.timeout)
                        else:
                            stdout_bytes, stderr_bytes = await comm
                    except asyncio.TimeoutError:
                        waited = time.monotonic() - attempt_start
                        kind = getattr(self, "_timeout_kind", None)
                        reason = ("wall-clock cap" if kind == "wallclock"
                                  else "idle stall" if kind == "idle" else "ceiling")
                        logger.error("Agent subprocess exceeded %s "
                                     "(%.0fs elapsed, idle>%.0fs, cap %.0fs); killing and "
                                     "failing over.", reason, waited, self.timeout,
                                     self._absolute_cap())
                        await self._kill_current()
                        self.stderr = f"timed out after {waited:.0f}s"
                        # #75 residual gap: a timeout on a call that emitted NOTHING
                        # the whole attempt is a SILENT wedge — the same condition the
                        # silence ceiling catches, reached here only when both the
                        # silence ceiling and stall_seconds are disabled (the OLD gap),
                        # whether the call streamed (kind=="idle") or not (non-streaming
                        # flat ceiling, kind is None). Classify it distinctly as
                        # WATCHDOG_STALLED so the fallback layer routes it on the stall
                        # rule and telemetry doesn't fold it into a generic idle
                        # timeout. A wall-clock-cap timeout (kind=="wallclock") is an
                        # actively-emitting overrun, NOT a silent wedge, so it is left
                        # unclassified; likewise an emit-then-hang call (_any_output
                        # True) stays an unclassified idle timeout.
                        if kind != "wallclock" and not self._any_output:
                            self._watchdog_reason = WATCHDOG_STALLED
                            marker = f"{WATCHDOG_MARKER}{WATCHDOG_STALLED}]"
                            self._emit_event({
                                "kind": "watchdog",
                                "text": marker,
                                "data": {"reason": WATCHDOG_STALLED},
                            })
                            self.stderr = f"{marker} {self.stderr}".strip()
                        self._emit_usage_event("", self.stderr, attempt=attempt, success=False)
                        raise RuntimeError(self.stderr)  # fail fast, no retry

                    # Decode tolerantly: a worker can emit a stray non-UTF-8 byte
                    # (binary noise, a mojibake stack-trace fragment) even on a
                    # SUCCESSFUL (returncode 0) run, and a strict .decode() would
                    # raise — turning a success into a generic exception that burns
                    # the whole retry budget, and (worse) crashing BEFORE the
                    # usage-wall / context-overflow / wedged-session fast-fail
                    # classification below, so a quota wall carrying one bad byte
                    # would no longer fail over fast. errors="replace" matches the
                    # streaming _drain path, which already decodes leniently.
                    raw_stdout = stdout_bytes.decode(errors="replace")
                    self.stderr = self.filter_stderr(stderr_bytes.decode(errors="replace"))
                    self.returncode = process.returncode
                    self._current_process = None
                    self._untrack_worker_pgid()
                    self.last_wall_ms = (time.monotonic() - attempt_start) * 1000
                    self._emit_usage_event(
                        raw_stdout, self.stderr, attempt=attempt, success=bool(self.returncode == 0)
                    )

                    # Watchdog trip: the child was killed mid-flight. Surface the
                    # reason in stderr so FallbackAgent (and human readers) can
                    # see it; raise fast so the chain can re-route on the rule.
                    if self._watchdog_reason:
                        marker = f"{WATCHDOG_MARKER}{self._watchdog_reason}]"
                        self._emit_event({
                            "kind": "watchdog",
                            "text": marker,
                            "data": {"reason": self._watchdog_reason},
                        })
                        self.stderr = f"{marker} {self.stderr}".strip()
                        raise RuntimeError(self.stderr)

                    if self.returncode == 0:
                        self.stdout = self._postprocess(raw_stdout)
                        for event in self._events_from_stdout_complete(raw_stdout):
                            self._emit_event(event)
                        finished = True
                        return self.stdout

                    # Give subclasses a chance to fold OUT-OF-BAND failure telemetry
                    # into stderr BEFORE classification. Some providers report a real
                    # quota wall only in a side-channel the classifier never reads —
                    # codex signals exhaustion solely in its rollout JSONL
                    # (rate_limits.used_percent), with an EMPTY stderr (issue #78).
                    # The default impl is a no-op, so non-overriding agents are byte-
                    # identical; never let a faulty augmentation crash the real path.
                    try:
                        self.stderr = self._augment_failure_stderr(raw_stdout, self.stderr)
                    except Exception as _aug_exc:  # pragma: no cover - defensive
                        logger.debug("_augment_failure_stderr raised: %s", _aug_exc)

                    logger.warning("Attempt %d/%d failed with code %s:\n%s",
                                   attempt, self.max_retries, self.returncode, self.stderr)
                    if is_context_overflow(self.stderr):
                        # The prompt overflowed the context window (NOT a quota wall).
                        # Retrying the identical oversized prompt won't help, so fail
                        # fast — but label it distinctly so the fallback layer and
                        # telemetry don't mis-read it as a quota outage (issue #47).
                        raise RuntimeError(f"context overflow: {self.stderr[:200]}")
                    if is_usage_wall(self.stderr):
                        # A quota wall won't clear in seconds — let the caller fail over now.
                        raise RuntimeError(f"usage wall: {self.stderr[:200]}")
                    if is_wedged_session(self.stderr):
                        # The session is unrecoverably wedged (e.g. codex's
                        # stdin-closed exec_command hang, #62). Retrying the same
                        # provider just re-wedges and burns another full stall cycle,
                        # so fail fast and let the fallback layer roll over now.
                        raise RuntimeError(f"wedged session: {self.stderr[:200]}")

                except asyncio.CancelledError:
                    await self._kill_current()
                    raise
                except RuntimeError:
                    raise  # timeout / usage wall / context overflow: fail fast
                except Exception as e:
                    logger.warning("Attempt %d/%d encountered an exception: %s",
                                   attempt, self.max_retries, e)
                    self.stderr = str(e)

                if attempt < self.max_retries:
                    backoff_time = min(8.0, 2 ** attempt) * (0.5 + random.random())
                    logger.info("Retrying in %.1f seconds...", backoff_time)
                    await asyncio.sleep(backoff_time)

            logger.error("All %d attempts failed.", self.max_retries)
            finished = False
            raise RuntimeError(f"AgentInstance failed after {self.max_retries} attempts: {self.stderr}")
        finally:
            if finished is None:
                finished = False
            self._emit_event({
                "kind": "lifecycle",
                "data": {
                    "event": "agent_finished",
                    "detail": {"success": finished, "returncode": self.returncode},
                },
            })
            await self._kill_current()
            self._cleanup()

    def run(self, piped_input: Optional[str] = None) -> str:
        """Synchronous wrapper for run_async."""
        return asyncio.run(self.run_async(piped_input))

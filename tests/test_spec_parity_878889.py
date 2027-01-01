from __future__ import annotations

from typing import Any, Dict, List, Optional

from agy_orchestrator.core.agent import AgentInstance

import harness.spec as hs
from harness.effort_overrides import resolve_overrides


class _Stub(AgentInstance):
    def __init__(self, reply: str, *, prompt: str = "", last_provider: Optional[str] = None):
        super().__init__(prompt=prompt)
        self._reply = reply
        if last_provider is not None:
            self.last_provider = last_provider

    @classmethod
    async def get_available_models(cls):
        return ["stub"]

    @classmethod
    async def get_model_usage(cls, model: str) -> float:
        return 100.0

    def build_command(self, piped_input=None):
        return ["true"]

    async def run_async(self, piped_input=None) -> str:
        return self._reply


def _recorder_agent(
    reply: str,
    *,
    calls: List[tuple],
    chain,
    overrides: Optional[Dict[str, Dict[str, str]]],
    watchdog_scale: float,
    watchdog_max_bytes: Optional[int],
    post_construct_hook,
) -> _Stub:
    calls.append((tuple(chain), overrides, watchdog_scale, watchdog_max_bytes))
    agent = _Stub(reply)
    if post_construct_hook is not None:
        post_construct_hook(agent, chain[0], {"model": "m", "effort": "high"})
    return agent



def test_spec_overrides_reach_builds(tmp_path, monkeypatch):
    monkeypatch.setattr(hs, "RUNS_DIR", tmp_path)
    calls: List[tuple] = []

    def fake_build(
        chain,
        *,
        prompt="",
        fallback=True,
        cycles=2,
        codex_config=None,
        post_construct_hook=None,
        overrides=None,
        watchdog_scale=1.0,
        watchdog_max_bytes=None,
        **_kw,
    ):
        reply = "# DESIGN\nbody" if len(calls) == 0 else "APPROVED"
        return _recorder_agent(
            reply,
            calls=calls,
            chain=chain,
            overrides=overrides,
            watchdog_scale=watchdog_scale,
            watchdog_max_bytes=watchdog_max_bytes,
            post_construct_hook=post_construct_hook,
        )

    monkeypatch.setattr(hs.roles, "build_role_agent", fake_build)

    hs.generate_spec(
        "g",
        architect_overrides={"codex": {"model": "gpt-5.5", "effort": "max"}},
        critic_overrides={"agy": {"effort": "high"}},
        watchdog_scale=2.0,
        watchdog_max_bytes=900000,
        run_id="ov",
    )

    assert len(calls) >= 2
    assert calls[0][0][0] == "codex"
    assert calls[0][1] == {"codex": {"model": "gpt-5.5", "effort": "max"}}
    assert calls[0][2] == 2.0
    assert calls[0][3] == 900000
    assert calls[1][1] == {"agy": {"effort": "high"}}


def test_issue87_resolve_profile_max_for_architect_chain():
    resolved = resolve_overrides(
        generator_chain=["codex", "agy"],
        critic_chain=["agy", "codex"],
        mode="",
        profile="max",
    )
    assert resolved.generator["codex"] == {"model": "gpt-5.5", "effort": "max"}


def _make_architect_chain_builder(last_provider: Optional[str]):
    state = {"i": 0}

    def fake_build(
        chain,
        *,
        prompt="",
        fallback=True,
        cycles=2,
        codex_config=None,
        post_construct_hook=None,
        **_kw,
    ):
        if state["i"] == 0:
            reply = "# DESIGN\nbody"
            agent = _Stub(reply, last_provider=last_provider)
        else:
            reply = "APPROVED"
            agent = _Stub(reply)
        state["i"] += 1
        if post_construct_hook is not None:
            post_construct_hook(agent, chain[0], {"model": "m", "effort": "high"})
        return agent

    return fake_build


def test_spec_architect_demotion_is_surface_and_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(hs, "RUNS_DIR", tmp_path)

    monkeypatch.setattr(hs.roles, "build_role_agent", _make_architect_chain_builder("GrokAgent"))
    result = hs.generate_spec(
        "g",
        architect_chain=["codex", "grok"],
        critic_chain=["agy"],
        run_id="dem",
    )
    assert result.architect_author == "grok"
    assert result.architect_demoted is True


def test_spec_architect_non_demoted_when_lead_authored(tmp_path, monkeypatch):
    monkeypatch.setattr(hs, "RUNS_DIR", tmp_path)

    monkeypatch.setattr(hs.roles, "build_role_agent", _make_architect_chain_builder("CodexAgent"))
    result = hs.generate_spec(
        "g",
        architect_chain=["codex", "grok"],
        critic_chain=["agy"],
        run_id="nondem",
    )
    assert result.architect_author == "codex"
    assert result.architect_demoted is False

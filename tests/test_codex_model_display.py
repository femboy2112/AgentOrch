"""Codex model/effort are surfaced as the RESOLVED identity.

The codex config carries internal aliases ("standard" -> gpt-5.3-codex-spark,
"max" -> reasoning_effort=xhigh) that the command-builder rewrites before exec.
An observer that printed the raw alias showed the operator a model they didn't
pick and couldn't recognise ("codex spun up · standard · high"). These tests pin
that the agent's effective_* resolvers name what codex ACTUALLY runs.
"""
from agy_orchestrator.core.agents.agy_agent import AgyAgent
from agy_orchestrator.core.agents.codex_agent import CodexAgent
from agy_orchestrator.core.agents.grok_agent import GrokAgent
from agy_orchestrator.core.agents.fallback_agent import make_fallback_agent


# --------------------------------------------------------------------------- #
# Resolver layer
# --------------------------------------------------------------------------- #
def test_codex_effective_model_resolves_standard_alias():
    assert CodexAgent(prompt="", model="standard").effective_model() == "gpt-5.3-codex-spark"
    # An unset model also lands on the ChatGPT-account default the CLI pins.
    assert CodexAgent(prompt="", model=None).effective_model() == "gpt-5.3-codex-spark"


def test_codex_effective_model_passthrough_real_name():
    assert CodexAgent(prompt="", model="gpt-5.5").effective_model() == "gpt-5.5"


def test_codex_effective_effort_resolves_max_to_xhigh():
    assert CodexAgent(prompt="", model="standard", effort="max").effective_effort() == "xhigh"
    assert CodexAgent(prompt="", model="standard", effort="high").effective_effort() == "high"


def test_resolution_mirrors_build_command():
    # The whole point: the resolver must agree with what the CLI is told.
    a = CodexAgent(prompt="x", model="standard", effort="max")
    cmd = a.build_command()
    assert a.effective_model() in cmd  # gpt-5.3-codex-spark passed via --model
    joined = " ".join(cmd)
    assert f'model_reasoning_effort="{a.effective_effort()}"' in joined  # xhigh


def test_non_aliasing_providers_pass_through():
    assert AgyAgent(prompt="", model="pro", effort="high").effective_model() == "pro"
    assert GrokAgent(prompt="", model="grok-build").effective_model() == "grok-build"


def test_fallback_agent_resolves_via_codex_lead():
    fb = make_fallback_agent([CodexAgent, AgyAgent])
    inst = fb(prompt="", model="standard", effort="max")
    assert inst.effective_model() == "gpt-5.3-codex-spark"
    assert inst.effective_effort() == "xhigh"


def test_fallback_agent_non_codex_lead_passthrough():
    fb = make_fallback_agent([AgyAgent, CodexAgent])
    inst = fb(prompt="", model="pro", effort="high")
    assert inst.effective_model() == "pro"
    assert inst.effective_effort() == "high"

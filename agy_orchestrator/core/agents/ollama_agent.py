"""Native Ollama worker adapter, using existing process supervision."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

from agy_orchestrator.core.agent import AgentInstance
from agy_orchestrator.core.agents.ollama_worker import (
    DEFAULT_MODEL, available_models, daemon_port,
)


class OllamaAgent(AgentInstance):
    def __init__(self, prompt, model=None, **kwargs):
        super().__init__(prompt, model=model or DEFAULT_MODEL, **kwargs)
        # Retrying whole calls after a tool write can replay side effects. No blind retries.
        self.max_retries = 1

    @classmethod
    async def get_available_models(cls):
        return await asyncio.to_thread(available_models, daemon_port())

    @classmethod
    async def get_model_usage(cls, model):
        raise NotImplementedError("Ollama account usage is unknown; never invent headroom")

    def _worker_name(self):
        return "ollama"

    def build_command(self, piped_input=None):
        cmd = [sys.executable, "-I", str(Path(__file__).with_name("ollama_worker.py")),
               "--model", self.model]
        # Deny by default. Only the orchestrator's implementation paths grant writes.
        if getattr(self, "role", None) == "draft" and not getattr(self, "read_only", False):
            cmd.append("--write")
        return cmd

    def _stdin_bytes(self, piped_input=None):
        return (self.prompt if piped_input is None else piped_input).encode("utf-8")

    def _child_env(self):
        # Worker does not need user's credentials, proxies, HOME or arbitrary env.
        return {"AGY_OLLAMA_PORT": str(daemon_port()), "LANG": "C.UTF-8",
                "PATH": os.defpath}

    def _extract_usage(self, raw_stdout, raw_stderr):
        for line in reversed(raw_stderr.splitlines()):
            if line.startswith("OLLAMA_USAGE "):
                usage = json.loads(line.removeprefix("OLLAMA_USAGE "))
                i, o = usage.get("prompt_eval_count"), usage.get("eval_count")
                if type(i) is int and type(o) is int and min(i, o) >= 0:
                    return {"token_source": "cli", "input_tokens": i, "output_tokens": o,
                            "cache_read_tokens": None, "total_tokens": i + o}
        return super()._extract_usage(raw_stdout, raw_stderr)

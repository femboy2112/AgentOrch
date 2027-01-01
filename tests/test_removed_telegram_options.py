"""Telegram is gone: old command lines, saved broker jobs and left-over
environment variables must neither crash nor pretend it still works."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest

from harness import TELEGRAM_REMOVED, cli, passthrough
from harness.broker import Broker
from harness.job_queue import JobQueue

COMMANDS = {"ask": ["ask", "prompt"], "do": ["do", "task"], "spec": ["spec", "goal"]}
VALUED = {"ask": "--telegram-chat", "do": "--telegram-verbosity", "spec": "--telegram-verbosity"}


@pytest.fixture
def ran(monkeypatch):
    calls = []
    for name in COMMANDS:
        monkeypatch.setattr(cli, f"_cmd_{name}", lambda args: calls.append(args) or 0)
    monkeypatch.setattr(cli, "install_process_cleanup_handlers", lambda: None)
    monkeypatch.setattr(cli, "install_hardkill_reaper", lambda: None)
    return calls


@pytest.mark.parametrize("command", COMMANDS)
def test_options_that_asked_for_telegram_exit_2_with_one_line(command, ran, capsys):
    for extra in (["--telegram"], [VALUED[command], "42"], ["--telegram", VALUED[command], "x"]):
        assert cli.main(COMMANDS[command] + extra) == 2
        assert capsys.readouterr() == ("", TELEGRAM_REMOVED + "\n")
    assert ran == []


@pytest.mark.parametrize("command", COMMANDS)
def test_no_telegram_is_accepted_and_changes_nothing(command, ran, capsys):
    assert cli.main(COMMANDS[command]) == 0
    assert cli.main(COMMANDS[command] + ["--no-telegram"]) == 0
    assert capsys.readouterr() == ("", "")
    plain, with_flag = (vars(args) for args in ran)
    plain.pop("no_telegram")
    with_flag.pop("no_telegram")
    assert plain == with_flag


@pytest.mark.parametrize("command", COMMANDS)
def test_removed_options_are_not_in_help(command, ran, capsys):
    with pytest.raises(SystemExit):
        cli.main([command, "--help"])
    assert "telegram" not in capsys.readouterr().out.lower()


def test_leftover_environment_prints_nothing(monkeypatch, capsys):
    monkeypatch.setenv("TELEGRAM_BOT_KEY", "123456:FAKE-TEST-TOKEN")
    monkeypatch.setenv("AGY_TELEGRAM_USERS", "/nonexistent/users.json")
    monkeypatch.setenv("AGY_TELEGRAM_VERBOSITY", "debug")

    async def fake_run_turn(*_args, **_kwargs):
        return passthrough.PassthroughResult(reply="reply", provider_used="codex")

    monkeypatch.setattr(passthrough, "run_turn", fake_run_turn)

    assert cli.main(["ask", "prompt", "--no-capture"]) == 0
    assert capsys.readouterr() == ("reply\n", "")


@pytest.mark.parametrize("saved, lines", [
    ({"telegram_enabled": None, "telegram_verbosity": None}, 0),
    ({"telegram_enabled": False, "telegram_verbosity": None}, 0),
    ({"telegram_enabled": True, "telegram_verbosity": None}, 1),
    ({"telegram_enabled": None, "telegram_verbosity": "debug"}, 1),
])
def test_job_saved_with_telegram_keys_still_runs(tmp_path, caplog, saved, lines):
    path = tmp_path / "queue.json"
    JobQueue(path).submit("task", {"mode": "direct", **saved}, [])
    queue = JobQueue(path)
    queue.load()
    calls = []

    async def dispatch_without_telegram(instruction, *, mode):  # a leftover key is a TypeError
        calls.append((instruction, mode))
        return {"success": True}

    async def run():
        broker = Broker(queue, dispatch_fn=dispatch_without_telegram)
        with caplog.at_level(logging.WARNING, logger="harness.broker"):
            await broker._launch(queue.oldest_queued())
            await asyncio.gather(*broker._running_tasks)

    asyncio.run(run())
    assert calls == [("task", "direct")]
    assert [j["status"] for j in json.loads(path.read_text())["jobs"]] == ["done"]
    assert [r.getMessage() for r in caplog.records].count(TELEGRAM_REMOVED) == lines

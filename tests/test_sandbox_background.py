"""Юнит-тесты фонового режима SandboxSkill.exec: запуск, сообщение агенту о
завершении, kill_shell. Без podman — _run подменён; с живым контейнером то же
проверяет TestBackgroundShell в test_sandbox_integration.
"""
import asyncio
import os
import re
import subprocess
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.skills import sandbox
from src.skills.sandbox import SandboxSkill


class FakeAgent:
    def __init__(self):
        self.injected: list[str] = []
        self.processed: list[list] = []
        self.thread_id = ""
        self.transport = SimpleNamespace(inject_message=self._inject)

    async def _inject(self, text):
        self.injected.append(text)

    async def process_message(self, content_parts):
        self.processed.append(content_parts)


class FakeRun:
    """Подмена SandboxSkill._run. Фоновая команда «работает», пока не выставят finish."""

    def __init__(self, exit_code=0, tail="", stderr=""):
        self.exit_code, self.tail, self.stderr = exit_code, tail, stderr
        self.finish = asyncio.Event()
        self.calls: list[list] = []

    async def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        if any(arg.startswith("_SLON_MARKER=sh_") for arg in cmd):
            await self.finish.wait()
            return subprocess.CompletedProcess(cmd, self.exit_code, "", self.stderr)
        if "tail" in cmd:
            return subprocess.CompletedProcess(cmd, 0, self.tail, "")
        return subprocess.CompletedProcess(cmd, 0, "out", "")


def _skill(run: FakeRun) -> SandboxSkill:
    async def container_ready():
        pass

    sb = SandboxSkill(container_name="box")
    sb.agent = FakeAgent()
    sb._ensure_container = container_ready
    sb._run = run
    return sb


async def test_background_returns_shell_id_without_waiting():
    run = FakeRun()
    sb = _skill(run)
    r = await sb.exec(command="make all", background=True)
    assert re.fullmatch(r"sh_[a-z2-7]+", r["shell_id"])
    assert r["log"] == f"/tmp/_sandbox_shells/{r['shell_id']}.log"
    await asyncio.sleep(0)
    assert sb.agent.processed == []     # команда ещё работает
    run.finish.set()
    await sb._shell_watchers[r["shell_id"]]


async def test_completion_message_reaches_agent():
    run = FakeRun(exit_code=3, tail="step 1\nstep 2 failed\n")
    sb = _skill(run)
    r = await sb.exec(command="make all", background=True)
    watcher = sb._shell_watchers[r["shell_id"]]
    run.finish.set()
    await watcher

    [text] = sb.agent.injected
    assert sb.agent.processed == [[{"type": "text", "text": text}]]
    assert r["shell_id"] in text
    assert "exit_code=3" in text
    assert "make all" not in text
    assert "step 2 failed" in text
    assert sb._shell_watchers == {}


async def test_failed_start_reports_podman_error():
    # Лога нет (команда не стартовала) — в сообщении то, что сказал сам podman.
    run = FakeRun(exit_code=125, tail="", stderr="Error: no such container box")
    sb = _skill(run)
    r = await sb.exec(command="make all", background=True)
    watcher = sb._shell_watchers[r["shell_id"]]
    run.finish.set()
    await watcher
    assert "exit_code=125" in sb.agent.injected[0]
    assert "no such container" in sb.agent.injected[0]


async def test_timeout_is_built_into_the_command():
    # Таймаут — часть команды в контейнере, а не ожидание на хосте: сработает и без слона.
    run = FakeRun()
    sb = _skill(run)
    for timeout, expected in ((None, 900), (300, 300), (0, 0), (-1, 0)):
        r = await sb.exec(command="make all", background=True, timeout=timeout)
        await asyncio.sleep(0)      # даём наблюдателю запустить команду
        assert f"timeout -k 5 {expected} bash -lc 'make all'" in run.calls[-1][-1]
        await sb.kill_shell(shell_id=r["shell_id"])


async def test_timeout_message_says_killed():
    run = FakeRun(exit_code=124, tail="step 1\n")
    sb = _skill(run)
    r = await sb.exec(command="make all", background=True, timeout=300)
    watcher = sb._shell_watchers[r["shell_id"]]
    run.finish.set()
    await watcher
    assert "убита по таймауту 300 с" in sb.agent.injected[0]
    assert "exit_code=124" in sb.agent.injected[0]


async def test_kill_shell_kills_by_marker_and_sends_no_message():
    run = FakeRun()
    sb = _skill(run)
    r = await sb.exec(command="python server.py", background=True)
    sid = r["shell_id"]
    watcher = sb._shell_watchers[sid]
    await asyncio.sleep(0)

    assert await sb.kill_shell(shell_id=sid) == {"status": "killed"}
    await asyncio.sleep(0)
    assert watcher.cancelled()
    assert sb.agent.injected == [] and sb.agent.processed == []
    kill_script = run.calls[-1][-1]
    assert f"_SLON_MARKER={sid}" in kill_script
    assert "kill -TERM" in kill_script and "kill -KILL" in kill_script


async def test_stop_cancels_watchers_silently(monkeypatch):
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *a, **kw: None)
    run = FakeRun()
    sb = _skill(run)
    r = await sb.exec(command="python server.py", background=True)
    watcher = sb._shell_watchers[r["shell_id"]]
    await asyncio.sleep(0)

    sb.stop()
    await asyncio.sleep(0)
    assert watcher.cancelled()
    assert sb.agent.processed == []


async def test_invalid_shell_id_rejected_before_any_command():
    run = FakeRun()
    sb = _skill(run)
    for bad in ("42", "sh_1", "sh_abc; reboot", "not-a-real-id"):
        assert "error" in await sb.read_shell(shell_id=bad)
        assert "error" in await sb.kill_shell(shell_id=bad)
    assert run.calls == []


async def test_command_is_told_which_thread_started_it():
    # По SLON_THREAD_ID скрипт в контейнере получает через get_agent() агента своего треда, а не основного.
    run = FakeRun()
    sb = _skill(run)
    sb.agent.thread_id = "a1b2c3d4"
    await sb.exec(command="python job.py")
    r = await sb.exec(command="python server.py", background=True)
    await asyncio.sleep(0)
    for cmd in run.calls[:2]:
        assert cmd[cmd.index("SLON_THREAD_ID=a1b2c3d4") - 1] == "-e"
    await sb.kill_shell(shell_id=r["shell_id"])


async def test_foreground_command_runs_unwrapped():
    run = FakeRun()
    sb = _skill(run)
    r = await sb.exec(command="echo hi")
    assert r["stdout"] == "out" and r["exit_code"] == 0
    assert run.calls[0][-1] == "echo hi"
    assert sb._shell_watchers == {}

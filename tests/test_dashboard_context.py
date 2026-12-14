"""Панель «Контекст» дашборда: из чего состоит контекст модели в треде."""
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from src.agent.agent import Agent
from src.skills.host import HostSkill
from src.transport.dashboard import DashboardFork


async def test_context_splits_into_tools_system_prompt_and_history(monkeypatch):
    agent = Agent(id="t", model_name="echo", backend="echo", skills=[HostSkill(cwd=".")])
    await agent.memory.add_turn(
        {"role": "user", "content": "привет"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "1", "function": {"name": "host_exec", "arguments": '{"command": "dir"}'}}]},
        {"role": "tool", "tool_call_id": "1", "name": "host_exec", "content": "x" * 4000},
    )
    monkeypatch.setattr(Agent, "get", AsyncMock(return_value=agent))
    fork = DashboardFork.__new__(DashboardFork)
    fork.ref_agent = SimpleNamespace(id="t")

    tools, system_prompt, history = json.loads((await fork._context("")).body)

    assert [s["title"] for s in (tools, system_prompt, history)] == ["Тулы", "Системный промпт", "История"]
    host_tools = next(item for item in tools["items"] if item["title"] == "HostSkill")["text"]
    assert all(f"## {name}" in host_tools for name in ("host_exec", "host_powershell", "host_python"))
    assert "AgentSkill" in [item["title"] for item in system_prompt["items"]]
    assert history["items"][0] == {"title": "Результаты host_exec", "text": "x" * 4000 + "\n\n", "tokens": 1000}
    assert next(item for item in history["items"] if item["title"] == "Модель")["text"] == 'host_exec({"command": "dir"})\n\n'

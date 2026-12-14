"""Юнит-тесты CodexBackend: модели OpenAI по подписке ChatGPT напрямую через Responses API.
Без сети — ответ сервера подменён (httpx.MockTransport), токен тоже.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from typing import Annotated
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agent import Skill, tool
from src.agent.agent import Agent, BadFinishReason
from src.agent.backends import codex
from src.agent.backends.codex import CodexBackend
from src.transport.base import BaseTransport


class PassthroughCompressor(Skill):
    async def compress(self, turns):
        return turns

    async def add_turn(self, turn):
        pass


class TableSkill(Skill):
    async def get_context_prompt(self, user_text=""):
        return "CONTEXT-FROM-SKILL"

    @tool("Вернуть строки таблицы.")
    def rows(self, limit: Annotated[int, "Сколько строк."] = 10) -> dict:
        return {"rows": ["alpha"]}


def sse(*events) -> bytes:
    return "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events).encode("utf-8")


def completed(usage=None):
    return {"type": "response.completed", "response": {"usage": usage or {}}}


def make_backend(monkeypatch, replies, skills=None, expires_in=10 * 24 * 3600):
    """Backend, которому сервер по очереди отдаёт replies (bytes SSE или (status, text)); requests — что ушло."""
    monkeypatch.setattr(codex, "read_token", lambda: ("ACCESS", "ACCOUNT", time.time() + expires_in))
    agent = Agent(id="test", model_name="gpt-test", backend="codex", agent_dir=tempfile.mkdtemp(),
                  memory_compressor=PassthroughCompressor(), skills=skills or [])
    agent.transport = MagicMock()
    for name in ("send_message", "send_thinking", "send_system_prompt", "send_memory_info"):
        setattr(agent.transport, name, AsyncMock())
    requests = []
    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        reply = queue.pop(0)
        if isinstance(reply, tuple):
            return httpx.Response(reply[0], text=reply[1])
        return httpx.Response(200, content=reply, headers={"content-type": "text/event-stream"})

    backend = agent.backend_impl
    backend._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return agent, backend, requests


# ─── память слона → запрос ───────────────────────────────────────────────────

def test_user_tool_and_foreign_assistant_turns_are_translated():
    items = CodexBackend.to_response_items([
        {"role": "user", "content": [{"type": "text", "text": "привет"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]},
        {"role": "assistant", "content": "сейчас", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "rows", "arguments": '{"limit": 2}'}}]},
        {"role": "tool", "tool_call_id": "call_1", "name": "rows", "content": '{"rows": []}'},
        {"role": "assistant", "content": "готово"},
    ])
    assert items == [
        {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "привет"}, {"type": "input_image", "image_url": "data:image/png;base64,AAA"}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "сейчас"}]},
        {"type": "function_call", "call_id": "call_1", "name": "rows", "arguments": '{"limit": 2}'},
        {"type": "function_call_output", "call_id": "call_1", "output": '{"rows": []}'},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "готово"}]},
    ]


def test_own_answers_go_back_exactly_as_the_model_produced_them():
    # Зашифрованные размышления и вызовы возвращаем записями модели, а не пересказом из content/tool_calls.
    model_items = [{"type": "reasoning", "id": "rs_1", "encrypted_content": "BLOB", "summary": []},
                   {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "rows", "arguments": "{}"}]
    items = CodexBackend.to_response_items([
        {"role": "assistant", "content": "текст, которого в записях нет", "_codex_items": model_items,
         "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "rows", "arguments": "{}"}}]},
    ])
    assert items == model_items


# ─── запрос ──────────────────────────────────────────────────────────────────

async def test_request_carries_history_tools_and_session_headers(monkeypatch):
    agent, backend, requests = make_backend(monkeypatch, [sse(completed())], skills=[TableSkill()])
    agent.memory._turns.append({"role": "user", "content": "сколько строк?"})

    await agent.llm(system_prompt="EXPLICIT-PROMPT")

    request = requests[0]
    assert str(request.url) == "https://chatgpt.com/backend-api/codex/responses"
    assert request.headers["authorization"] == "Bearer ACCESS"
    assert request.headers["chatgpt-account-id"] == "ACCOUNT"
    assert request.headers["originator"] == "slon"
    # К этим трём сервер привязывает кэш: без них каждый запрос читается целиком.
    assert request.headers["session-id"] == request.headers["thread-id"] == backend._session_id
    body = json.loads(request.content)
    assert body["prompt_cache_key"] == backend._session_id
    assert body["store"] is False and body["stream"] is True
    assert "instructions" not in body
    developer, user = body["input"][0], body["input"][-1]
    assert developer["role"] == "developer"
    assert "CONTEXT-FROM-SKILL" in developer["content"][0]["text"] and "EXPLICIT-PROMPT" in developer["content"][0]["text"]
    assert user["role"] == "user" and "сколько строк?" in json.dumps(user, ensure_ascii=False)
    rows_tool = next(t for t in body["tools"] if t["name"].endswith("rows"))
    assert rows_tool["type"] == "function" and "limit" in rows_tool["parameters"]["properties"]
    assert body["tool_choice"] == "auto"
    assert body["reasoning"]["effort"] == "high"
    assert body["include"] == ["reasoning.encrypted_content"]


async def test_session_is_stable_for_agent_thread_and_random_for_nameless(monkeypatch):
    _, first, _ = make_backend(monkeypatch, [])
    _, second, _ = make_backend(monkeypatch, [])
    assert first._session_id == second._session_id      # кэш переживает рестарт слона
    nameless = Agent(id="", model_name="m", backend="codex").backend_impl
    assert nameless._session_id != Agent(id="", model_name="m", backend="codex").backend_impl._session_id


# ─── ответ ───────────────────────────────────────────────────────────────────

async def test_tool_call_answer_becomes_a_turn_the_agent_loop_can_dispatch(monkeypatch):
    reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "BLOB", "summary": []}
    call = {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "table_rows", "arguments": '{"limit": 3}'}
    agent, backend, _ = make_backend(monkeypatch, [sse(
        {"type": "response.reasoning_summary_text.delta", "delta": "думаю"},
        {"type": "response.output_item.done", "item": reasoning},
        {"type": "response.output_item.done", "item": call},
        completed({"input_tokens": 10, "input_tokens_details": {"cached_tokens": 8}, "output_tokens": 2}),
    )])
    agent.memory._turns.append({"role": "user", "content": "строки"})

    turn = await agent.llm()

    assert turn["role"] == "assistant" and "content" not in turn
    assert turn["tool_calls"] == [{"id": "call_9", "type": "function",
                                   "function": {"name": "table_rows", "arguments": '{"limit": 3}'}}]
    assert turn["_codex_items"] == [reasoning, call]
    assert agent.transport.send_thinking.await_args_list[-1].args[0] == "думаю"


async def test_text_answer_streams_to_chat(monkeypatch):
    message = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "три строки"}]}
    agent, backend, _ = make_backend(monkeypatch, [sse(
        {"type": "response.output_text.delta", "delta": "три "},
        {"type": "response.output_text.delta", "delta": "строки"},
        {"type": "response.output_item.done", "item": message},
        completed(),
    )])
    agent.memory._turns.append({"role": "user", "content": "сколько?"})

    turn = await agent.llm()

    assert turn["content"] == "три строки" and "tool_calls" not in turn
    sent = [(c.args[0], c.kwargs.get("final")) for c in agent.transport.send_message.await_args_list]
    assert sent == [("три ", False), ("три строки", False), ("три строки", True)]
    assert len({c.args[1] for c in agent.transport.send_message.await_args_list}) == 1     # один пузырь


async def test_next_request_replays_the_stored_answer(monkeypatch):
    call = {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "table_rows", "arguments": "{}"}
    agent, backend, requests = make_backend(monkeypatch, [
        sse({"type": "response.output_item.done", "item": call}, completed()),
        sse({"type": "response.output_text.delta", "delta": "ок"}, completed()),
    ])
    agent.memory._turns.append({"role": "user", "content": "строки"})
    turn = await agent.llm()
    agent.memory._turns += [turn, {"role": "tool", "tool_call_id": "call_9", "name": "table_rows", "content": '{"rows": []}'}]

    await agent.llm()

    replayed = json.loads(requests[1].content)["input"]
    assert replayed[-2:] == [call, {"type": "function_call_output", "call_id": "call_9", "output": '{"rows": []}'}]


class InterruptedSkill(Skill):
    """Пока тул работает, пользователь дописывает сообщение, а в очередь встаёт отложенное действие."""
    def __init__(self):
        super().__init__()
        self.deferred_ran = False

    @tool("Долгая работа.")
    async def work(self) -> dict:
        async def deferred():
            self.deferred_ran = True
        self.agent.call_before_next_message(deferred())
        await self.agent.process_message([{"type": "text", "text": "и ещё учти вот это"}])
        return {"done": True}


class AnswerTransport(BaseTransport):
    def __init__(self):
        super().__init__()
        self.answered = asyncio.Event()

    async def send_processing(self, active: bool):
        if not active:
            self.answered.set()


async def test_message_sent_during_tools_reaches_the_next_request_of_the_same_answer(monkeypatch):
    call = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "interrupted_work", "arguments": "{}"}
    skill = InterruptedSkill()
    agent, backend, requests = make_backend(monkeypatch, [
        sse({"type": "response.output_item.done", "item": call}, completed()),
        sse({"type": "response.output_text.delta", "delta": "учёл"}, completed()),
    ], skills=[skill])
    agent.transport = AnswerTransport()
    agent.transport.set_agent(agent)
    loop = asyncio.create_task(agent.loop())
    try:
        await agent.process_message([{"type": "text", "text": "поработай"}])
        await asyncio.wait_for(agent.transport.answered.wait(), timeout=5)
    finally:
        loop.cancel()

    # Ответ не повис на отложенном действии и не начал второй ход ради дописанного сообщения.
    assert len(requests) == 2 and skill.deferred_ran
    tail = json.loads(requests[1].content)["input"][-2:]
    assert tail[0] == {"type": "function_call_output", "call_id": "call_1", "output": '{"done": true}'}
    assert tail[1]["role"] == "user" and "и ещё учти вот это" in json.dumps(tail[1], ensure_ascii=False)


# ─── кэш ─────────────────────────────────────────────────────────────────────

def usage(input_tokens, cached):
    return {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": cached}, "output_tokens": 1}


async def test_chat_is_told_when_the_cache_is_lost(monkeypatch):
    answer = {"type": "response.output_text.delta", "delta": "ок"}
    agent, backend, _ = make_backend(monkeypatch, [
        sse(answer, completed(usage(9_000, 0))),         # новый разговор: кэшу взяться неоткуда
        sse(answer, completed(usage(9_200, 8_960))),     # история выросла, начало из кэша
        sse(answer, completed(usage(9_400, 9_088))),
        sse(answer, completed(usage(9_600, 0))),         # начало изменилось или кэш истёк
        sse(answer, completed(usage(9_800, 9_472))),
    ])
    agent.memory._turns.append({"role": "user", "content": "привет"})
    notices = []
    for _ in range(5):
        await agent.llm()
        notices.append([c.args[0] for c in agent.transport.send_memory_info.await_args_list])
        agent.transport.send_memory_info.reset_mock()

    assert notices == [[], [], [], ["⚠️ Кэш сброшен: заново прочитано 9 600 из 9 600 токенов"], []]


async def test_first_request_after_restart_reports_a_cold_cache_only_for_an_ongoing_talk(monkeypatch):
    answer = {"type": "response.output_text.delta", "delta": "ок"}
    agent, backend, _ = make_backend(monkeypatch, [sse(answer, completed(usage(60_000, 0)))])
    agent.memory._turns += [{"role": "user", "content": "вчера"}, {"role": "assistant", "content": "ответ"},
                            {"role": "user", "content": "сегодня"}]

    await agent.llm()

    assert [c.args[0] for c in agent.transport.send_memory_info.await_args_list] == [
        "⚠️ Кэш сброшен: заново прочитано 60 000 из 60 000 токенов"]


async def test_partial_cache_loss_is_reported_too(monkeypatch):
    # Сменился системный промпт: тулы в начале запроса остались в кэше, история прочитана заново.
    answer = {"type": "response.output_text.delta", "delta": "ок"}
    agent, backend, _ = make_backend(monkeypatch, [
        sse(answer, completed(usage(50_000, 49_920))),
        sse(answer, completed(usage(50_300, 2_048))),
    ])
    agent.memory._turns.append({"role": "user", "content": "привет"})

    await agent.llm()
    await agent.llm()

    assert [c.args[0] for c in agent.transport.send_memory_info.await_args_list] == [
        "⚠️ Кэш сброшен: заново прочитано 48 252 из 50 300 токенов"]


# ─── ошибки и токен ──────────────────────────────────────────────────────────

async def test_failed_response_is_retried(monkeypatch):
    monkeypatch.setattr(codex.asyncio, "sleep", AsyncMock())
    agent, backend, requests = make_backend(monkeypatch, [
        sse({"type": "response.failed", "response": {"error": {"message": "overloaded"}}}),
        sse({"type": "response.output_text.delta", "delta": "ок"}, completed()),
    ])
    agent.memory._turns.append({"role": "user", "content": "привет"})

    turn = await agent.llm()

    assert turn["content"] == "ок" and len(requests) == 2


async def test_output_limit_is_sent_and_hitting_it_is_not_retried(monkeypatch):
    agent, backend, requests = make_backend(monkeypatch, [
        sse({"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"}}}),
    ])
    agent.memory._turns.append({"role": "user", "content": "напиши длинно"})

    with pytest.raises(BadFinishReason, match="max_output_tokens"):
        await agent.llm(max_tokens=16, temperature=0.3)

    body = json.loads(requests[0].content)
    assert body["max_output_tokens"] == 16
    assert "temperature" not in body      # сервер отвечает на него 400
    assert len(requests) == 1


async def test_unauthorized_asks_codex_to_refresh_the_token(monkeypatch):
    monkeypatch.setattr(codex.asyncio, "sleep", AsyncMock())
    refresh = AsyncMock()
    monkeypatch.setattr(codex, "refresh_token", refresh)
    agent, backend, requests = make_backend(monkeypatch, [
        (401, '{"detail": "token expired"}'),
        sse({"type": "response.output_text.delta", "delta": "ок"}, completed()),
    ])
    agent.memory._turns.append({"role": "user", "content": "привет"})

    turn = await agent.llm()

    assert turn["content"] == "ок"
    refresh.assert_awaited_once()


async def test_token_close_to_expiry_is_refreshed_before_the_request(monkeypatch):
    refresh = AsyncMock()
    monkeypatch.setattr(codex, "refresh_token", refresh)
    agent, backend, _ = make_backend(monkeypatch, [sse(completed())], expires_in=3600)
    agent.memory._turns.append({"role": "user", "content": "привет"})

    await agent.llm()

    refresh.assert_awaited_once()


def test_missing_login_names_the_fix(monkeypatch, tmp_path):
    monkeypatch.setattr(codex, "_AUTH_FILE", str(tmp_path / "auth.json"))
    with pytest.raises(RuntimeError, match="codex login"):
        codex.read_token()

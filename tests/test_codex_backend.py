"""Юнит-тесты CodexBackend: модели OpenAI по подписке ChatGPT напрямую через Responses API.
Без сети — ответ сервера подменён (WebSocket), токен тоже.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from typing import Annotated
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agent import Skill, tool
from src.agent.agent import Agent, BadFinishReason
from src.agent.backends import codex
from src.agent.backends.codex import CodexBackend
from src.memory.memory import Memory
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


def completed(usage=None):
    return {"type": "response.completed", "response": {"usage": usage or {}}}


def make_backend(monkeypatch, replies=(), skills=None, expires_in=10 * 24 * 3600):
    """Сервер отдаёт события из replies; requests — отправленные response.create."""
    monkeypatch.setattr(codex, "read_token", lambda: ("ACCESS", "ACCOUNT", time.time() + expires_in))
    agent = Agent(id="test", model_name="gpt-test", backend="codex", agent_dir=tempfile.mkdtemp(),
                  memory_compressor=PassthroughCompressor(), skills=skills or [])
    agent.transport = MagicMock()
    for name in ("send_message", "send_thinking", "send_system_prompt", "send_memory_info"):
        setattr(agent.transport, name, AsyncMock())
    requests = []
    events = (json.dumps(e) if isinstance(e, dict) else e for reply in replies for e in reply)

    async def connect(url, **kwargs):
        ws = MagicMock(close_code=None)
        ws.request.headers = kwargs["additional_headers"]
        ws.close = AsyncMock()
        ws.send = AsyncMock(side_effect=lambda data, text: requests.append(json.loads(data)))
        ws.recv = AsyncMock(side_effect=events)
        return ws

    monkeypatch.setattr(codex, "_CodexConnect", AsyncMock(side_effect=connect))
    return agent, agent.backend_impl, requests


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


def test_original_items_are_kept_for_diagnostics_and_rebuilt_exactly_after_reload():
    model_items = [
        {"type": "reasoning", "id": "rs_1", "encrypted_content": "BLOB", "summary": []},
        {"type": "message", "role": "assistant", "id": "m1", "phase": "commentary",
         "content": [{"type": "output_text", "text": " First. ", "annotations": []}]},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "rows", "arguments": '{"limit":3}'},
        {"type": "reasoning", "id": "rs_2", "encrypted_content": "MORE"},
        {"type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "rows", "arguments": "{}"},
        {"type": "message", "role": "assistant", "id": "m2", "phase": "final_answer", "status": "completed",
         "content": [{"type": "output_text", "text": "Second", "logprobs": []},
                     {"type": "output_text", "text": "!"}]},
    ]
    original = json.dumps(model_items)
    turn = CodexBackend.from_response_items(model_items)
    assert turn["content"] == " First. Second!"
    assert turn["_codex_items"] == model_items
    assert "_codex" not in turn
    assert json.dumps(model_items) == original
    reloaded = json.loads(json.dumps(turn))
    assert CodexBackend.to_response_items([reloaded]) == model_items
    assert reloaded == turn


@pytest.mark.parametrize("keep", ["commentary", "final_answer"])
async def test_drop_one_message_preserves_the_other_phase_and_position(monkeypatch, keep):
    comment = {"type": "message", "role": "assistant", "id": "m1", "phase": "commentary",
               "content": [{"type": "output_text", "text": "Проверю. "}]}
    reason = {"type": "reasoning", "id": "rs", "encrypted_content": "BLOB"}
    final = {"type": "message", "role": "assistant", "id": "m2", "phase": "final_answer",
             "content": [{"type": "output_text", "text": "Готово"}, {"type": "output_text", "text": "."}]}
    original = [comment, reason, final]
    agent, backend, requests = make_backend(monkeypatch, [ws_answer()])
    turn = CodexBackend.from_response_items(json.loads(json.dumps(original)))
    turn["content"] = "Проверю. " if keep == "commentary" else "Готово."
    agent.memory._turns.append(turn)
    await agent.llm()
    sent = requests[0]["input"]
    expected = [comment, reason] if keep == "commentary" else [reason, final]
    assert [i for i in sent if i.get("role") != "developer"] == expected
    assert turn["_codex_items"] == original
    assert "content" in agent.transport.send_memory_info.await_args.args[0]
    await backend.close()


@pytest.mark.parametrize("before, after, expected", [
    (("Да", "Да!"), "Да!", [("final_answer", "Да!")]),
    (("Жду", "Ответ"), "ПроверяюОтвет", [("commentary", "Проверяю"), ("final_answer", "Ответ")]),
    (("Жду", "Ответ"), "ЖдуОтвет!", [("commentary", "Жду"), ("final_answer", "Ответ!")]),
    (("Жду", "Ответ"), "Новый текст", [(None, "Новый текст")]),
    (("Да", "Да"), "Да", [(None, "Да")]),
    (("Жду", "Ответ"), "", []),
])
def test_edited_message_boundaries(before, after, expected):
    original = [{"type": "message", "role": "assistant", "id": "m_" + phase, "phase": phase,
                 "content": [{"type": "output_text", "text": text}]}
                for phase, text in zip(("commentary", "final_answer"), before)]
    turn = CodexBackend.from_response_items(original)
    turn["content"] = after
    sent = CodexBackend.to_response_items([turn])
    assert [(m.get("phase"), m["content"][0]["text"]) for m in sent] == expected
    assert all(m.get("id") == ("m_" + m["phase"] if "phase" in m else None) for m in sent)


def test_edits_in_standard_fields_reach_codex():
    turn = CodexBackend.from_response_items([
        {"type": "message", "role": "assistant", "phase": "commentary", "content": [{"type": "output_text", "text": "old"}]},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "rows", "arguments": "{}"},
    ])
    turn["content"] = "edited text"
    turn["tool_calls"][0]["function"].update(name="read", arguments='{"n":1}')
    message, call = CodexBackend.to_response_items([turn])
    assert message["content"][0]["text"] == "edited text" and message["phase"] == "commentary"
    assert call == {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read", "arguments": '{"n":1}'}
    del turn["tool_calls"]
    assert CodexBackend.to_response_items([turn]) == [message]


@pytest.mark.parametrize("order", ["B", "BA", "XAB", "AXB", "BX", "X", ""])
def test_call_metadata_follows_identity_not_position(order):
    a, b = [{"type": "function_call", "id": "fc_" + key, "call_id": key, "name": "read",
             "arguments": "{}", "status": status} for key, status in [("A", "completed"), ("B", "incomplete")]]
    reason = {"type": "reasoning", "id": "rs", "encrypted_content": "BLOB"}
    turn = CodexBackend.from_response_items([a, reason, b])
    calls = {call["id"]: call for call in turn["tool_calls"]}
    calls["X"] = {**calls["A"], "id": "X"}
    turn["tool_calls"] = [calls[k] for k in order]
    expected = {"A": a, "B": b, "X": {"type": "function_call", "call_id": "X", "name": "read", "arguments": "{}"}}
    out = CodexBackend.to_response_items([json.loads(json.dumps(turn))])
    assert [item for item in out if item["type"] == "function_call"] == [expected[k] for k in order]
    assert [item for item in out if item["type"] != "function_call"] == [reason]
    if order == "B":
        assert out == [reason, b]


@pytest.mark.parametrize("texts", [[""], ["", "before", "", "after", ""]])
def test_original_empty_output_blocks_survive_replay(texts):
    original = [{"type": "message", "role": "assistant", "id": "m1", "phase": "final_answer",
                 "content": [{"type": "output_text", "text": text, "annotations": []} for text in texts]}]
    turn = CodexBackend.from_response_items(original)
    assert turn.get("content", "") == "".join(texts)
    assert CodexBackend.to_response_items([turn]) == original


def test_removing_assistant_text_does_not_send_an_empty_message():
    turn = CodexBackend.from_response_items([
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "old"}]},
        {"type": "function_call", "id": "fc", "call_id": "A", "name": "read", "arguments": "{}"},
    ])
    del turn["content"]
    assert [item["type"] for item in CodexBackend.to_response_items([turn])] == ["function_call"]


async def test_edits_override_raw_answer_and_warn_once_in_chat(monkeypatch):
    agent, backend, requests = make_backend(monkeypatch, [ws_answer()] * 4)
    original = [
        {"type": "message", "role": "assistant", "phase": "commentary",
         "content": [{"type": "output_text", "text": "private-original"}]},
        {"type": "function_call", "id": "fc_1", "call_id": "c", "name": "old", "arguments": '{"private":1}'},
    ]
    turn = CodexBackend.from_response_items(json.loads(json.dumps(original)))
    turn["_timestamp"] = "2026-12-16T22:00:00+00:00"
    agent.memory._turns += [turn, {"role": "tool", "tool_call_id": "c", "content": "ok"}]
    await agent.llm()
    assert requests[0]["input"][-3:-1] == original
    agent.transport.send_memory_info.assert_not_awaited()

    turn["content"] = "private-new"
    turn["tool_calls"][0]["function"].update(name="read", arguments="{}")
    await agent.llm()
    await agent.llm()
    for request in requests[1:]:
        message, call = request["input"][-3:-1]
        assert message["content"][0]["text"] == "private-new" and message["phase"] == "commentary"
        assert call == {**original[1], "name": "read", "arguments": "{}"}
        assert "private-original" not in json.dumps(request) and "_codex_items" not in json.dumps(request)
    assert turn["_codex_items"] == original
    agent.transport.send_memory_info.assert_awaited_once()
    notice = agent.transport.send_memory_info.await_args.args[0]
    assert "Codex" in notice and "content" in notice and "tool_calls" in notice
    assert turn["_timestamp"] in notice and "private" not in notice

    # Если поля совпали, но конвертер собрал не то, нужна отдельная диагностика.
    turn.update(CodexBackend.from_response_items(original))
    monkeypatch.setattr(CodexBackend, "_assistant_items", staticmethod(lambda t: original[1:]))
    await agent.llm()
    assert agent.transport.send_memory_info.await_count == 2
    assert "ошибка сборки" in agent.transport.send_memory_info.await_args.args[0]


async def test_tool_images_stay_with_their_calls_not_the_user(monkeypatch):
    agent, backend, requests = make_backend(monkeypatch, [ws_answer()])
    def image(n): return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,AAA{n}"}}
    user = {"role": "user", "content": [image(4)]}
    agent.memory._turns += [
        {"role": "tool", "tool_call_id": "A", "content": "{}"},
        {"role": "tool", "tool_call_id": "B", "content": "result"},
        {"role": "user", "_timestamp": "2026-12-16T00:00:00Z", "content": [
            {**image(i), "_tool_call_id": name} for i, name in enumerate("AAB")]}, user]
    before = json.dumps(agent.memory._turns)
    await agent.llm()
    outputs = [i for i in requests[0]["input"] if i.get("role") != "developer"]
    assert len(outputs) == 3 and json.dumps(agent.memory._turns) == before
    for item, name, text, indexes in [(outputs[0], "A", "{}", [0, 1]), (outputs[1], "B", "result", [2])]:
        assert item == {"type": "function_call_output", "call_id": name, "output": [
            {"type": "input_text", "text": text},
            *({"type": "input_image", "image_url": image(i)["image_url"]["url"]} for i in indexes)]}
    assert outputs[2] == CodexBackend.to_response_items([user])[0]


# ─── запрос ──────────────────────────────────────────────────────────────────

async def test_system_prompt_parts_preserve_order_text_and_notifications(monkeypatch):
    agent, backend, requests = make_backend(monkeypatch, [[completed()]])

    def block(priority, text):
        skill = Skill()
        skill.get_context_prompt_priority = lambda: priority
        skill.get_context_prompt = AsyncMock(return_value=text)
        return skill

    agent.skills = [block(-20, "LOG"), block(0, "A"), block(-10, "persona"), block(0, "B"), block(-5, "")]
    agent.memory._turns.append({"role": "user", "content": "question"})
    await agent.llm(system_prompt="last")
    *messages, user = requests[0]["input"]
    assert user["role"] == "user"
    assert messages == [
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}
        for text in ["A", "B", "persona", "LOG", "last"]
    ]
    # Строковый путь OpenAI и Claude по-прежнему даёт один и тот же текст.
    assert await backend._build_system_prompt("question", "last", notify=False) == "A\n\nB\n\npersona\n\nLOG\n\nlast"
    assert [call.args[0] for call in agent.transport.send_system_prompt.await_args_list] == [
        "[Skill]\nA", "[Skill]\nB", "[Skill]\npersona", "[Skill]\nLOG"]
    await backend.close()


async def test_request_carries_history_tools_and_session_headers(monkeypatch):
    agent, backend, requests = make_backend(monkeypatch, [[completed()]], skills=[TableSkill()])
    agent.memory._turns.append({"role": "user", "content": "сколько строк?"})

    await agent.llm(system_prompt="EXPLICIT-PROMPT")

    headers = codex._CodexConnect.await_args.kwargs["additional_headers"]
    assert headers["Authorization"] == "Bearer ACCESS"
    assert headers["ChatGPT-Account-ID"] == "ACCOUNT"
    assert headers["originator"] == "slon"
    assert headers["session-id"] == headers["thread-id"] == backend._session_id
    body = requests[0]
    assert body["prompt_cache_key"] == backend._session_id
    assert body["store"] is False and body["stream"] is True
    assert "instructions" not in body
    developer, identity, explicit, user = body["input"]
    assert developer["role"] == "developer" and developer["content"][0]["text"] == "CONTEXT-FROM-SKILL"
    assert identity["role"] == "developer" and "`test`" in identity["content"][0]["text"]
    assert explicit == {"type": "message", "role": "developer",
                        "content": [{"type": "input_text", "text": "EXPLICIT-PROMPT"}]}
    assert user["role"] == "user" and "сколько строк?" in json.dumps(user, ensure_ascii=False)
    rows_tool = next(t for t in body["tools"] if t["name"].endswith("rows"))
    assert rows_tool["type"] == "function" and "limit" in rows_tool["parameters"]["properties"]
    assert body["tool_choice"] == "auto"
    assert body["reasoning"]["effort"] == "high"
    assert body["include"] == ["reasoning.encrypted_content"]


async def test_session_is_stable_for_agent_thread_and_random_for_nameless(monkeypatch):
    _, first, _ = make_backend(monkeypatch)
    _, second, _ = make_backend(monkeypatch)
    assert first._session_id == second._session_id      # кэш переживает рестарт слона
    nameless = Agent(id="", model_name="m", backend="codex").backend_impl
    assert nameless._session_id != Agent(id="", model_name="m", backend="codex").backend_impl._session_id


# ─── ответ ───────────────────────────────────────────────────────────────────

async def test_tool_call_answer_becomes_a_turn_the_agent_loop_can_dispatch(monkeypatch):
    reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "BLOB", "summary": []}
    call = {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "table_rows", "arguments": '{"limit": 3}'}
    agent, backend, _ = make_backend(monkeypatch, [[
        {"type": "response.reasoning_summary_text.delta", "delta": "думаю"},
        {"type": "response.output_item.done", "item": reasoning},
        {"type": "response.output_item.done", "item": call},
        completed({"input_tokens": 10, "input_tokens_details": {"cached_tokens": 8}, "output_tokens": 2}),
    ]])
    agent.memory._turns.append({"role": "user", "content": "строки"})

    turn = await agent.llm()

    assert turn["role"] == "assistant" and "content" not in turn
    assert turn["tool_calls"] == [{"id": "call_9", "type": "function",
                                   "function": {"name": "table_rows", "arguments": '{"limit": 3}'}}]
    assert CodexBackend.to_response_items([turn]) == [reasoning, call]
    assert turn["_codex_items"] == [reasoning, call]
    assert agent.transport.send_thinking.await_args_list[-1].args[0] == "думаю"


async def test_thinking_weight_reported_by_the_server_is_kept_in_the_turn(monkeypatch):
    # Мысли уходят модели в каждом запросе внутри _codex_items — оценка их не видит.
    reasoning = {"type": "reasoning", "id": "rs_1", "encrypted_content": "BLOB", "summary": []}
    agent, _, _ = make_backend(monkeypatch, [[
        {"type": "response.output_item.done", "item": reasoning},
        {"type": "response.output_text.delta", "delta": "ок"},
        {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant",
                                                       "content": [{"type": "output_text", "text": "ок"}]}},
        completed({"output_tokens": 900, "output_tokens_details": {"reasoning_tokens": 850}}),
    ]])
    agent.memory._turns.append({"role": "user", "content": "вопрос"})

    turn = await agent.llm()

    assert turn["_thinking_usage"] == 850
    assert Memory.count_tokens([turn]) == 850 + Memory.count_tokens([{"content": "ок"}])


async def test_text_answer_streams_to_chat(monkeypatch):
    message = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "три строки"}]}
    agent, backend, _ = make_backend(monkeypatch, [[
        {"type": "response.output_text.delta", "delta": "три "},
        {"type": "response.output_text.delta", "delta": "строки"},
        {"type": "response.output_item.done", "item": message},
        completed(),
    ]])
    agent.memory._turns.append({"role": "user", "content": "сколько?"})

    turn = await agent.llm()

    assert turn["content"] == "три строки" and "tool_calls" not in turn
    sent = [(c.args[0], c.kwargs.get("final")) for c in agent.transport.send_message.await_args_list]
    assert sent == [("три ", False), ("три строки", False), ("три строки", True)]
    assert len({c.args[1] for c in agent.transport.send_message.await_args_list}) == 1     # один пузырь


async def test_next_request_replays_the_stored_answer(monkeypatch):
    call = {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "table_rows", "arguments": "{}"}
    agent, backend, requests = make_backend(monkeypatch, [
        [{"type": "response.output_item.done", "item": call}, completed()],
        [{"type": "response.output_text.delta", "delta": "ок"}, completed()],
    ])
    agent.memory._turns.append({"role": "user", "content": "строки"})
    turn = await agent.llm()
    agent.memory._turns += [turn, {"role": "tool", "tool_call_id": "call_9", "name": "table_rows", "content": '{"rows": []}'}]

    await agent.llm()

    replayed = requests[1]["input"]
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
        [{"type": "response.output_item.done", "item": call}, completed()],
        [{"type": "response.output_text.delta", "delta": "учёл"}, completed()],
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
    tail = requests[1]["input"][-2:]
    assert tail[0] == {"type": "function_call_output", "call_id": "call_1", "output": '{"done": true}'}
    assert tail[1]["role"] == "user" and "и ещё учти вот это" in json.dumps(tail[1], ensure_ascii=False)


# ─── кэш ─────────────────────────────────────────────────────────────────────

def usage(input_tokens, cached):
    return {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": cached}, "output_tokens": 1}


async def test_chat_is_told_when_the_cache_is_lost(monkeypatch):
    answer = {"type": "response.output_text.delta", "delta": "ок"}
    agent, backend, _ = make_backend(monkeypatch, [
        [answer, completed(usage(9_000, 0))],         # новый разговор: кэшу взяться неоткуда
        [answer, completed(usage(9_200, 8_960))],     # история выросла, начало из кэша
        [answer, completed(usage(9_400, 9_088))],
        [answer, completed(usage(9_600, 0))],         # начало изменилось или кэш истёк
        [answer, completed(usage(9_800, 9_472))],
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
    agent, backend, _ = make_backend(monkeypatch, [[answer, completed(usage(60_000, 0))]])
    agent.memory._turns += [{"role": "user", "content": "вчера"}, {"role": "assistant", "content": "ответ"},
                            {"role": "user", "content": "сегодня"}]

    await agent.llm()

    assert [c.args[0] for c in agent.transport.send_memory_info.await_args_list] == [
        "⚠️ Кэш сброшен: заново прочитано 60 000 из 60 000 токенов"]


async def test_partial_cache_loss_is_reported_too(monkeypatch):
    # Сменился системный промпт: тулы в начале запроса остались в кэше, история прочитана заново.
    answer = {"type": "response.output_text.delta", "delta": "ок"}
    agent, backend, _ = make_backend(monkeypatch, [
        [answer, completed(usage(50_000, 49_920))],
        [answer, completed(usage(50_300, 2_048))],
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
        [{"type": "response.failed", "response": {"error": {"message": "overloaded"}}}],
        [{"type": "response.output_text.delta", "delta": "ок"}, completed()],
    ])
    agent.memory._turns.append({"role": "user", "content": "привет"})

    turn = await agent.llm()

    assert turn["content"] == "ок" and len(requests) == 2


async def test_output_limit_is_sent_and_hitting_it_is_not_retried(monkeypatch):
    agent, backend, requests = make_backend(monkeypatch, [
        [{"type": "response.incomplete", "response": {"incomplete_details": {"reason": "max_output_tokens"}}}],
    ])
    agent.memory._turns.append({"role": "user", "content": "напиши длинно"})

    with pytest.raises(BadFinishReason, match="max_output_tokens"):
        await agent.llm(max_tokens=16, temperature=0.3)

    body = requests[0]
    assert body["max_output_tokens"] == 16
    assert "temperature" not in body      # сервер отвечает на него 400
    assert len(requests) == 1


async def test_unauthorized_asks_codex_to_refresh_the_token(monkeypatch):
    monkeypatch.setattr(codex.asyncio, "sleep", AsyncMock())
    refresh = AsyncMock()
    monkeypatch.setattr(codex, "refresh_token", refresh)
    agent, backend, requests = make_backend(monkeypatch, [
        [{"type": "error", "status": 401, "error": {"message": "token expired"}}],
        [{"type": "response.output_text.delta", "delta": "ок"}, completed()],
    ])
    agent.memory._turns.append({"role": "user", "content": "привет"})

    turn = await agent.llm()

    assert turn["content"] == "ок"
    refresh.assert_awaited_once()


async def test_token_close_to_expiry_is_refreshed_before_the_request(monkeypatch):
    refresh = AsyncMock()
    monkeypatch.setattr(codex, "refresh_token", refresh)
    agent, backend, _ = make_backend(monkeypatch, [[completed()]], expires_in=3600)
    agent.memory._turns.append({"role": "user", "content": "привет"})

    await agent.llm()

    refresh.assert_awaited_once()


def test_missing_login_names_the_fix(monkeypatch, tmp_path):
    monkeypatch.setattr(codex, "_AUTH_FILE", str(tmp_path / "auth.json"))
    with pytest.raises(RuntimeError, match="codex login"):
        codex.read_token()


# ─── WebSocket: один сокет на тред, продолжаем только точный префикс ────────────

def ws_answer(rid="r1"):
    return [
        {"type": "response.output_text.delta", "delta": "ok"},
        {"type": "response.output_item.done", "item": {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "ok"}]}},
        {"type": "response.completed", "response": {"id": rid, "usage": usage(500, 300)}},
    ]


async def test_ws_image_once_then_tool_result_then_next_message(monkeypatch):
    call = {"type": "function_call", "id": "fc_1", "call_id": "c", "name": "table_rows", "arguments": "{}"}
    start = [
        {"type": "response.output_item.done", "item": {"type": "reasoning", "encrypted_content": "BLOB"}},
        {"type": "response.output_item.done", "item": call},
        {"type": "response.completed", "response": {"id": "r0"}},
    ]
    agent, backend, requests = make_backend(monkeypatch, [start, ws_answer(), ws_answer("r2")], skills=[TableSkill()])
    history = agent.memory._turns
    history.append({"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}]})
    history.append(await agent.llm())
    history.append({"role": "tool", "tool_call_id": "c", "content": "result"})
    history.append(await agent.llm())
    history.append({"role": "user", "content": "next"})
    assert (await agent.llm())["content"] == "ok"
    codex._CodexConnect.assert_awaited_once()
    url, = codex._CodexConnect.await_args.args
    assert url == "wss://chatgpt.com/backend-api/codex/responses"
    kwargs = codex._CodexConnect.await_args.kwargs
    assert kwargs["proxy"] == codex._proxy()
    assert kwargs["additional_headers"]["session-id"] == backend._session_id
    ws = backend._ws
    first, tool_result, followup = requests
    assert all(c.kwargs["text"] for c in ws.send.await_args_list)
    assert first["type"] == "response.create" and first["store"] is False
    assert "previous_response_id" not in first and "data:image" in json.dumps(first)
    assert tool_result["previous_response_id"] == "r0" and tool_result["tools"] == first["tools"]
    assert tool_result["input"] == [{"type": "function_call_output", "call_id": "c", "output": "result"}]
    assert followup["previous_response_id"] == "r1" and len(followup["input"]) == 1
    assert "next" in json.dumps(followup["input"]) and "data:image" not in json.dumps(followup)
    assert backend._cached_tokens_before == 300
    await backend.close()
    ws.close.assert_awaited_once()


async def test_ws_reordering_calls_resends_full_history_with_matching_ids(monkeypatch):
    calls = [{"type": "function_call", "id": "fc_" + key, "call_id": key, "name": "read", "arguments": "{}"}
             for key in ("A", "B")]
    start = [{"type": "response.output_item.done", "item": call} for call in calls]
    start.append({"type": "response.completed", "response": {"id": "r0"}})
    agent, backend, requests = make_backend(monkeypatch, [start, ws_answer()])
    history = agent.memory._turns
    history.append({"role": "user", "content": "read"})
    turn = await agent.llm()
    turn["tool_calls"].reverse()
    history.append(turn)
    history.extend({"role": "tool", "tool_call_id": key, "content": key} for key in ("B", "A"))
    await agent.llm()
    request = requests[-1]
    assert "previous_response_id" not in request
    assert request["input"][-4:-2] == calls[::-1]
    assert turn["_codex_items"] == calls
    assert "tool_calls" in agent.transport.send_memory_info.await_args.args[0]
    await backend.close()


@pytest.mark.parametrize("change", ["prompt", "history", "tools", "answer", "model", "token", "disconnect"])
async def test_ws_restarts_from_full_history(monkeypatch, change):
    agent, backend, requests = make_backend(monkeypatch, [ws_answer(), ws_answer("r2")])
    history = agent.memory._turns
    history.append({"role": "user", "content": "first"})
    history.append(await agent.llm(system_prompt="old"))
    history.append({"role": "user", "content": "next"})
    if change == "history": del history[0]
    if change == "answer": history[1]["content"] = "edited"
    if change == "model": agent.model_name = "other"
    if change == "tools": agent.skills.append(TableSkill())
    if change == "token": monkeypatch.setattr(codex, "read_token", lambda: ("NEW", "ACCOUNT", time.time() + 200000))
    if change == "disconnect": backend._ws.close_code = 1000
    await agent.llm(system_prompt="new" if change == "prompt" else "old")
    second = requests[1]
    assert "previous_response_id" not in second
    prefix = [item for item in second["input"] if item.get("role") == "developer"]
    assert prefix[-1]["content"][0]["text"] == ("new" if change == "prompt" else "old")
    assert second["input"] == [*prefix, *CodexBackend.to_response_items(history)]
    assert codex._CodexConnect.await_count == (2 if change in ("disconnect", "token") else 1)
    await backend.close()


@pytest.mark.parametrize("failure", [
    OSError("disconnected"),
    {"type": "error", "error": {"code": "websocket_connection_limit_reached"}},
    {"type": "error", "error": {"code": "previous_response_not_found"}},
    {"type": "response.failed", "response": {"error": {"code": "previous_response_not_found"}}},
])
async def test_ws_failure_reconnects_replays_full_input_then_resumes_deltas(monkeypatch, failure, caplog):
    monkeypatch.setattr(codex.asyncio, "sleep", AsyncMock())
    agent, backend, requests = make_backend(monkeypatch, [
        ws_answer(), [{"type": "response.output_text.delta", "delta": "partial"}, failure],
        ws_answer("r2"), ws_answer("r3"),
    ])
    history = agent.memory._turns
    history.append({"role": "user", "content": "first"})
    history.append(await agent.llm())
    first_socket = backend._ws
    history.append({"role": "user", "content": "next"})
    turn = await agent.llm()
    assert turn["content"] == "ok"
    first, failed, replay = requests
    assert failed["previous_response_id"] == "r1" and "previous_response_id" not in replay
    assert replay["input"] == [first["input"][0], *CodexBackend.to_response_items(history)]
    assert backend._ws is not first_socket
    first_socket.close.assert_awaited_once()
    history.extend([turn, {"role": "user", "content": "more"}])
    await agent.llm()
    assert codex._CodexConnect.await_count == 2
    assert requests[3]["previous_response_id"] == "r2" and len(requests[3]["input"]) == 1
    assert all(r["prompt_cache_key"] == backend._session_id for r in requests)
    if isinstance(failure, dict):
        assert failure.get("response", failure)["error"]["code"] in caplog.text
    await backend.close()


async def test_ws_cancel_drops_unread_events_without_replaying(monkeypatch):
    agent, backend, _ = make_backend(monkeypatch, [ws_answer(), [asyncio.CancelledError()]])
    agent.memory._turns.append({"role": "user", "content": "first"})
    agent.memory._turns.append(await agent.llm())
    agent.memory._turns.append({"role": "user", "content": "stop"})
    ws = backend._ws
    with pytest.raises(asyncio.CancelledError):
        await agent.llm()
    ws.close.assert_awaited_once()
    assert backend._previous is None and backend._ws is None
    await backend.close()


async def test_ws_eof_never_dispatches_partial_tool_call(monkeypatch):
    monkeypatch.setattr(codex.asyncio, "sleep", AsyncMock())
    call = {"type": "function_call", "call_id": "c", "name": "table_rows", "arguments": "{}"}
    agent, backend, requests = make_backend(monkeypatch, [
        [{"type": "response.output_item.done", "item": call}, EOFError()], ws_answer()])
    agent.memory._turns.append({"role": "user", "content": "test"})
    turn = await agent.llm()
    assert len(requests) == 2 and turn["content"] == "ok" and "tool_calls" not in turn


async def test_ws_handshake_failure_uses_only_the_normal_retry_budget(monkeypatch):
    monkeypatch.setattr(codex.asyncio, "sleep", AsyncMock())
    agent, backend, _ = make_backend(monkeypatch)
    monkeypatch.setattr(codex, "_CodexConnect", AsyncMock(side_effect=OSError("offline")))
    with pytest.raises(OSError, match="offline"):
        await agent.llm()
    assert codex._CodexConnect.await_count == 5
    assert [c.args[0] for c in codex.asyncio.sleep.await_args_list] == [0.5, 1, 2, 4]
    assert backend._ws is None


async def test_ws_handshake_401_refreshes_and_reconnects(monkeypatch):
    monkeypatch.setattr(codex.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(codex, "refresh_token", AsyncMock())
    agent, backend, _ = make_backend(monkeypatch, [ws_answer()])
    connect = codex._CodexConnect.side_effect

    async def unauthorized_once(url, **kwargs):
        codex._CodexConnect.side_effect = connect
        raise codex.InvalidStatus(MagicMock(status_code=401))

    codex._CodexConnect.side_effect = unauthorized_once
    assert (await agent.llm())["content"] == "ok"
    codex.refresh_token.assert_awaited_once()
    await backend.close()


async def test_ws_rejects_redirect_without_forwarding_auth():
    redirect = MagicMock(status_code=307, headers={"Location": "wss://example.org/"})
    exc = codex.InvalidStatus(redirect)
    assert codex._CodexConnect("wss://chatgpt.com/").process_redirect(exc) is exc


async def test_anonymous_agent_uses_its_own_socket_and_closes_it(monkeypatch):
    _, backend, requests = make_backend(monkeypatch, [ws_answer()])
    sub = Agent(id="", model_name="gpt-test", backend="codex")
    try:
        await sub.memory.add_turn({"role": "user", "content": "shorten"})
        assert (await sub.llm(system_prompt="summarize"))["content"] == "ok"
        ws = sub.backend_impl._ws
        assert requests[0]["prompt_cache_key"] == sub.backend_impl._session_id != backend._session_id
    finally:
        await sub.close()
    ws.close.assert_awaited_once()


@pytest.mark.parametrize("finish", [completed(), EOFError(), asyncio.CancelledError()])
async def test_image_skill_uses_an_independent_ws_and_waits_for_completion(monkeypatch, tmp_path, finish):
    from src.skills.codex_image import CodexImageSkill
    skill = CodexImageSkill()
    image = {"type": "image_generation_call", "result": "YWJj"}
    agent, backend, requests = make_backend(monkeypatch, [ws_answer(), [
        {"type": "response.output_item.done", "item": image}, finish]], skills=[skill])
    agent.transport.send_images = AsyncMock()
    path = tmp_path / "test.png"
    agent.sandbox = MagicMock()
    agent.sandbox.resolve_path.return_value = str(path)
    await agent.llm()
    connect = codex._CodexConnect.side_effect
    image_ws = await connect(None, additional_headers={})
    codex._CodexConnect.side_effect = [image_ws]
    if isinstance(finish, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await skill.generate_image("red circle")
    else:
        result = await skill.generate_image("red circle")
        if isinstance(finish, EOFError):
            assert "error" in result and not path.exists()
            agent.transport.send_images.assert_not_awaited()
        else:
            assert result["status"] == "success" and path.read_bytes() == b"abc"
            agent.transport.send_images.assert_awaited_once_with([str(path)])
    assert len(requests) == 2 and requests[1]["tools"] == [{"type": "image_generation"}]
    assert requests[1]["prompt_cache_key"] != backend._session_id
    image_ws.close.assert_awaited_once()
    backend._ws.close.assert_not_awaited()
    await backend.close()

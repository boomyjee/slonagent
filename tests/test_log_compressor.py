"""
Тесты LogCompressor.

Запуск:
    venv\\Scripts\\python -m pytest tests/test_log_compressor.py -v
"""
import asyncio
import os
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

from src.memory.compressors.log import (
    _add_relative_time,
    _format_gap,
    _format_relative_time,
    _optimize_for_context,
    _parse_observations,
    _parse_xml_tag,
    LogCompressor,
)
from agent import Skill
from src.memory.providers.base import BaseProvider
from src.memory.memory import load_turns_json


class PassthroughCompressor(BaseProvider):
    def __init__(self): super().__init__(consolidate_tokens=0)
    async def compress(self, turns): return turns


def make_agent(tmp_path, thread_id=""):
    from agent import Agent
    return Agent(
        id="test",
        model_name="test",
        api_key="test",
        base_url="http://test",
        agent_dir=str(tmp_path), thread_id=thread_id,
        memory_compressor=PassthroughCompressor(),
    )


async def wait_for_observation(start):
    # Ждём только задачи, запущенные компрессором, не меняя asyncio в остальных модулях.
    with patch("src.memory.compressors.log.asyncio", wraps=asyncio) as aio:
        async with asyncio.TaskGroup() as tasks:
            aio.create_task.side_effect = tasks.create_task
            await start


def make_turns(n: int, chars: int = 1000) -> list:
    turns = []
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        content = [{"type": "text", "text": "x" * chars}] if role == "user" else "x" * chars
        turns.append({"role": role, "content": content, "_timestamp": f"2025-01-01T00:00:00.{i:06d}+00:00"})
    return turns


# ═══════════════════════════════════════════════════════════════════════════════
# Чистые функции
# ═══════════════════════════════════════════════════════════════════════════════

class TestParseXmlTag:

    def test_extracts_content(self):
        text = "<observations>hello world</observations>"
        assert _parse_xml_tag(text, "observations") == "hello world"

    def test_multiline(self):
        text = "<observations>\nline1\nline2\n</observations>"
        assert _parse_xml_tag(text, "observations") == "line1\nline2"

    def test_missing_tag_returns_empty(self):
        assert _parse_xml_tag("no tags here", "observations") == ""

    def test_case_insensitive(self):
        assert _parse_xml_tag("<OBSERVATIONS>data</OBSERVATIONS>", "observations") == "data"


class TestParseObservations:

    def test_extracts_xml_observations(self):
        text = "<observations>\n* item1\n* item2\n</observations>"
        result = _parse_observations(text)
        assert "item1" in result

    def test_fallback_to_bullet_list(self):
        text = "some text\n- item1\n- item2\n"
        result = _parse_observations(text)
        assert "item1" in result

    def test_empty_when_no_xml_or_bullets(self):
        # Mastra extractListItemsOnly: пусто если нет ни <observations>, ни list-items
        text = "plain text no bullets"
        assert _parse_observations(text) == ""

    def test_numbered_list_fallback(self):
        text = "1. item one\n2. item two"
        result = _parse_observations(text)
        assert "item one" in result and "item two" in result

    def test_multi_block_observations(self):
        text = "<observations>\n* a\n</observations>\n<observations>\n* b\n</observations>"
        result = _parse_observations(text)
        assert "a" in result and "b" in result

    def test_inline_observations_tag_ignored(self):
        # Mastra: тег должен быть в начале строки, иначе не парсится
        text = "User mentioned <observations>tag</observations> in chat"
        assert _parse_observations(text) == ""

    def test_truncates_long_lines(self):
        # Уникальный контент — иначе degenerate-детектор сработает раньше truncate
        long = "* " + " ".join(str(i) for i in range(3500))
        result = _parse_observations(f"<observations>\n{long}\n</observations>")
        assert "[truncated]" in result
        assert len(result.splitlines()[0]) < 11_000

    def test_degenerate_repetition_returns_empty(self):
        # повторяющееся 200-char окно > 40% sampled windows
        chunk = "abc" * 70  # ≥200 chars
        text = chunk * 100  # длинный текст с повторами
        assert _parse_observations(text) == ""


class TestFormatRelativeTime:

    def test_today(self):
        now = datetime(2025, 6, 15)
        assert _format_relative_time(datetime(2025, 6, 15), now) == "today"

    def test_yesterday(self):
        now = datetime(2025, 6, 15)
        assert _format_relative_time(datetime(2025, 6, 14), now) == "yesterday"

    def test_days_ago(self):
        now = datetime(2025, 6, 15)
        assert "days ago" in _format_relative_time(datetime(2025, 6, 10), now)

    def test_weeks_ago(self):
        now = datetime(2025, 6, 15)
        assert "week" in _format_relative_time(datetime(2025, 6, 1), now)

    def test_months_ago(self):
        now = datetime(2025, 6, 15)
        assert "month" in _format_relative_time(datetime(2025, 4, 1), now)

    def test_future(self):
        now = datetime(2025, 6, 15)
        result = _format_relative_time(datetime(2025, 6, 17), now)
        assert "in" in result


class TestFormatGap:

    def test_same_day_no_gap(self):
        assert _format_gap(datetime(2025, 6, 15), datetime(2025, 6, 15)) is None

    def test_next_day_no_gap(self):
        assert _format_gap(datetime(2025, 6, 15), datetime(2025, 6, 16)) is None

    def test_few_days_gap(self):
        result = _format_gap(datetime(2025, 6, 10), datetime(2025, 6, 15))
        assert result is not None and "days" in result

    def test_week_gap(self):
        result = _format_gap(datetime(2025, 6, 1), datetime(2025, 6, 9))
        assert result is not None and "week" in result


class TestOptimizeForContext:

    def test_removes_yellow_emoji(self):
        assert "🟡" not in _optimize_for_context("🟡 item")

    def test_removes_green_emoji(self):
        assert "🟢" not in _optimize_for_context("🟢 item")

    def test_keeps_red_emoji(self):
        assert "🔴" in _optimize_for_context("🔴 item")

    def test_replaces_arrow(self):
        result = _optimize_for_context("a -> b")
        assert "->" not in result

    def test_collapses_extra_newlines(self):
        result = _optimize_for_context("a\n\n\n\nb")
        assert "\n\n\n" not in result


class TestAddRelativeTime:

    def test_adds_relative_to_date_header(self):
        obs = "Date: Jun 1, 2025\n* item"
        now = datetime(2025, 6, 15)
        result = _add_relative_time(obs, now)
        assert "(" in result  # относительное время добавлено

    def test_no_dates_passthrough(self):
        obs = "* just items no dates"
        now = datetime(2025, 6, 15)
        assert _add_relative_time(obs, now) == obs

    def test_gap_inserted_between_dates(self):
        obs = "Date: Jun 1, 2025\n* item1\n\nDate: Jun 10, 2025\n* item2"
        now = datetime(2025, 6, 15)
        result = _add_relative_time(obs, now)
        assert "later" in result or "days" in result


# ═══════════════════════════════════════════════════════════════════════════════
# LogCompressor.compress — keep recent + unobserved
# ═══════════════════════════════════════════════════════════════════════════════

class TestLogCompressorCompress:

    def _make_compressor(self, tmp_path, thread_id="", **kwargs):
        agent = make_agent(tmp_path, thread_id)
        c = LogCompressor(
            model_name="test", api_key="test", base_url="http://test",
            recent_tokens=kwargs.get("recent_tokens", 100),
            min_recent_turns=kwargs.get("min_recent_turns", 1),
            max_recent_turns_tokens=kwargs.get("max_recent_turns_tokens", 50_000),
            compress_after_tokens=kwargs.get("compress_after_tokens", 30_000),
            reflect_after_tokens=kwargs.get("reflect_after_tokens", 999_999),
        )
        c.register(agent)
        return c

    @pytest.mark.asyncio
    async def test_keeps_all_turns_when_all_unobserved(self, tmp_path):
        c = self._make_compressor(tmp_path)
        turns = make_turns(6, chars=500)
        turns[-1]["_observed"] = True  # старые метки без cutoff больше не обрезают историю
        result = await c.compress(turns)
        assert result == turns

    @pytest.mark.asyncio
    async def test_trims_observed_to_recent_budget(self, tmp_path):
        c = self._make_compressor(tmp_path, recent_tokens=50, min_recent_turns=1)
        turns = make_turns(10, chars=500)
        c.observed_cutoff = turns[-1]["_timestamp"]
        result = await c.compress(turns)
        assert result == turns[-1:]

    @pytest.mark.asyncio
    async def test_min_recent_turns_floor(self, tmp_path):
        c = self._make_compressor(tmp_path, recent_tokens=1, min_recent_turns=3)
        turns = make_turns(6, chars=200)
        c.observed_cutoff = turns[-1]["_timestamp"]
        result = await c.compress(turns)
        assert result == turns[-3:]

    @pytest.mark.asyncio
    async def test_unobserved_kept_beyond_recent_budget(self, tmp_path):
        c = self._make_compressor(tmp_path, recent_tokens=50, min_recent_turns=0)
        turns = make_turns(10, chars=500)
        c.observed_cutoff = turns[5]["_timestamp"]
        result = await c.compress(turns)
        assert result == turns[6:]

    @pytest.mark.asyncio
    async def test_shared_cutoff_across_threads(self, tmp_path):
        writer = self._make_compressor(tmp_path)
        reader = self._make_compressor(tmp_path, thread_id="other", recent_tokens=0, min_recent_turns=0)
        turns = make_turns(4)
        assert await reader.compress(turns) == turns
        await wait_for_observation(writer._consolidate([], cutoff=turns[1]["_timestamp"]))
        assert await reader.compress(turns) == turns[2:]
        writer.observed_cutoff = turns[2]["_timestamp"]
        assert await reader.compress(turns) == turns[2:]  # вопрос уже обработан, ответ ещё нет
        writer.observed_cutoff = turns[3]["_timestamp"]
        assert await reader.compress(turns) == []

    @pytest.mark.asyncio
    async def test_cutoff_inside_tool_chain_keeps_request(self, tmp_path):
        c = self._make_compressor(tmp_path, recent_tokens=0, min_recent_turns=0)
        turns = make_turns(6)
        turns[3]["tool_calls"] = [{"id": "read"}]
        turns[4].update(role="tool", tool_call_id="read", content="result")
        c.observed_cutoff = turns[4]["_timestamp"]
        assert await c.compress(turns[:5]) == turns[2:5]

    @pytest.mark.asyncio
    async def test_observation_message_filtered(self, tmp_path):
        c = self._make_compressor(tmp_path)
        om = {"role": "user", "content": "obs", "_observation_message": True}
        turns = [om] + make_turns(4, chars=100)
        result = await c.compress(turns)
        assert om not in result


# ═══════════════════════════════════════════════════════════════════════════════
# _optimize_for_context — items collapsed preservation
# ═══════════════════════════════════════════════════════════════════════════════

class TestOptimizeForContextCollapsed:

    def test_preserves_items_collapsed_marker(self):
        text = "* [72 items collapsed - ID: b1fa] some summary"
        result = _optimize_for_context(text)
        assert "72 items collapsed" in result

    def test_removes_regular_semantic_tags(self):
        result = _optimize_for_context("* [label, context] some observation")
        assert "[label, context]" not in result

    def test_keeps_checkmark_emoji(self):
        result = _optimize_for_context("* ✅ Task done")
        assert "✅" in result


# ═══════════════════════════════════════════════════════════════════════════════
# LogCompressor._consolidate — observer + reflector через mock LLM
# ═══════════════════════════════════════════════════════════════════════════════

class TestLogCompressorConsolidate:

    def _make_compressor(self, tmp_path, reflect_after=999999):
        agent = make_agent(tmp_path)
        c = LogCompressor(
            model_name="test", api_key="test", base_url="http://test",
            recent_tokens=100,
            min_recent_turns=1,
            compress_after_tokens=1,
            reflect_after_tokens=reflect_after,
        )
        c.register(agent)
        return c

    def _mock_llm(self, c, response_text: str, monkeypatch):
        # _generate создаёт эфемерного Agent на каждый вызов (как FactProvider) —
        # патчим конструктор в модуле, сохраняя настоящий classmethod turn_text.
        from src.memory.compressors import log as logmod
        fake = MagicMock()
        fake.memory.add_turn = AsyncMock()
        fake.llm = AsyncMock(return_value={"role": "assistant", "content": response_text})
        fake.close = AsyncMock()
        agent_cls = MagicMock(return_value=fake)
        agent_cls.turn_text = logmod.Agent.turn_text
        monkeypatch.setattr(logmod, "Agent", agent_cls)
        return fake

    @pytest.mark.asyncio
    async def test_anonymous_only_marks_cutoff_without_notifications(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path)
        await c.start()
        monkeypatch.setattr(c.agent.transport, "send_memory_info", AsyncMock())
        monkeypatch.setattr(c, "_run_observer", AsyncMock())
        turn = {"role": "assistant", "content": "anonymous", "_anonymous": True,
                "_timestamp": "2025-01-01T00:00:00"}
        c.agent.memory._turns.append(turn)
        await wait_for_observation(c.add_turn(turn))
        assert c.observed_cutoff == turn["_timestamp"]
        assert "_observed" not in turn
        c._run_observer.assert_not_awaited()
        c.agent.transport.send_memory_info.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_batch_stays_on_disk_and_a_successful_one_is_removed(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path)
        await c.start()
        monkeypatch.setattr(c.agent.transport, "send_memory_info", AsyncMock())

        def processing():
            return [load_turns_json(str(p)) for p in sorted(Path(c.agent.memory.memory_dir).glob("PROCESSING_*.json"))]

        monkeypatch.setattr(c, "_run_observer", AsyncMock(side_effect=RuntimeError("сбой")))
        failed = make_turns(2)
        for turn in failed:
            await wait_for_observation(c.add_turn(turn))
        assert processing() == [failed]

        monkeypatch.setattr(c, "_run_observer", AsyncMock(return_value="наблюдение"))
        for turn in make_turns(2):
            await wait_for_observation(c.add_turn(turn))
        assert processing() == [failed]

    @pytest.mark.asyncio
    async def test_failed_log_replace_keeps_previous_log_and_notifies(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path)
        c._write_log("старые наблюдения")
        monkeypatch.setattr(c, "_run_observer", AsyncMock(return_value="новые наблюдения"))
        notify = AsyncMock()
        monkeypatch.setattr(c.agent.transport, "send_memory_info", notify)
        with patch("os.replace", side_effect=PermissionError("replace failed")):
            await wait_for_observation(c._consolidate(make_turns(2)))
        assert c._read_log() == "старые наблюдения"
        assert not list(tmp_path.rglob("*.tmp"))
        assert notify.await_args.args[0] == "Не смог обновить память: replace failed"

    @pytest.mark.asyncio
    async def test_empty_observer_advances_cutoff(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path)
        self._mock_llm(c, "", monkeypatch)
        turns = make_turns(4, chars=200)
        c.agent.memory._turns.extend(turns)
        await wait_for_observation(c._consolidate(turns, cutoff=turns[-1]["_timestamp"]))
        # LOG.md не появился — observer вернул пусто
        assert not os.path.exists(c._log_path())
        assert c.observed_cutoff == turns[-1]["_timestamp"]

    @pytest.mark.asyncio
    async def test_observer_writes_log_and_cutoff(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path)
        self._mock_llm(c, "<observations>\n* 🔴 hello\n</observations>", monkeypatch)
        turns = make_turns(4, chars=200)
        c.agent.memory._turns.extend(turns)
        await wait_for_observation(c._consolidate(turns, cutoff=turns[-1]["_timestamp"]))
        assert os.path.exists(c._log_path())
        assert c.observed_cutoff == turns[-1]["_timestamp"]
        assert not any("_observed" in t for t in turns)
        log_content = c._read_log()
        assert "hello" in log_content

    @pytest.mark.asyncio
    async def test_thread_grouping_wraps_each(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path)
        self._mock_llm(c, "<observations>\n* 🔴 obs\n</observations>", monkeypatch)
        turns = [
            {"role": "user", "content": "a", "_thread_id": "t1"},
            {"role": "assistant", "content": "b", "_thread_id": "t1"},
            {"role": "user", "content": "c", "_thread_id": "t2"},
            {"role": "assistant", "content": "d", "_thread_id": "t2"},
        ]
        await wait_for_observation(c._consolidate(turns))
        log_content = c._read_log()
        assert '<thread id="t1">' in log_content
        assert '<thread id="t2">' in log_content

    @pytest.mark.asyncio
    async def test_one_start_before_observers_and_one_final_report(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path)
        events = []
        monkeypatch.setattr(c.agent.transport, "send_memory_info", AsyncMock(side_effect=events.append))

        async def observe(group, existing):
            events.append("observer")
            return "obs"

        monkeypatch.setattr(c, "_run_observer", observe)
        turns = make_turns(4)
        for turn, tid in zip(turns, ["", "t1", "", "t2"]):
            turn["_thread_id"] = tid
        await wait_for_observation(c._consolidate(turns))

        assert events[:-1] == ["Наблюдаю за 4 сообщениями (main, t1, t2)…", "observer", "observer", "observer"]
        assert events[-1] == "Новые наблюдения:\n" + c._read_log()

    @pytest.mark.asyncio
    async def test_reflector_triggered_when_obs_exceed_threshold(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path, reflect_after=50)
        big_obs = "<observations>\n* 🔴 (10:00) " + "x" * 400 + "\n</observations>"
        small_reflected = "<observations>\n* 🔴 (10:00) condensed\n</observations>"

        call_count = 0
        async def side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            return {"role": "assistant", "content": big_obs if call_count == 1 else small_reflected}

        fake = self._mock_llm(c, "", monkeypatch)
        fake.llm = AsyncMock(side_effect=side_effect)
        await wait_for_observation(c._consolidate(make_turns(4, chars=200)))

        assert call_count == 2
        assert "condensed" in c._read_log()

    @pytest.mark.asyncio
    async def test_reflector_keeps_original_ask_and_limit_on_retry(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path, reflect_after=50)
        generate = AsyncMock(side_effect=[f"<observations>\n{'x' * (4*n)}\n</observations>" for n in (30, 22)])
        monkeypatch.setattr(c, "_generate", generate)
        assert await c._run_reflector("x" * 200) == "x" * 88  # 50 → 30 → 22: просим 15, принимаем до 25
        assert generate.await_count == 2
        for call in generate.await_args_list:
            assert "at or below 15 tokens" in call.args[2]
            assert "25 tokens" not in call.args[2]

    @pytest.mark.asyncio
    async def test_reflector_accepts_exact_custom_limit(self, monkeypatch):
        c = LogCompressor(model_name="test", reflect_ask_ratio=0.2, reflect_max_ratio=0.25)
        generate = AsyncMock(return_value="<observations>\n" + "я" * 25 + "\n</observations>")
        monkeypatch.setattr(c, "_generate", generate)
        assert await c._run_reflector("я" * 100) == "я" * 25  # 40 → 10
        generate.assert_awaited_once()
        assert "at or below 8 tokens" in generate.await_args.args[2]

    @pytest.mark.parametrize("ask, limit", [(0, 0.5), (0.6, 0.5), (0.3, 1.1)])
    def test_invalid_reflector_ratios(self, ask, limit):
        with pytest.raises(ValueError, match="reflect_ask_ratio"):
            LogCompressor(model_name="test", reflect_ask_ratio=ask, reflect_max_ratio=limit)

    @pytest.mark.asyncio
    async def test_reflector_escalates_compression_level(self, tmp_path, monkeypatch):
        c = self._make_compressor(tmp_path, reflect_after=1)
        big_obs = "* 🔴 (10:00) " + "x" * 400
        obs_response = f"<observations>\n{big_obs}\n</observations>"

        call_count = 0
        async def side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            return {"role": "assistant", "content": obs_response}

        fake = self._mock_llm(c, "", monkeypatch)
        fake.llm = AsyncMock(side_effect=side_effect)
        await wait_for_observation(c._consolidate(make_turns(4, chars=200)))

        # 1 observer + 5 reflector (уровни 0→1→2→3→4)
        assert call_count == 6


# ═══════════════════════════════════════════════════════════════════════════════
# Integration — реальный LLM (OpenAI-совместимый и Claude)
# ═══════════════════════════════════════════════════════════════════════════════

# Реалистичный диалог с конкретными фактами — observer должен их извлечь.
_REAL_DIALOG = [
    {"role": "user", "content": "Привет! Меня зовут Иван, я работаю backend-разработчиком в Авито."},
    {"role": "assistant", "content": "Привет, Иван! Чем могу помочь по backend-разработке?"},
    {"role": "user", "content": "Я пишу на Go уже 5 лет, сейчас разбираюсь с Kafka."},
    {"role": "assistant", "content": "Отличный стек. С Kafka бывает много нюансов — что именно изучаешь?"},
    {"role": "user", "content": "Хочу понять как настроить exactly-once семантику для критичных платежей."},
    {"role": "assistant", "content": "Для exactly-once в Kafka нужен идемпотентный producer + transactional API. Ключевые настройки: enable.idempotence=true, transactional.id, isolation.level=read_committed на consumer."},
    {"role": "user", "content": "Понял, спасибо. А ещё у меня есть pet-project на Rust — пишу свой движок для key-value хранилища."},
    {"role": "assistant", "content": "Круто! Rust для системного программирования — отличный выбор. Какие алгоритмы используешь для индексации?"},
    {"role": "user", "content": "Пока думаю между LSM-tree и B+tree. Тяну в сторону LSM из-за write-heavy нагрузки."},
    {"role": "assistant", "content": "LSM хорошо подходит для write-heavy. Посмотри на RocksDB — там много идей. Но bloom filters обязательно добавь, иначе чтение будет страдать."},
]


@pytest.mark.integration
class TestLogCompressorIntegrationOpenAI:
    """Прогоняем реальную консолидацию через OpenAI-совместимый бекенд (Gemini Flash)."""

    @pytest.mark.asyncio
    async def test_consolidate_real_dialog(self, tmp_path):
        api_key = os.environ.get("LLM_KEY")
        if not api_key:
            pytest.skip("LLM_KEY не задан")
        base_url = os.environ.get("LLM_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
        model = os.environ.get("LLM_MODEL", "gemini-3-flash-preview")

        c = LogCompressor(
            model_name=model,
            api_key=api_key,
            base_url=base_url,
            backend="openai",
            recent_tokens=50,
            min_recent_turns=2,
            compress_after_tokens=1,
            reflect_after_tokens=999_999,
        )
        c.register(make_agent(tmp_path))

        await wait_for_observation(c._consolidate(list(_REAL_DIALOG)))

        log = c._read_log()
        assert log, "LOG.md пустой"

        keywords = ["иван", "ivan", "go", "kafka", "rust", "lsm", "авито", "avito"]
        assert any(k in log.lower() for k in keywords), \
            f"LOG.md не содержит ни одного ключевого слова из {keywords}: {log[:300]}"


@pytest.mark.integration
class TestLogCompressorIntegrationClaude:
    """Прогоняем реальную консолидацию через Claude-бекенд (sonnet) в bare-режиме."""

    @pytest.mark.asyncio
    async def test_consolidate_real_dialog_via_claude(self, tmp_path):
        model = os.environ.get("CLAUDE_MODEL", "sonnet")

        c = LogCompressor(
            model_name=model,
            backend="claude",
            recent_tokens=50,
            min_recent_turns=2,
            compress_after_tokens=1,
            reflect_after_tokens=999_999,
        )
        c.register(make_agent(tmp_path))

        # _generate сам закрывает свои эфемерные суб-агенты в finally.
        await wait_for_observation(c._consolidate(list(_REAL_DIALOG)))

        log = c._read_log()
        assert log, "LOG.md пустой"

        keywords = ["иван", "ivan", "go", "kafka", "rust", "lsm", "авито", "avito"]
        assert any(k in log.lower() for k in keywords), \
            f"LOG.md не содержит ни одного ключевого слова из {keywords}: {log[:300]}"

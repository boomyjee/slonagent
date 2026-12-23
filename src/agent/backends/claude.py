"""ClaudeAgent — Agent с llm() через claude_agent_sdk.ClaudeSDKClient.

Вместо OpenAI-совместимого chat.completions использует Claude Code CLI
как backend. Каждый content_block ответа пишется в self.memory отдельным
turn'ом (как клод хранит в своей сессионной jsonl).
"""
import asyncio
import base64
import difflib
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from importlib.metadata import version

from packaging.requirements import Requirement
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    ResultMessage,
    SdkMcpTool,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
)

from src.agent.skill import Skill, bypass
from src.agent.backends.base import BaseBackend
from src.memory.memory import image_size

log = logging.getLogger(__name__)


def _require_sdk_from_requirements():
    """Версия SDK = версия бандленного CLI, а от неё зависит, какие модели
    пускает сервер и что CLI подмешивает в запросы. Старый SDK после git pull
    без pip install — падаем сразу, а не посреди хода."""
    path = os.path.join(os.path.dirname(__file__), "..", "..", "..", "requirements.txt")
    with open(path, encoding="utf-8") as f:
        required = next(Requirement(line) for line in f if line.startswith("claude-agent-sdk"))
    installed = version("claude-agent-sdk")
    if not required.specifier.contains(installed, prereleases=True):
        raise RuntimeError(
            f"claude-agent-sdk {installed} не подходит под requirements.txt ({required}). "
            f"Обнови: .venv\\Scripts\\pip install -r requirements.txt"
        )


_require_sdk_from_requirements()

# Служебные строки jsonl, как их обрабатывает сам Claude Code при сжатии (таблица
# типов в бандленном claude.exe): boundary-cleared стираются на границе сжатия, у
# last-wins значима только последняя запись. Его сжатие мы блокируем (PreCompact),
# поэтому при своей обрезке поступаем так же, иначе файл растёт бесконечно.
_CLEARED_AT_BOUNDARY = {
    "progress", "file-history-snapshot", "file-history-delta", "last-prompt", "continued-in",
    "resume-head-vouch", "api-request-shape", "api-request-blob", "api-request",
}
_LAST_WINS = {
    "derived-from", "summary", "custom-title", "ended-by-model", "ai-title", "tag", "relocated",
    "agent-name", "agent-color", "agent-setting", "pr-link", "artifact-autoreact-ledger",
    "bridge-session", "history-suppression", "attribution-snapshot", "mode", "permission-mode",
    "isolation-latch", "session-owner", "dev-mods", "atis-latch", "tools-used", "worktree-state",
    "cost-state", "queue-operation", "observer-ref",
}


# Базовый stream_id для transport.send_message — миллисекунды от запуска
# процесса: после рестарта новые id строго больше старых (web-UI хранит
# сообщения прошлой сессии под их stream_id, старт с 0 редактировал бы их).
# id(event) не годится: CPython переиспользует адреса освобождённых объектов,
# два блока одного ответа могут получить одинаковый id и склеиться в UI.
_STREAM_ID_BASE: int = int(time.time() * 1000)
_stream_id_counter: int = 0


def _next_stream_id() -> int:
    global _stream_id_counter
    _stream_id_counter += 1
    return _STREAM_ID_BASE + _stream_id_counter


class SessionDiverged(RuntimeError):
    """Сессия Claude не совпадает с памятью — отвечать из неё нельзя, нужен /repair."""

    def __init__(self, reason: str):
        super().__init__(f"Сессия Claude разошлась с памятью: {reason}. Починить — /repair")


class ClaudeAgentSkill(Skill):
    @bypass("repair", "Если сессия Claude разошлась с памятью — начать её заново и очистить текущую память треда",
            standalone=True)
    async def repair_command(self, args: str) -> str:
        backend = self.agent.backend_impl
        if backend.answering:  # посреди ответа ходов этого ответа ещё нет в памяти — сверять не с чем
            return "Сейчас идёт ответ — сначала /stop."
        if await backend.repair():
            return "🔧 Сессия Claude начата заново, текущая память треда очищена."
        return "Сессия Claude совпадает с памятью — чинить нечего."


class ClaudeBackend(BaseBackend):
    def __init__(self, agent, sdk_options: dict | None = None):
        """sdk_options — словарь, который переопределяет/добавляет ключи
        ClaudeAgentOptions перед запросом. По умолчанию backend голый — без
        claude_code preset, без user settings, без встроенных тулов. Для режима
        Claude Code передавай:
            sdk_options={
                'system_prompt': {'type': 'preset', 'preset': 'claude_code'},
                'setting_sources': ['user'],
                ...
            }
        """
        super().__init__(agent)
        self._sdk_options = sdk_options or {}
        skill = ClaudeAgentSkill()
        skill.register(agent)
        agent.skills.insert(0, skill)
        # cwd живёт под memory_dir (там же claude-сессии и LOG.md). Для
        # эфемерного агента (memory_dir пустой) явно берём process cwd —
        # это то же что claude CLI использовал бы по умолчанию, но раз
        # явно — helper'у не нужен fallback и __del__ корректно находит
        # session jsonl.
        if agent.memory.memory_dir:
            self._cwd = os.path.join(agent.memory.memory_dir, "workspace")
            os.makedirs(self._cwd, exist_ok=True)
        else:
            self._cwd = os.getcwd()
        self._client: ClaudeSDKClient | None = None
        self._client_append: str | None = None  # текст системки в живом клиенте
        self._client_skills_fp: str | None = None  # fingerprint скилов в живом клиенте
        self._mcp_server = None  # построится лениво из agent.skills
        self._client_cost_usd = 0.0  # total_cost_usd последнего ResultMessage живого клиента
        # Эфемерный агент: session_id живёт в памяти инстанса, на диск ничего не пишем.
        self._memory_state: dict = {}
        self._last_sent: str | None = None  # _timestamp последнего отправленного Claude хода пользователя
        self.answering = False  # идёт ответ Claude: llm() читает поток

    def __del__(self):
        # Эфемерный агент (memory_dir пуст) — на shutdown'е чистим за собой
        # session jsonl в ~/.claude/projects/<cwd>/, чтоб не накапливалось
        # между запусками. Persistent main-агент имеет state_file и сюда не
        # попадает; его сессия живёт через рестарты.
        try:
            if self._state_file is None and self._memory_state.get("session_id"):
                jsonl = self._claude_session_jsonl(self._memory_state["session_id"])
                if jsonl:
                    os.remove(jsonl)
                    log.info("[claude_agent] cleaned up ephemeral session %s", jsonl)
        except Exception:
            pass  # __del__ не должен бросать

    def _skills_fingerprint(self) -> str:
        """Хеш набора тулов всех скиллов (name+description+schema). Используется
        чтобы пересобрать MCP-сервер и переподнять клиент когда скилы поменялись —
        агент мог добавить новый скилл, переключился режим и т.п."""
        items = []
        for skill in self.agent.skills:
            for decl in skill.get_tools():
                fn = decl["function"]
                items.append((
                    fn["name"],
                    fn.get("description", ""),
                    json.dumps(fn.get("parameters") or {}, sort_keys=True),
                ))
        items.sort()
        return hashlib.sha256(repr(items).encode()).hexdigest()

    def _build_mcp_server(self):
        """Оборачивает тулы своих скиллов в SDK MCP-сервер. Клод увидит как mcp__slon__*."""
        sdk_tools: list[SdkMcpTool] = []
        for skill in self.agent.skills:
            for decl in skill.get_tools():
                fn = decl["function"]
                name = fn["name"]
                schema = fn.get("parameters") or {"type": "object", "properties": {}}

                async def handler(args, _name=name):
                    fake_turn = {
                        "tool_calls": [{
                            "id": f"mcp_{_name}",
                            "function": {
                                "name": _name,
                                "arguments": json.dumps(args, ensure_ascii=False),
                            },
                        }],
                    }
                    # Тул живёт в своей таске под shield. На interrupt() SDK глушит
                    # хендлер anyio cancel scope'ом: отменяет его повторно, пока тот
                    # не выйдет из скоупа, а asyncio каждый такой cancel пробрасывает
                    # в await'нутую таску. Без shield cleanup скилла в `except
                    # CancelledError` (добить процесс в контейнере и т.п.) режется на
                    # первом же await. Контракт скиллов — один нативный cancel.
                    task = asyncio.create_task(
                        self.agent.dispatch_tool_calls(fake_turn, emit_transport_events=False)
                    )
                    try:
                        tool_turns = await asyncio.shield(task)
                    except asyncio.CancelledError:
                        task.cancel()
                        raise
                    blocks = []
                    for t in tool_turns:
                        c = t.get("content")
                        if isinstance(c, str):
                            blocks.append({"type": "text", "text": c})
                        elif isinstance(c, list):
                            for p in c:
                                if not isinstance(p, dict): continue
                                if p.get("type") == "text":
                                    blocks.append({"type": "text", "text": p.get("text", "")})
                                elif p.get("type") == "image_url":
                                    url = (p.get("image_url") or {}).get("url", "")
                                    if url.startswith("data:") and "," in url:
                                        head, b64 = url.split(",", 1)
                                        mime = head.removeprefix("data:").split(";", 1)[0] or "image/jpeg"
                                        blocks.append({"type": "image", "data": b64, "mimeType": mime})
                    return {"content": blocks}

                sdk_tools.append(SdkMcpTool(
                    name=name,
                    description=fn.get("description", ""),
                    input_schema=schema,
                    handler=handler,
                ))
        if not sdk_tools:
            return None
        return create_sdk_mcp_server("slon", "1.0.0", sdk_tools)

    def _turn_cost(self, message: ResultMessage) -> str:
        """Стоимость этого хода. total_cost_usd (и model_usage) в ResultMessage —
        нарастающий итог за процесс CLI, не за ход: берём разницу с прошлым итогом
        живого клиента. Счётчик обнуляется вместе с клиентом."""
        if message.total_cost_usd is None:
            return "n/a"
        turn = message.total_cost_usd - self._client_cost_usd
        self._client_cost_usd = message.total_cost_usd
        return f"${turn:.4f}"

    def _claude_session_jsonl(self, session_id: str) -> str | None:
        # claude CLI sanitizes cwd by replacing non-alphanumerics with dashes,
        # uses that as project dir under ~/.claude/projects/.
        sanitized = re.sub(r'[^a-zA-Z0-9]', '-', self._cwd)
        path = os.path.join(os.path.expanduser("~"), ".claude", "projects", sanitized, f"{session_id}.jsonl")
        return path if os.path.isfile(path) else None

    @staticmethod
    def _canon_order(uuids: list[str], result_uuids: set[str]) -> list[str]:
        """Канонизирует порядок: внутри каждого максимального подряд идущего прогона
        tool_result'ов UUID-ы сортируются. Порядок параллельных tool_result'ов не
        определён (claude отдаёт и флашит их в файл в произвольном порядке), поэтому
        обе стороны приводим к одному виду — иначе строгое сравнение даёт ложный
        desync. Не-результаты (tool_use, текст, user-сообщения) остаются на месте:
        их перестановка — реальный рассинхрон."""
        out: list[str] = []
        run: list[str] = []
        for u in uuids:
            if u in result_uuids:
                run.append(u)
            else:
                out.extend(sorted(run)); run.clear()
                out.append(u)
        out.extend(sorted(run))
        return out

    async def _sync_claude_session(self, session_id: str) -> int:
        """Сверяет сессию Claude с памятью и вырезает из сессии то, что слон уже сжал.
        Возвращает число вырезанных строк.

        Память = CURRENT + NEW (ходы пользователя, ещё не отправленные Claude), сессия Claude =
        COMPRESSED + CURRENT. Сравниваем то, что произвёл Claude, — ответы и результаты тулов:
        у них в памяти UUID записей сессии. Ходы пользователя создаёт слон, их не сравниваем.
        Не совпало — ошибка: отвечать с разошедшейся сессией нельзя.
        """
        # Из памяти — ответы и результаты тулов.
        turns, stubbed = [], set()
        for t in self.agent.memory._turns:
            if t.get("role") == "user":
                continue
            if t.get("role") == "tool" and not t.get("_uuid"):
                stubbed.add(t.get("tool_call_id"))  # заглушка: вызов закрыл слон, когда ответ оборвался
                continue
            if not t.get("_uuid"):
                raise SessionDiverged("в памяти ответы, которых Claude не давал")
            turns.append(t)
        ours = [t["_uuid"] for t in turns]
        results = {t["_uuid"] for t in turns if t.get("role") == "tool"}

        jsonl_path = self._claude_session_jsonl(session_id)
        lines = []
        if jsonl_path:
            with open(jsonl_path, encoding="utf-8") as f:
                lines = f.readlines()
        entries = []
        for line in lines:
            try: entries.append(json.loads(line))
            except json.JSONDecodeError: entries.append({})

        # Из сессии — тоже ответы и результаты тулов. Остальное (запросы пользователя, размышления,
        # отметки /stop, вложения, ошибки API, субагенты) в память по устройству не попадает.
        theirs = []  # (номер строки, uuid)
        for i, entry in enumerate(entries):
            if entry.get("type") not in ("user", "assistant") or not entry.get("uuid") \
                    or entry.get("isSidechain") or entry.get("isMeta"):
                continue
            content = (entry.get("message") or {}).get("content")
            blocks = content if isinstance(content, list) else []
            if entry["type"] == "assistant" and all(b.get("type") in ("thinking", "redacted_thinking") for b in blocks):
                continue
            # «No response requested.» Claude Code сам дописывает в сессию после /stop, слону он не приходит.
            # Тексты ошибок API тоже synthetic, но в памяти есть, поэтому пропускаем только неизвестные.
            if entry["message"].get("model") == "<synthetic>" and entry["uuid"] not in ours:
                continue
            if entry["type"] == "user":
                # Результат вызова, который слон закрыл заглушкой, в памяти — заглушка без UUID.
                if not any(b.get("type") == "tool_result" and b.get("tool_use_id") not in stubbed for b in blocks):
                    continue
                results.add(entry["uuid"])
            theirs.append((i, entry["uuid"]))

        start = len(theirs) - len(ours)  # с этой записи в сессии начинается CURRENT
        if start < 0:
            raise SessionDiverged("в памяти ответов больше, чем в сессии")
        if not ours and theirs:
            raise SessionDiverged("в памяти нет ни одного ответа Claude, а в сессии есть")
        if self._canon_order([u for _, u in theirs[start:]], results) != self._canon_order(ours, results):
            raise SessionDiverged("ответы в памяти не совпадают с концом сессии")
        if start == 0:
            return 0

        # COMPRESSED — до последнего ответа или результата тула перед CURRENT; запрос пользователя,
        # с которого начинается CURRENT, остаётся. Служебные строки без UUID режем по правилам сжатия
        # самого Claude Code (см. _CLEARED_AT_BOUNDARY и _LAST_WINS), незнакомые оставляем.
        cut = theirs[start - 1][0] + 1
        last_of_type = {e.get("type"): i for i, e in enumerate(entries)}
        kept = []
        for i, (line, entry) in enumerate(zip(lines, entries)):
            kind = entry.get("type")
            if i < cut and (entry.get("uuid") or kind in _CLEARED_AT_BOUNDARY
                            or kind in _LAST_WINS and last_of_type[kind] > i):
                continue
            kept.append(line)
        with open(jsonl_path, "w", encoding="utf-8") as f:
            f.writelines(kept)
        log.info("[claude_agent] sync: pruned %d → %d lines from %s", len(lines), len(kept), session_id)
        return len(lines) - len(kept)

    @property
    def _state_file(self) -> str | None:
        if not self.agent.memory.memory_dir:
            return None
        tid = self.agent.thread_id
        fname = f"CLAUDE_{tid}.json" if tid else "CLAUDE.json"
        return os.path.join(self.agent.memory.memory_dir, fname)

    def _load_state(self) -> dict:
        if self._state_file is None:
            return dict(self._memory_state)
        try:
            with open(self._state_file) as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_state(self, state: dict):
        if self._state_file is None:
            self._memory_state = dict(state)
            return
        with open(self._state_file, "w") as f:
            json.dump(state, f)

    @staticmethod
    async def _build_user_query(pending: list):
        """Собирает pending user-турны (OpenAI-формат памяти) в один структурированный
        SDK-сообщение в Anthropic-формате и отдаёт async-итератором — claude SDK
        принимает только str или AsyncIterable[dict]. Поддерживает text +
        image_url (`data:<media>;base64,...`)."""
        blocks: list[dict] = []
        for t in pending:
            content = t.get("content")
            if isinstance(content, str):
                if content:
                    blocks.append({"type": "text", "text": content})
                continue
            for b in content or ():
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text"):
                    blocks.append({"type": "text", "text": b["text"]})
                elif b.get("type") == "image_url":
                    url = (b.get("image_url") or {}).get("url", "")
                    if url.startswith("data:") and "," in url:
                        head, data = url.split(",", 1)
                        media_type = head[5:].split(";")[0] or "image/png"
                        blocks.append({"type": "image", "source": {
                            "type": "base64", "media_type": media_type, "data": data,
                        }})
        yield {
            "type": "user",
            "message": {"role": "user", "content": blocks},
            "parent_tool_use_id": None,
        }

    async def repair(self) -> bool:
        """Если сессия Claude разошлась с памятью — следующий запрос начнёт новую, а текущая память
        треда очищается. Возвращает, понадобилось ли."""
        await self.agent.memory.get_contents()  # сверяем сжатую память, как перед запросом
        try:
            await self._sync_claude_session(self._load_state().get("session_id", ""))
            return False
        except SessionDiverged:
            pass
        await self.close()
        self._save_state({})
        self._last_sent = None
        self.agent.memory.clear()
        return True

    async def close(self):
        # SDK на disconnect утекает CancelledError из своего anyio cancel_scope —
        # поглощаем локально.
        if self._client:
            with suppress(Exception, asyncio.CancelledError):
                await self._client.disconnect()
            self._client = None
            self._client_append = None

    async def llm(self, tool_choice: str = None, parallel_tool_calls: bool = None,
                  temperature: float = 1.0, max_tokens: int | None = None,
                  system_prompt: str | None = None):
        """Запускает claude (resume или fresh) с текущим OM_turn + skill-context'ами
        как append-system-prompt. Стримит ответ, на каждый content_block пишет turn
        в self.agent.memory с _uuid из claude jsonl. Возвращает финальный turn."""
        agent = self.agent
        user_text = agent.memory.last_user_query()

        state = self._load_state()
        session_id = state.get("session_id") or str(uuid.uuid4())

        # Сначала сжатие памяти: сверяем с Claude то, что реально уйдёт в этот запрос.
        # Сжатое слоном вычищаем и из сессии Claude: запрос к модели он собирает из своей
        # сессии и иначе слал бы всю историю, пока не упрётся в лимит контекста.
        contents = await agent.memory.get_contents()
        pruned = await self._sync_claude_session(session_id)
        if pruned:
            if self._client:
                with suppress(Exception, asyncio.CancelledError):
                    await self._client.disconnect()
                self._client = None
                self._client_append = None
            await agent.transport.send_memory_info(
                f"Синхронизировал claude-сессию: вычистил {pruned} старых записей",
            )

        append_text = await self._build_system_prompt(user_text, system_prompt, notify=False)

        skills_fp = self._skills_fingerprint()

        # Переподнимаем клиент если системка ИЛИ набор тулов изменились — claude
        # читает --append-system-prompt-file и mcp_servers только при старте процесса.
        prompt_changed = self._client and self._client_append != append_text
        skills_changed = self._client and self._client_skills_fp != skills_fp
        if prompt_changed or skills_changed:
            reason = "system prompt" if prompt_changed else "skills set"
            log.info("[claude_agent] %s changed, recreating client", reason)
            if prompt_changed:
                # Новый процесс = новая системка = кэш промпта сгорает сразу после
                # схем тулов, вся история переписывается (~$20/M). Diff показывает,
                # чей get_context_prompt поменял текст между ходами.
                diff = difflib.unified_diff(
                    (self._client_append or "").splitlines(), append_text.splitlines(),
                    "old", "new", lineterm="", n=1,
                )
                log.info("[claude_agent] append diff:\n%s", "\n".join(list(diff)[:60]))
            with suppress(Exception, asyncio.CancelledError):
                await self._client.disconnect()
            self._client = None
            self._client_append = None
            self._client_skills_fp = None
            if skills_changed:
                self._mcp_server = None  # пересобрать на новых тулах

        if self._client is None:
            extra_args = {}
            if append_text:
                # Временный файл — claude читает его только при старте процесса,
                # после connect() он не нужен. Не зависит от agent.memory.memory_dir,
                # поэтому работает и для эфемерных агентов.
                fd, append_path = tempfile.mkstemp(suffix=".md", prefix="claude_append_")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(append_text)
                extra_args["append-system-prompt-file"] = append_path

            def _on_stderr(line: str):
                line = line.rstrip()
                if line:
                    log.warning("[claude_agent:stderr] %s", line)

            if self._mcp_server is None:
                self._mcp_server = self._build_mcp_server()

            # Дефолт — голый клод (без claude_code preset, setting_sources,
            # встроенных тулов). claude_code mode добавляет всё это через
            # sdk_options в ClaudeCodeSkill.
            options_kwargs = {
                "permission_mode": "bypassPermissions",
                "cwd": self._cwd,
                "model": agent.model_name,
                "include_partial_messages": True,
                "system_prompt": None,
                "setting_sources": [],
                "settings": '{"attribution":{"commit":""}}',
                "tools": [],
                "max_turns": agent.max_iterations,
                "thinking": {"type": "adaptive", "display": "summarized"},
                "extra_args": extra_args,
                "mcp_servers": {"slon": self._mcp_server} if self._mcp_server else {},
                "stderr": _on_stderr,
                # SDK дефолт 1MB. С include_partial_messages клод эхает в stdout
                # накопленный контент (включая base64 картинок из tool-result'ов)
                # — на ~700KB изображении одна partial-строка переваливает 1MB.
                "max_buffer_size": 10 * 1024 * 1024,
            }
            options_kwargs.update(self._sdk_options)

            # Гасим non-essential traffic клода (генерация заголовка треда — лишний
            # haiku-вызов на каждый ход, плюс телеметрия/автоапдейт): headless-агенту
            # это не нужно.
            # Отключаем фоновые задачи: CLI сам уводит долгие Bash-команды в фон
            # (backgroundTaskId), а их завершение не доходит до slonagent-лупа (llm()
            # выходит на ResultMessage и стрим в простое не слушается), плюс процесс
            # гибнет при пересоздании клиента. Долгое — синхронно или через
            # sandbox_exec(background=true) в контейнере.
            # AUTO_MEMORY: у слона своя память (LOG.md/facts.db). Клодовская auto-memory
            # (~/.claude/projects/<cwd>/memory/MEMORY.md) иначе течёт в эфемерных
            # экстракт-агентов и порождает конфабуляции (несуществующий kling_audio.py).
            # TOOL_SEARCH: по умолчанию CLI прячет схемы встроенных тулов и заставляет
            # модель сначала звать ToolSearch — лишний ход на каждый первый вызов.
            # Отдаём набор целиком. На MCP-тулы (наши скиллы) отложенность не
            # распространяется, так что голому режиму это ни жарко ни холодно.
            # DISABLE_ATTACHMENTS: CLI подмешивает в user-сообщения свои
            # <system-reminder> — счётчик <total_tokens>, «First privately list what
            # you need next…» и т.п. Это подсказки для Claude Code, не для слона.
            # Блок с userEmail/currentDate этим не гасится (в CLI он безусловный);
            # дату слон и так штампует в каждое сообщение сам.
            # CLAUDEAI_MCP_SERVERS: CLI в фоне подгружает коннекторы из аккаунта
            # claude.ai (Docs и т.п.) — со второго запроса их тулы уходят модели
            # рядом с нашими, а с bypassPermissions она могла бы их вызывать.
            # Мёржим после user-overrides, юзер может переопределить.
            options_kwargs["env"] = {
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
                "ENABLE_TOOL_SEARCH": "false",
                "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
                **options_kwargs.get("env", {}),
            }

            # Слон управляет компрессией через LogCompressor — клодовский autocompact
            # писал бы свой dumb-summary поверх нашего OM. Блокируем после user overrides
            # и рядом с возможными user-хуками.
            async def block_compact(*_): return {"decision": "block", "systemMessage": "Compaction handled by slon"}

            existing_hooks = options_kwargs.get("hooks") or {}
            options_kwargs["hooks"] = {
                **existing_hooks,
                "PreCompact": [*(existing_hooks.get("PreCompact") or []), HookMatcher(hooks=[block_compact])],
            }

            async def _connect(use_resume: bool):
                opts = dict(options_kwargs)
                opts["resume" if use_resume else "session_id"] = session_id
                log.info(
                    "[claude_agent] %s claude (session=%s)",
                    "resuming" if use_resume else "spawning fresh", session_id,
                )
                self._client = ClaudeSDKClient(options=ClaudeAgentOptions(**opts))
                try:
                    await self._client.connect()
                except Exception:
                    # Неудачный connect не должен оставлять полуживой клиент.
                    self._client = None
                    raise
                self._client_cost_usd = 0.0
                if use_resume and (jsonl_path := self._claude_session_jsonl(session_id)):
                    with open(jsonl_path, encoding="utf-8") as f:
                        for line in f:
                            if '"type":"cost-state"' in line:
                                self._client_cost_usd = json.loads(line)["totalCostUSD"]

            try:
                try:
                    await _connect(use_resume=bool(state.get("created")))
                except Exception:
                    await _connect(use_resume=not state.get("created"))
            finally:
                if append_text:
                    with suppress(OSError):
                        os.remove(append_path)

            self._client_append = append_text
            self._client_skills_fp = skills_fp
            self._save_state({"session_id": session_id, "created": True})
        else:
            log.info("[claude_agent] reusing live claude")

        pending = []
        for t in reversed(contents):
            # Ответа на отправленный ход могло не быть (/stop до первого слова) — его Claude уже получил.
            if not isinstance(t, dict) or t.get("role") != "user" or \
                    self._last_sent and t.get("_timestamp", "") <= self._last_sent: break
            pending.insert(0, t)

        if not pending:
            raise RuntimeError("ClaudeBackend.llm(): нет user-турнов в хвосте памяти — нечего слать")

        log.info("[claude_agent] query: %r (%d pending turns)", user_text[:80], len(pending))
        await self._client.query(self._build_user_query(self.agent.strip_contents_private(pending)), session_id=session_id)
        self._last_sent = pending[-1].get("_timestamp")
        self.answering = True

        injected = []  # ходы пользователя, отправленные Claude посреди ответа; встают перед его следующим ответом

        async def messages():
            """Сообщения ответа Claude. Пока ждём очередное, задача отправляет ему дописанное
            пользователем: Claude вставит его в этот ход или сразу после ResultMessage (в пробе — в ту
            же миллисекунду) начнёт с ним новый. Поэтому, если что-то ушло, после ResultMessage ждём
            новый ход секунду."""
            sent = False  # во время ответа отправили Claude дописанное — он может начать с ним новый ход
            sending = asyncio.Lock()  # свободен, только пока ждём Claude, — тогда задача может отправлять

            async def send_incoming():
                nonlocal sent
                while True:
                    await asyncio.sleep(0.3)
                    async with sending:
                        content_parts, user_message_id, _ = await agent.next_message(wait_for_message=False)
                        if content_parts:
                            turn = {"role": "user", "content": content_parts, "_user_message_id": user_message_id,
                                    "_timestamp": datetime.now(timezone.utc).isoformat()}
                            injected.append(turn)
                            sent = True
                            self._last_sent = turn["_timestamp"]
                            await self._client.query(self._build_user_query(agent.strip_contents_private([turn])),
                                                     session_id=session_id)

            await sending.acquire()
            sender = asyncio.create_task(send_incoming())
            stream = self._client.receive_messages()
            try:
                while True:
                    sending.release()  # пока ждём Claude — задача может отправлять
                    try:
                        message = await anext(stream)
                    finally:
                        await sending.acquire()  # если задача сейчас отправляет — дожидаемся
                    yield message
                    if isinstance(message, ResultMessage):
                        if not sent:
                            return
                        sent = False
                        # Входящие тут не смотрим — замок у нас. Новый ход с дописанным Claude начинает
                        # сразу (в пробе — в ту же миллисекунду): не начал за секунду — считаем, что не будет.
                        try:
                            yield await asyncio.wait_for(anext(stream), timeout=1.0)
                        except TimeoutError:
                            return
            finally:
                sender.cancel()  # замок у нас — задача не посреди отправки

        # Стримим. StreamEvent → UI. AssistantMessage / UserMessage — собираем
        # turn'ы в list. agent.loop запишет всё в memory и решит по tool_calls
        # последнего turn'а нужен ли внешний tool-dispatch (нам не нужен — клод
        # отрабатывает тулы сам через MCP).
        text_buf = ""
        text_stream_id = None
        thinking_buf = ""
        thinking_stream_id = None
        tool_use_names: dict[str, str] = {}
        turn_models: list[str] = []  # модели основного потока в этом ходе, по порядку
        block_type = None
        turns: list[dict] = []
        # Первый ход из текущего message (ответ Messages API: message_start … message_delta). Его блоки
        # у нас — отдельные ходы, мысли message стоят перед первым, а их размер приходит в message_delta.
        message_first_turn = None

        try:
            async for message in messages():
                if isinstance(message, StreamEvent):
                    event = message.event
                    etype = event.get("type", "")
                    if etype == "content_block_start":
                        block_type = event.get("content_block", {}).get("type")
                        if block_type == "text":
                            text_buf = ""
                            text_stream_id = _next_stream_id()
                        elif block_type == "thinking":
                            thinking_buf = ""
                            thinking_stream_id = _next_stream_id()
                    elif etype == "content_block_delta":
                        delta = event.get("delta", {})
                        dtype = delta.get("type")
                        if dtype == "text_delta":
                            text_buf += delta.get("text", "")
                            await agent.transport.send_message(text_buf, stream_id=text_stream_id, final=False)
                        elif dtype == "thinking_delta":
                            chunk = delta.get("thinking", "")
                            if chunk:
                                thinking_buf += chunk
                                await agent.transport.send_thinking(thinking_buf, stream_id=thinking_stream_id)
                    elif etype == "content_block_stop":
                        if block_type == "text":
                            await agent.transport.send_message(text_buf, stream_id=text_stream_id, final=True)
                            text_stream_id = None
                        elif block_type == "thinking":
                            if thinking_buf:
                                await agent.transport.send_thinking(thinking_buf, stream_id=thinking_stream_id, final=True)
                            thinking_stream_id = None
                        block_type = None
                    elif etype == "message_start":
                        message_first_turn = None
                    elif etype == "message_delta" and message.parent_tool_use_id is None:
                        thinking = ((event.get("usage") or {}).get("output_tokens_details") or {}).get("thinking_tokens")
                        if thinking and message_first_turn:
                            message_first_turn["_thinking_usage"] = thinking

                elif isinstance(message, AssistantMessage):
                    # Сообщения с parent_tool_use_id — изнутри встроенного Agent-тула
                    # (subagent). Их в parent's turns не пишем (иначе память засоряется
                    # действиями, которые делал не сам родитель), но в transport шлём
                    # — для UI. У субагента StreamEvent'ов нет, текст приходит цельным
                    # TextBlock'ом, так что send_message делаем здесь.
                    is_sub = message.parent_tool_use_id is not None
                    if not is_sub:  # дописанное Claude видит перед этим ответом
                        turns += injected
                        injected.clear()
                    if not is_sub and message.model and message.model not in turn_models:
                        turn_models.append(message.model)
                    # Один AssistantMessage = один API-вызов. ResultMessage даёт только
                    # сумму за ход; по вызовам видно, где префикс переписался заново
                    # (cache_creation сопоставим с cache_read) вместо роста хвоста.
                    if message.usage:
                        u = message.usage
                        log.info("[claude_agent] api call%s: cache_read=%s cache_create=%s in=%s out=%s",
                                 " (sub)" if is_sub else "",
                                 u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens"),
                                 u.get("input_tokens"), u.get("output_tokens"))
                        # У субагента свой контекст и свой кэш — с нашим не сравниваем.
                        if not is_sub:
                            cache_read = u.get("cache_read_input_tokens") or 0
                            await self.report_cache(cache_read, cache_read + (u.get("cache_creation_input_tokens") or 0)
                                                    + (u.get("input_tokens") or 0))
                    for block in message.content:
                        if isinstance(block, TextBlock):
                            if is_sub:
                                await agent.transport.send_message(block.text)
                            else:
                                turns.append({
                                    "role": "assistant",
                                    "content": block.text,
                                    "_uuid": message.uuid,
                                })
                                message_first_turn = message_first_turn or turns[-1]
                        elif isinstance(block, ToolUseBlock):
                            # MCP-обёртки наших скиллов прилетают как mcp__slon__<name>,
                            # внутренний учёт ведём по короткому имени.
                            name = block.name.removeprefix("mcp__slon__")
                            await agent.transport.on_tool_call(name, block.input)
                            tool_use_names[block.id] = name
                            if not is_sub:
                                turns.append({
                                    "role": "assistant",
                                    "tool_calls": [{
                                        "id": block.id,
                                        "type": "function",
                                        "function": {
                                            "name": name,
                                            "arguments": json.dumps(block.input, ensure_ascii=False),
                                        },
                                    }],
                                    "_uuid": message.uuid,
                                })
                                message_first_turn = message_first_turn or turns[-1]
                        # ThinkingBlock — пропускаем

                elif isinstance(message, UserMessage):
                    is_sub = message.parent_tool_use_id is not None
                    for block in message.content:
                        if isinstance(block, ToolResultBlock):
                            raw = block.content or ""
                            if isinstance(raw, list):
                                result = "\n".join(b.get("text", "") for b in raw if isinstance(b, dict) and b.get("type") == "text")
                            else:
                                result = raw
                            await agent.transport.on_tool_result(tool_use_names.get(block.tool_use_id, block.tool_use_id), result)
                            if not is_sub:
                                turns.append({
                                    "role": "tool",
                                    "tool_call_id": block.tool_use_id,
                                    "name": tool_use_names.get(block.tool_use_id, block.tool_use_id),
                                    "content": result if isinstance(result, str) else json.dumps(result, ensure_ascii=False),
                                    "_uuid": message.uuid,
                                })
                                # Сами картинки в память не кладём, только их размеры — для подсчёта токенов.
                                images = [b["source"]["data"] for b in (raw if isinstance(raw, list) else [])
                                          if isinstance(b, dict) and b.get("type") == "image"
                                          and (b.get("source") or {}).get("type") == "base64"]
                                if images:
                                    turns[-1]["_image_sizes"] = [list(image_size(base64.b64decode(data))) for data in images]

                elif isinstance(message, SystemMessage):
                    # Fable рефузит кибербез/био-контент, Claude Code молча
                    # ретраит на fallback-модели (обычно opus). Без уведомления
                    # юзер не понимает, почему отвечает другая (дорогая) модель.
                    if message.subtype == "model_refusal_fallback":
                        orig = message.data.get("originalModel", agent.model_name)
                        fb = message.data.get("fallbackModel", "?")
                        log.warning("[claude_agent] %s refused (safety), fell back to %s", orig, fb)
                        await agent.transport.send_message(
                            f"⚠️ {orig} отказался отвечать (safety-фильтр) — Claude Code переключился на {fb}"
                        )

                elif isinstance(message, ResultMessage):
                    if message.is_error:
                        raise RuntimeError(message.result or f"claude {message.subtype}")
                    cost = self._turn_cost(message)
                    # Кто отвечал в этом ходе — по AssistantMessage.model основного
                    # потока. model_usage не годится: он нарастающий за процесс CLI
                    # (см. _turn_cost), и max по нему показывает модель, больше всех
                    # наговорившую за сессию. Смена модели посреди хода (fallback)
                    # видна как «a→b».
                    who = "→".join(m.removeprefix("claude-") for m in turn_models) or "?"
                    log.info("[claude_agent] done: %d turns, %s (session total $%.4f)",
                             message.num_turns, cost, self._client_cost_usd)
                    log.info("[claude_agent] model_usage (session total): %s", message.model_usage)
                    await agent.transport.send_message(
                        f"✅ Готово ({message.num_turns} turns, {who}, {cost})"
                    )
        except asyncio.CancelledError:
            asyncio.current_task().uncancel()
            # Активные MCP-хендлеры глушит сам SDK: на interrupt() CLI шлёт
            # notifications/cancelled, mcp отменяет их через cancel scope.
            # Нативный task.cancel() тут запрещён: anyio на CancelledError из
            # дочерней таски гасит всю task group MCP-сервера, и до конца сессии
            # все тулы отвечают "SDK MCP server 'slon' stopped".
            with suppress(Exception, asyncio.CancelledError):
                await self._client.interrupt()
            # SDK после interrupt оставляет финальный ResultMessage в своей очереди.
            # Не вычитаешь — он всплывёт в receive_response() следующего llm() и
            # терминирует новый запрос до того как тот получит ответ.
            cancelled_result: ResultMessage | None = None
            async def _drain():
                nonlocal cancelled_result
                async for _msg in self._client.receive_response():
                    if isinstance(_msg, ResultMessage):
                        cancelled_result = _msg
                    # Недописанный ответ Claude сохраняет в своей сессии — сохраняем и в память.
                    if isinstance(_msg, AssistantMessage) and _msg.parent_tool_use_id is None:
                        turns.extend({"role": "assistant", "content": b.text, "_uuid": _msg.uuid}
                                     for b in _msg.content if isinstance(b, TextBlock))
            with suppress(Exception, asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(_drain(), timeout=10.0)
            if cancelled_result is not None:
                cost = self._turn_cost(cancelled_result)
                await agent.transport.send_message(
                    f"⚠️ Прервано ({cancelled_result.num_turns} turns, {cost})",
                )
            self._close_dangling_calls(turns)
        except Exception as e:
            # Что Claude успел сделать до ошибки, уже в его сессии: как и при /stop, возвращаем эти
            # ходы, а не бросаем — иначе их нет в памяти и синхронизация увидит сессию, ушедшую вперёд.
            log.warning("[claude_agent] ошибка посреди ответа: %s", e, exc_info=True)
            self._close_dangling_calls(turns)
            await agent.transport.send_message(f"⚠️ Ошибка: {e}")
        finally:
            self.answering = False

        return turns + injected

    @staticmethod
    def _close_dangling_calls(turns: list):
        """Вызовы тулов без результата закрываем заглушкой — иначе turns несбалансированы:
        assistant.tool_calls без role=tool ломает компрессию и openai-style вызовы."""
        seen = {t.get("tool_call_id") for t in turns if t.get("role") == "tool"}
        for t in list(turns):
            for tc in t.get("tool_calls") or ():
                if tc["id"] not in seen:
                    turns.append({"role": "tool", "tool_call_id": tc["id"], "name": tc["function"]["name"],
                                  "content": "[прервано]"})
                    seen.add(tc["id"])

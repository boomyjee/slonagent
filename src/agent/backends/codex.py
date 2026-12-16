"""CodexBackend — модели OpenAI по подписке ChatGPT, напрямую через Responses API.

Ходим на тот же адрес и с тем же входом, что codex CLI: токен берём из его ~/.codex/auth.json,
обновляет токен сам codex. Историю ведёт слон. На том же WebSocket сервер помнит последний ответ
даже при store=false: пока история только растёт, отправляем лишь новые записи. Без WS — HTTP/SSE.

Раньше бэкенд работал через `codex app-server` и его треды. Модели вызывают там тулы изнутри
скрипта (exec), а протокол сообщает клиенту только попутные исполнения тулов — память слона
расходилась с тем, что видела модель. Замеры и пробы — 14.12.2026.
"""
import asyncio
import base64
import copy
import json
import logging
import os
import time
import uuid

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from src.agent.agent import BadFinishReason
from src.agent.backends.base import BaseBackend

log = logging.getLogger(__name__)

_RESPONSES_URL = "https://chatgpt.com/backend-api/codex/responses"
_AUTH_FILE = os.path.join(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), "auth.json")
# Обновляем заранее: токен живёт ~10 суток, а протухший посреди хода стоит лишнего запроса.
_REFRESH_BEFORE_EXPIRY = 24 * 3600
_REASONING_EFFORT_DEFAULT = "high"

_STREAM_ID_BASE = int(time.time() * 1000)
_stream_id_counter = 0


def _next_stream_id() -> int:
    """Process-wide монотонный stream_id. После рестарта база сдвигается
    вперёд (time.time() растёт), коллизий с прошлой сессией не будет."""
    global _stream_id_counter
    _stream_id_counter += 1
    return _STREAM_ID_BASE + _stream_id_counter


def _find_codex() -> str:
    """Найти codex-бинарь. На Windows npm ставит как .cmd shim, на posix —
    обычный исполняемый. Override через env var CODEX_PATH.
    """
    override = os.environ.get("CODEX_PATH")
    if override:
        return override
    if os.name == "nt":
        candidate = os.path.expandvars(r"%APPDATA%\npm\codex.cmd")
        if os.path.exists(candidate):
            return candidate
    return "codex"


def read_token() -> tuple[str, str, float]:
    """(токен доступа, id аккаунта ChatGPT, время истечения) из файла входа codex."""
    try:
        with open(_AUTH_FILE, encoding="utf-8") as f:
            access = json.load(f)["tokens"]["access_token"]
    except (OSError, KeyError, TypeError, ValueError) as e:
        raise RuntimeError(f"codex: не авторизован ({_AUTH_FILE}: {e}). Запусти `codex login` и повтори.") from None
    claims_b64 = access.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(claims_b64 + "=" * (-len(claims_b64) % 4)))
    return access, claims["https://api.openai.com/auth"]["chatgpt_account_id"], claims["exp"]


async def refresh_token():
    """Просит codex обновить токен в его auth.json. Сами не обновляем: refresh-токен одноразовый,
    и наше обновление оборвало бы вход самому codex."""
    proc = await asyncio.create_subprocess_exec(
        _find_codex(), "app-server",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=10 * 1024 * 1024, env=os.environ,
    )
    try:
        for message in (
            {"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "slon", "title": "Slonagent", "version": "0.1.0"}}},
            {"method": "initialized", "params": {}},
            {"id": 2, "method": "account/read", "params": {"refreshToken": True}},
        ):
            proc.stdin.write((json.dumps(message) + "\n").encode())
        await proc.stdin.drain()
        while True:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=60)
            if not line:
                raise RuntimeError("codex app-server закрылся, не обновив токен")
            reply = json.loads(line)
            if reply.get("id") == 2:
                if "error" in reply or not (reply.get("result") or {}).get("account"):
                    raise RuntimeError(f"codex не обновил токен: {reply.get('error') or 'нет аккаунта'}. Запусти `codex login`.")
                log.info("[codex] токен обновлён через codex")
                return
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


async def _headers(session_id: str) -> dict:
    access, account_id, expires_at = read_token()
    if expires_at - time.time() < _REFRESH_BEFORE_EXPIRY:
        await refresh_token()
        access, account_id, expires_at = read_token()
    return {
        "Authorization": f"Bearer {access}", "ChatGPT-Account-ID": account_id,
        "originator": "slon", "User-Agent": "slon/0.1",
        "session-id": session_id, "thread-id": session_id,
    }


async def stream_response(client: httpx.AsyncClient, body: dict, session_id: str):
    """HTTP/SSE: одноразовые запросы, генерация изображений и запасной путь без WebSocket."""
    request = {
        "url": _RESPONSES_URL,
        "json": {**body, "store": False, "stream": True, "prompt_cache_key": session_id},
        "headers": {**await _headers(session_id), "Accept": "text/event-stream"},
    }
    async with client.stream("POST", **request) as response:
        if response.status_code != 200:
            detail = (await response.aread()).decode("utf-8", "replace")
            raise RuntimeError(f"codex: HTTP {response.status_code}: {detail[:500]}")
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                yield json.loads(line[5:])


def _proxy():
    return os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")


def http_client() -> httpx.AsyncClient:
    """Клиент с тем же прокси, что у остальных бэкендов (см. Agent.OpenAI)."""
    return httpx.AsyncClient(proxy=_proxy(), timeout=httpx.Timeout(600.0, connect=30.0))


class _CodexConnect(connect):
    def process_redirect(self, exc):
        return exc  # Не пересылать заголовок Authorization по редиректу.


async def _ws_events(ws):
    while True:
        event = json.loads(await asyncio.wait_for(ws.recv(), timeout=600))
        if event["type"] in ("error", "response.failed"):
            error = event.get("error") or (event.get("response") or {}).get("error") or event
            if event.get("status") == 401:
                raise RuntimeError("codex: HTTP 401")
            if error.get("code") in ("previous_response_not_found", "websocket_connection_limit_reached"):
                raise WebSocketException(error["code"])
        yield event
        if event["type"] == "response.completed":
            return


class CodexBackend(BaseBackend):
    def __init__(self, agent, reasoning_effort: str | None = None, websocket: bool = True):
        super().__init__(agent)
        self._reasoning_effort = reasoning_effort or _REASONING_EFFORT_DEFAULT
        self._client = http_client()
        self._use_ws = websocket and bool(agent.id)
        self._ws = None
        self._previous = None
        self._replay_diffs = set()
        # Постоянный для пары агент+тред — кэш переживает рестарт слона. У безымянного агента
        # (одноразовые запросы вроде сжатия памяти) — свой на каждый экземпляр.
        self._session_id = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"slon:{agent.id}:{agent.thread_id}") if agent.id else uuid.uuid4()
        )

    async def _close_ws(self):
        ws, self._ws, self._previous = self._ws, None, None
        if ws is not None:
            await ws.close()

    async def close(self):
        await self._close_ws()
        await self._client.aclose()

    @staticmethod
    def from_response_items(items: list[dict]) -> dict:
        """Сохраняем неизменный ответ для диагностики и метаданных Responses API."""
        turn = {"role": "assistant", "_codex_items": items}
        text = "".join(block["text"] for item in items if item["type"] == "message"
                       for block in item["content"] if block["type"] == "output_text")
        if text:
            turn["content"] = text
        calls = [{"type": "function", "id": item["call_id"],
                  "function": {"name": item["name"], "arguments": item.get("arguments", "{}")}}
                 for item in items if item["type"] == "function_call"]
        if calls:
            turn["tool_calls"] = calls
        return turn

    @staticmethod
    def _split_messages(text: str, bodies: dict[int, str]) -> dict[int, str] | None:
        """В content нет границ между commentary и final_answer. Сохраняем целые
        сообщения с обоих краёв. Если осталось несколько изменённых, не угадываем phase.
        """
        if not bodies:
            return None
        if len(bodies) > 1 and text:
            # Могло остаться одно сообщение, в том числе из середины ответа.
            matches = [i for i, body in bodies.items() if body == text]
            if matches:
                return {matches[0]: text} if len(matches) == 1 else None

        positions = list(bodies)
        left, right = 0, len(positions) - 1
        parts = {}
        while left < right and text:
            first, last = positions[left], positions[right]
            if text.startswith(bodies[first]):
                size = len(bodies[first])
                parts[first], text = text[:size], text[size:]
                left += 1
            elif text.endswith(bodies[last]):
                size = len(bodies[last])
                text, parts[last] = text[:-size], text[-size:]
                right -= 1
            else:
                return None
        if text:
            parts[positions[left]] = text
        return parts

    @staticmethod
    def _assistant_items(turn: dict) -> list[dict]:
        """Содержимое берём из content и tool_calls, метаданные — из оригинала."""
        text = turn.get("content") or ""
        if isinstance(text, list):
            text = "".join(b["text"] for b in text if b.get("type") == "text")
        original = turn.get("_codex_items") or []
        by_id = {i["call_id"]: i for i in original if i["type"] == "function_call"}
        calls = []
        for call in turn.get("tool_calls") or []:
            fn = call["function"]
            calls.append({**by_id.get(call["id"], {}), "type": "function_call", "call_id": call["id"],
                          "name": fn["name"], "arguments": fn.get("arguments", "{}")})

        bodies = {}
        for i, item in enumerate(original):
            if item["type"] == "message":
                body = "".join(b["text"] for b in item["content"] if b["type"] == "output_text")
                if body:  # Исходно пустые блоки нужно воспроизвести без изменений.
                    bodies[i] = body
        parts = CodexBackend._split_messages(text, bodies)

        items = []
        active_ids = {call["call_id"] for call in calls}
        pending = iter(calls)
        for i, item in enumerate(original):
            if item["type"] == "function_call":
                # Позиции удалённых вызовов пропускаем. Новые идут вместе со следующим
                # сохранившимся вызовом. Порядок задаёт tool_calls, а id берём по call_id.
                if item["call_id"] in active_ids:
                    for call in pending:
                        items.append(call)
                        if call["call_id"] in by_id:
                            break
            elif i in bodies:
                if parts is None or i not in parts:
                    continue
                part = parts[i]
                # Только при точном совпадении сохраняем границы и аннотации всех блоков.
                if part == bodies[i]:
                    blocks = item["content"]
                else:
                    blocks = [{"type": "output_text", "text": part}]
                items.append({**item, "role": "assistant", "content": blocks})
            else:
                items.append(item)

        # Нет исходной разметки или правка неоднозначна: не приписываем тексту чужие id и phase.
        if text and parts is None:
            items.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
        items.extend(pending)
        return items

    @staticmethod
    def _attach_tool_images(turns: list) -> list:
        """Перед очисткой приватных полей возвращаем вложения к их tool-ответам.
        Старые картинки без привязки и пользовательские сообщения оставляем как есть.
        """
        result = []
        tools = {}
        for turn in turns:
            if turn["role"] == "assistant":
                tools.clear()
            elif turn["role"] == "tool":
                turn = turn.copy()
                if isinstance(turn.get("content"), list):
                    turn["content"] = turn["content"].copy()
                tools[turn["tool_call_id"]] = turn
            elif turn["role"] == "user" and tools and isinstance(turn.get("content"), list):
                user_blocks = []
                for block in turn["content"]:
                    tool = tools.get(block.get("_tool_call_id"))
                    if tool is None:
                        user_blocks.append(block)
                        continue
                    if isinstance(tool["content"], str):
                        tool["content"] = [{"type": "text", "text": tool["content"]}]
                    tool["content"].append(block)
                if not user_blocks:
                    continue
                turn = {**turn, "content": user_blocks}
            result.append(turn)
        return result

    @staticmethod
    def _input_parts(blocks: list) -> list[dict]:
        parts = []
        for block in blocks:
            if block["type"] == "text" and block.get("text"):
                parts.append({"type": "input_text", "text": block["text"]})
            elif block["type"] == "image_url":
                parts.append({"type": "input_image", "image_url": block["image_url"]["url"]})
        return parts

    @classmethod
    def to_response_items(cls, turns: list, *, differences=None) -> list[dict]:
        items = []
        for index, turn in enumerate(turns):
            content = turn.get("content") or ""
            if turn["role"] == "assistant":
                rebuilt = cls._assistant_items(turn)
                original = turn.get("_codex_items")
                if differences is not None and original is not None and rebuilt != original:
                    saved = cls.from_response_items(original)
                    changed = [k for k in ("content", "tool_calls") if saved.get(k) != turn.get(k)]
                    differences[index] = ", ".join(changed) or "ошибка сборки при неизменных полях"
                items.extend(rebuilt)
            elif turn["role"] == "tool":
                output = cls._input_parts(content) if isinstance(content, list) else content
                items.append({"type": "function_call_output", "call_id": turn["tool_call_id"], "output": output})
            elif turn["role"] == "user":
                blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
                parts = cls._input_parts(blocks)
                if parts:
                    items.append({"type": "message", "role": "user", "content": parts})
        return items

    async def _tools(self) -> list[dict]:
        tools = []
        for skill in self.agent.skills:
            for decl in skill.get_tools():
                fn = decl["function"]
                extra = await skill.get_tool_prompt(fn["name"])
                tools.append({
                    "type": "function", "name": fn["name"], "strict": False,
                    "description": fn["description"] + (f"\n\n---\n{extra}" if extra else ""),
                    "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
                })
        return tools

    async def llm(self, tool_choice: str = None, parallel_tool_calls: bool = None,
                  temperature: float = 1.0, max_tokens: int | None = None,
                  system_prompt: str | None = None):
        agent = self.agent
        system_instruction = await self._build_system_prompt(agent.memory.last_user_query(), system_prompt)
        tools = await self._tools()
        if tools:
            tool_lines = [f"{t['name']}: {t['description'].splitlines()[0][:100]}" for t in tools]
            await agent.transport.send_system_prompt("[Tools]\n" + "\n".join(tool_lines))

        raw_turns = self._attach_tool_images(await agent.memory.get_contents())
        turns = agent.strip_contents_private(raw_turns)
        for raw, turn in zip(raw_turns, turns):
            if "_codex_items" in raw:
                turn["_codex_items"] = raw["_codex_items"]
        # Инструкции — сообщением в истории, поля instructions у запроса нет: так шлёт сам codex,
        # и с instructions кэш в пробе срабатывал через раз.
        input_items = ([{"type": "message", "role": "developer",
                         "content": [{"type": "input_text", "text": system_instruction}]}] if system_instruction else [])
        differences = {}
        input_items += self.to_response_items(turns, differences=differences)
        # При каждом вызове заново собираем всю историю. Не повторяем одно предупреждение
        # на каждом шаге и не выводим сами тексты, аргументы или зашифрованные данные.
        current = {(raw_turns[i].get("_timestamp") or i, reason) for i, reason in differences.items()}
        new = current - self._replay_diffs
        if new:
            details = "; ".join(f"{stamp}: {reason}" for stamp, reason in sorted(new, key=str)[:3])
            await agent.transport.send_memory_info(
                f"⚠️ Codex: история отличается от оригинала ({len(new)}). {details}. "
                "Использую общие поля памяти."
            )
        self._replay_diffs = current

        body: dict = {
            "model": agent.model_name, "input": input_items,
            "reasoning": {"effort": self._reasoning_effort, "summary": "auto"},
            "include": ["reasoning.encrypted_content"],
        }
        # temperature не передаём: сервер отвечает 400 «Unsupported parameter» (проба 14.12.2026).
        if max_tokens is not None:
            body["max_output_tokens"] = max_tokens
        if tools:
            body["tools"] = tools
            body["tool_choice"] = (tool_choice if tool_choice in (None, "auto", "required")
                                   else {"type": "function", "name": tool_choice}) or "auto"
            body["parallel_tool_calls"] = True if parallel_tool_calls is None else parallel_tool_calls

        log.info("[codex] → %s (%d записей)", agent.model_name, len(input_items))
        max_retries, delay = 5, 0.5
        for attempt in range(max_retries):
            try:
                return await self._request(body)
            except BadFinishReason:
                raise
            except Exception as e:
                if attempt + 1 == max_retries:
                    raise
                if "HTTP 401" in str(e):
                    await refresh_token()
                wait = delay * 2 ** attempt
                log.warning("[codex] ошибка, повтор %d/%d через %.1f с: %s", attempt + 1, max_retries, wait, e)
                await asyncio.sleep(wait)

    async def _request_ws(self, body, text_id, thinking_id):
        headers = await _headers(self._session_id)
        if self._ws is not None and (self._ws.close_code is not None or
                                     self._ws.request.headers["Authorization"] != headers["Authorization"]):
            await self._close_ws()
        if self._ws is None:
            self._ws = await _CodexConnect(
                _RESPONSES_URL.replace("https:", "wss:"), proxy=_proxy(),
                additional_headers={**headers, "OpenAI-Beta": "responses_websockets=2026-02-06"},
                open_timeout=30, close_timeout=2, max_size=32 * 1024 * 1024, compression=None,
            )

        # Снимок до отправки: словари могут измениться, пока ждём ответа.
        # deepcopy не копирует сами строки (в частности, большие data URL).
        options = copy.deepcopy(body)
        inputs = options.pop("input")
        request = dict(options, type="response.create", store=False, stream=True,
                       prompt_cache_key=self._session_id, input=inputs)
        # Сравниваем и инструкции, и историю вместе с сырым ответом модели. При обрезке
        # памяти, смене инструментов и т.п. начинаем новую цепочку на том же соединении.
        if self._previous:
            response_id, prev_options, prefix = self._previous
            if options == prev_options and len(inputs) > len(prefix) and inputs[:len(prefix)] == prefix:
                request.update(previous_response_id=response_id, input=inputs[len(prefix):])

        data = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
        log.info("[codex] WS %s: %d/%d записей, %d байт", "delta" if "previous_response_id" in request else "full",
                 len(request["input"]), len(inputs), len(data))
        await asyncio.wait_for(self._ws.send(data, text=True), timeout=600)
        turn, response_id = await self._consume(_ws_events(self._ws), text_id, thinking_id)
        inputs.extend(copy.deepcopy(turn["_codex_items"]))
        self._previous = (response_id, options, inputs) if response_id else None
        return turn

    async def _request(self, body: dict) -> dict:
        text_id, thinking_id = _next_stream_id(), _next_stream_id()
        if self._use_ws:
            try:
                return await self._request_ws(body, text_id, thinking_id)
            except (WebSocketException, OSError, json.JSONDecodeError) as exc:
                await self._close_ws()
                if isinstance(exc, InvalidStatus) and exc.response.status_code == 401:
                    raise RuntimeError("codex: HTTP 401") from None
                log.warning("[codex] WS %s, повтор через HTTP с полной историей", type(exc).__name__)
            except BaseException:
                # /stop: не оставлять на сокете события недочитанного ответа.
                await self._close_ws()
                raise
        events = stream_response(self._client, body, self._session_id)
        turn, _ = await self._consume(events, text_id, thinking_id)
        return turn

    async def _consume(self, events, text_id, thinking_id):
        transport = self.agent.transport
        items: list[dict] = []
        text, thinking = "", ""
        completed = False
        async for event in events:
            kind = event.get("type")
            if kind == "response.output_text.delta":
                text += event["delta"]
                await transport.send_message(text, text_id, final=False)
            elif kind == "response.reasoning_summary_text.delta":
                thinking += event["delta"]
                await transport.send_thinking(thinking, thinking_id)
            elif kind == "response.reasoning_summary_part.added" and thinking:
                thinking += "\n\n"
            elif kind == "response.output_item.done":
                items.append(event["item"])
            elif kind == "response.completed":
                completed = True
                response_id = event["response"].get("id")
                usage = event["response"].get("usage") or {}
                input_tokens = usage.get("input_tokens") or 0
                cached_tokens = (usage.get("input_tokens_details") or {}).get("cached_tokens") or 0
                log.info("[codex] ← вход %s (из кэша %s), выход %s", input_tokens, cached_tokens, usage.get("output_tokens"))
                await self.report_cache(cached_tokens, input_tokens)
            elif kind == "response.incomplete":
                raise BadFinishReason((event["response"].get("incomplete_details") or {}).get("reason"))
            elif kind in ("response.failed", "error"):
                detail = (event.get("response") or {}).get("error") or event
                raise RuntimeError(f"codex: {kind}: {json.dumps(detail, ensure_ascii=False)[:500]}")

        if not completed:
            raise RuntimeError("codex: поток оборвался до response.completed")
        if thinking:
            await transport.send_thinking(thinking, thinking_id, final=True)
        if text:
            await transport.send_message(text, text_id, final=True)

        turn = self.from_response_items(items)
        if text and "content" not in turn:
            turn["content"] = text
        for call in turn.get("tool_calls", []):
            log.info("[codex] function_call: %s", call["function"]["name"])
        if not turn.get("content") and not turn.get("tool_calls"):
            log.warning("[codex] модель %s не вернула ни текста, ни вызовов", self.agent.model_name)
            await transport.send_message("(модель не вернула ответ, только мысли)")
        return turn, response_id

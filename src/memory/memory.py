import base64, io, json, logging, math, os, struct, tempfile
from datetime import datetime, timezone

from PIL import Image

log = logging.getLogger(__name__)


def _image_size(header: bytes) -> tuple[int, int]:
    # У PNG размер известен до метаданных, а Pillow читает вплоть до первого IDAT.
    if len(header) >= 24 and header.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        return struct.unpack_from(">II", header, 16)
    # Pillow требует WebP целиком даже для .size. У трёх вариантов WebP размер в первых 30 байтах.
    if len(header) >= 30 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        kind = header[12:16]
        if kind == b"VP8X":
            return int.from_bytes(header[24:27], "little") + 1, int.from_bytes(header[27:30], "little") + 1
        if kind == b"VP8L" and header[20] == 0x2f:
            bits = int.from_bytes(header[21:25], "little")
            return (bits & 0x3fff) + 1, ((bits >> 14) & 0x3fff) + 1
        if kind == b"VP8 " and header[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack_from("<HH", header, 26)
            return w & 0x3fff, h & 0x3fff
    with Image.open(io.BytesIO(header)) as image:
        return image.size


def _migrate_gemini_turns(turns: list) -> list:
    """Конвертирует старые Gemini-format turns в OpenAI-format.
    Вызывается при загрузке CONTEXT.json если там обнаружены старые туры.
    """
    result = []
    pending_call_ids: list[str] = []

    for turn in turns:
        if not isinstance(turn, dict) or "parts" not in turn:
            result.append(turn)
            continue

        private = {k: v for k, v in turn.items() if k.startswith("_")}
        role = turn.get("role")
        parts = turn.get("parts", [])

        text_parts = [p for p in parts if isinstance(p, dict) and "text" in p
                      and "function_call" not in p and "function_response" not in p]
        fc_parts   = [p for p in parts if isinstance(p, dict) and "function_call" in p]
        fr_parts   = [p for p in parts if isinstance(p, dict) and "function_response" in p]

        if role == "model":
            if fc_parts:
                thought_sig = turn.get("thought_signature")
                tool_calls, call_ids = [], []
                for i, p in enumerate(fc_parts):
                    fc = p["function_call"]
                    cid = f"call_{i}_{fc['name']}"
                    call_ids.append(cid)
                    tc_entry = {
                        "id": cid, "type": "function",
                        "function": {"name": fc["name"], "arguments": json.dumps(fc.get("args", {}), ensure_ascii=False)},
                    }
                    if thought_sig:
                        tc_entry["extra_content"] = {"google": {"thought_signature": thought_sig}}
                    tool_calls.append(tc_entry)
                pending_call_ids = call_ids
                msg = {"role": "assistant", "content": None, "tool_calls": tool_calls, **private}
                if text_parts:
                    msg["content"] = " ".join(p["text"] for p in text_parts)
                result.append(msg)
            else:
                content = " ".join(p.get("text", "") for p in text_parts)
                result.append({"role": "assistant", "content": content, **private})
                pending_call_ids = []

        elif role == "user":
            if fr_parts:
                if not pending_call_ids:
                    # Осиротевший function_response — соответствующий function_call
                    # был срезан компрессором. Пропускаем: tool-тур без парного
                    # assistant(tool_calls) сломает OpenAI-совместимый эндпоинт.
                    log.warning("_migrate_gemini_turns: пропускаем orphan function_response (%s)",
                                ", ".join(p["function_response"].get("name", "?") for p in fr_parts))
                else:
                    for i, p in enumerate(fr_parts):
                        fr = p["function_response"]
                        cid = pending_call_ids[i] if i < len(pending_call_ids) else f"call_{i}"
                        result.append({"role": "tool", "tool_call_id": cid, "name": fr.get("name", ""),
                                       "content": json.dumps(fr.get("response", {}), ensure_ascii=False), **private})
                    pending_call_ids = []
                if text_parts:
                    result.append({"role": "user", "content": [{"type": "text", "text": p["text"]} for p in text_parts], **private})
            else:
                content_blocks = []
                for p in parts:
                    if not isinstance(p, dict):
                        continue
                    if "text" in p:
                        content_blocks.append({"type": "text", "text": p["text"]})
                    elif "inline_data" in p:
                        d = p["inline_data"]
                        content_blocks.append({"type": "image_url",
                                               "image_url": {"url": f"data:{d['mime_type']};base64,{d['data']}"}})
                if content_blocks:
                    result.append({"role": "user", "content": content_blocks, **private})

    return result


def save_turns_json(path, turns):
    dir_ = os.path.dirname(os.path.abspath(path))
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=dir_, delete=False, suffix=".tmp") as f:
            for turn in turns:
                f.write(json.dumps(turn, ensure_ascii=False) + "\n")
            tmp = f.name
        os.replace(tmp, path)
    except Exception as e:
        log.warning("save_turns_json %s: %s", path, e, exc_info=True)
        if tmp:
            os.unlink(tmp)


def load_turns_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read().strip()
        if not content:
            return []
        # поддержка старого формата (JSON array)
        if content.startswith("["):
            turns = json.loads(content)
        else:
            turns = [json.loads(line) for line in content.splitlines() if line.strip()]
        # fallback-конвертер: если туры в старом Gemini-формате (есть поле "parts")
        if any(isinstance(t, dict) and "parts" in t for t in turns):
            log.info("load_turns_json %s: обнаружен Gemini-формат, конвертирую в OpenAI", path)
            turns = _migrate_gemini_turns(turns)
            save_turns_json(path, turns)
        return turns
    except FileNotFoundError:
        return []
    except Exception as e:
        log.warning("load_turns_json %s: %s", path, e, exc_info=True)
        return []


class Memory:
    def __init__(self, compressor, providers: list = None, memory_dir: str = None, thread_id: str = ""):
        self.providers = (providers or []) + ([compressor] if compressor else [])
        self.compressor = compressor
        self.thread_id = thread_id
        self.anonymous = False
        if memory_dir is None:
            memory_dir = os.path.join(os.getcwd(), "memory")
        self.memory_dir = memory_dir
        if not memory_dir:
            self._state_file = ""
            self._turns = []
        else:
            os.makedirs(self.memory_dir, exist_ok=True)
            fname = f"CONTEXT_{thread_id}.json" if thread_id else "CONTEXT.json"
            self._state_file = os.path.join(self.memory_dir, fname)
            self._turns = load_turns_json(self._state_file)

    def save(self):
        if self._state_file:
            save_turns_json(self._state_file, self._turns)

    def clear(self):
        self._turns = []
        self.save()

    def delete(self):
        if self._state_file and os.path.exists(self._state_file):
            os.remove(self._state_file)

    def copy_from(self, src: "Memory"):
        import shutil
        if os.path.exists(src._state_file):
            shutil.copy2(src._state_file, self._state_file)
            self._turns = load_turns_json(self._state_file)
        for provider in self.providers:
            provider.copy_from(src.memory_dir)

    @staticmethod
    def count_text_tokens(text: str) -> int:
        cyrillic = sum('\u0400' <= ch <= '\u04ff' for ch in text)
        return int(cyrillic / 2.5 + (len(text) - cyrillic) / 4)

    @staticmethod
    def count_image_tokens(image_url: dict | str | None) -> int:
        """Общая оценка по замерам Codex: 1,2 токена за блок 32×32, включая неполные."""
        fallback = 1500
        url = image_url.get("url") if isinstance(image_url, dict) else image_url
        if not isinstance(url, str) or not url.startswith("data:"):
            return fallback  # Внешние ссылки не скачиваем.
        prefix = url[:256].partition(",")[0]
        if not prefix.lower().endswith(";base64"):
            return fallback

        # Читаем только начало base64. Второй проход — для длинных метаданных перед размером.
        start = len(prefix) + 1
        for length in (4096, 128 * 1024):
            try:
                w, h = _image_size(base64.b64decode(url[start:start + length]))
                if w > 0 and h > 0:
                    return round(math.ceil(w / 32) * math.ceil(h / 32) * 1.2)
            except (ValueError, OSError, SyntaxError, struct.error, Image.DecompressionBombError):
                if start + length >= len(url):
                    break
        return fallback

    @staticmethod
    def count_tokens(turns: list) -> int:
        total = 0
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            content = turn.get("content")
            if isinstance(content, str):
                total += Memory.count_text_tokens(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text":
                        total += Memory.count_text_tokens(block["text"])
                    elif block.get("type") == "image_url":
                        total += Memory.count_image_tokens(block.get("image_url"))
                    else:
                        total += 258  # Прочие нетекстовые блоки
            for tc in turn.get("tool_calls", []):
                fn = tc.get("function", {})
                total += Memory.count_text_tokens(fn.get("name", "") + fn.get("arguments", ""))
        return total

    def last_user_query(self) -> str:
        for turn in reversed(self._turns):
            if not (isinstance(turn, dict) and turn.get("role") == "user"):
                continue
            c = turn.get("content")
            if isinstance(c, str):
                return c.strip()
            if isinstance(c, list):
                return " ".join(p.get("text", "") for p in c
                                if isinstance(p, dict) and "text" in p).strip()
            return ""
        return ""

    async def get_contents(self) -> list:
        if self.compressor is None:
            return self._turns
        try:
            result = await self.compressor.compress(self._turns)
        except Exception as e:
            log.warning("[memory] compressor failed: %s", e, exc_info=True)
            result = self._turns

        if len(result) < len(self._turns):
            old_count = len(self._turns)
            self._turns = result
            self.save()
            log.info("[memory] compressor: %d → %d turns", old_count, len(result))

        return self._turns

    async def add_turn(self, *turns: dict):
        for turn in turns:
            if "_timestamp" not in turn:
                turn = {**turn, "_timestamp": datetime.now(timezone.utc).isoformat()}
            turn = {**turn, "_thread_id": self.thread_id}
            if self.anonymous:
                turn["_anonymous"] = True
            self._turns.append(turn)
            if turn.get("role") == "assistant" and not turn.get("tool_calls"):
                self.save()
            for provider in self.providers:
                await provider.add_turn(turn)

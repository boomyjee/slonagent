import base64, io, json, logging, math, os, struct, tempfile
from datetime import datetime, timezone

from PIL import Image

log = logging.getLogger(__name__)


def image_size(header: bytes) -> tuple[int, int]:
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
            return json.loads(content)
        return [json.loads(line) for line in content.split("\n") if line.strip()]
    except FileNotFoundError:
        return []
    except Exception as e:
        log.warning("load_turns_json %s: %s", path, e, exc_info=True)
        raise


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
    def count_image_size_tokens(w: int, h: int) -> int:
        """Общая оценка по замерам Codex: 1,2 токена за блок 32×32, включая неполные."""
        return round(math.ceil(w / 32) * math.ceil(h / 32) * 1.2)

    @staticmethod
    def count_image_tokens(image_url: dict | str | None) -> int:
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
                w, h = image_size(base64.b64decode(url[start:start + length]))
                if w > 0 and h > 0:
                    return Memory.count_image_size_tokens(w, h)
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
            total += turn.get("_thinking_usage", 0)
            total += sum(Memory.count_image_size_tokens(w, h) for w, h in turn.get("_image_sizes", []))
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
                # Вложения от инструментов тоже приходят с ролью user.
                if c and all(isinstance(p, dict) and "_tool_call_id" in p for p in c):
                    continue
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
        rich = []
        for turn in turns:
            if "_timestamp" not in turn:
                turn = {**turn, "_timestamp": datetime.now(timezone.utc).isoformat()}
            turn = {**turn, "_thread_id": self.thread_id}
            if self.anonymous:
                turn["_anonymous"] = True
            rich.append(turn)

        self._turns += rich
        self.save()
        for provider in self.providers:
            for turn in rich:
                await provider.add_turn(turn)

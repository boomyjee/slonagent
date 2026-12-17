import json
import logging

log = logging.getLogger(__name__)


class BaseTransport:
    def __init__(self):
        self.agent = None
        self.on_message = None

    def set_agent(self, agent):
        self.agent = agent
        self.on_message = agent.process_message

    def set_on_message(self, callback):
        self.on_message = callback

    def get_agent(self):
        return self.agent

    def get_skills(self):
        return []

    async def send_message(self, text: str, stream_id=None, final: bool = True):
        pass

    async def send_system_prompt(self, text: str):
        pass

    async def send_thinking(self, text: str, stream_id=None, final: bool = False):
        pass
    
    async def send_memory_info(self, text: str):
        pass

    async def on_tool_call(self, name: str, args: dict):
        pass

    @staticmethod
    def _preview_tool_result(result, limit: int = 2000) -> str:
        def text(value):
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)

        # Claude может вернуть JSON строкой.
        if isinstance(result, str) and result.startswith(("{", "[")):
            try:
                result = json.loads(result)
            except ValueError:
                pass
        if isinstance(result, dict):
            lines = []
            for key, value in result.items():
                if value in (None, "", [], {}):
                    continue
                if key == "_parts":
                    value = [p.get("type", "?") if isinstance(p, dict) else p for p in value]
                lines.append(f"[{key}]\n{text(value)}")
            output = "\n".join(lines) or "(empty)"
        else:
            output = text(result)

        # В конце обычно ошибка и код возврата.
        if len(output) <= limit:
            return output
        gap = "\n… [...] …\n"
        if limit <= len(gap):
            return output[:max(0, limit)]
        tail = min(limit // 4, limit - len(gap))
        return output[:limit - tail - len(gap)] + gap + output[-tail:]

    async def on_tool_result(self, name: str, result):
        pass

    async def process_message(self, content_parts: list, user_message_id=None, trigger_answer: bool = True):
        if self.on_message:
            await self.on_message(content_parts, user_message_id, trigger_answer=trigger_answer)
        else:
            log.warning("process_message called but on_message not set")

    async def send_processing(self, active: bool):
        pass

    async def inject_message(self, text: str):
        pass

    async def send_app_url(self, url: str, text: str, button: str = ""):
        await self.send_message(f"{text}: {url}")

    async def download_file(self, file_id: str, dest_path: str) -> bool | None:
        """None — чужой file_id, True — файл сохранён. При ошибке — исключение."""
        return None

    async def send_images(self, paths: list[str]):
        """Default: fallback to send_files."""
        await self.send_files(paths)

    async def send_files(self, paths: list[str]):
        """Default: список путей текстом."""
        body = "\n".join(f"📎 {p}" for p in paths)
        await self.send_message(body)

    async def send_voice(self, audio_path: str):
        """Default: отправить как файл. Телеграм переопределяет на send_voice note."""
        await self.send_files([audio_path])

    async def send_suggestions(self, text: str, options: list[str]):
        """Default: text + нумерованный список. Юзер ответит цифрой или текстом."""
        body = "\n".join(f"{i + 1}. {o}" for i, o in enumerate(options))
        await self.send_message(f"{text}\n\n{body}" if text else body)

    async def thread_rename(self, uuid: str, name: str):
        pass

    async def thread_delete(self, uuid: str):
        pass

    async def close(self):
        pass



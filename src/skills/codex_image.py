from agent import Skill, tool
from typing import Annotated
import base64
import contextlib
import logging
import os
import tempfile
import uuid

from src.agent.backends.codex import http_client, stream_response

log = logging.getLogger(__name__)


class CodexImageSkill(Skill):
    """Генерация изображений через image-модель OpenAI по подписке ChatGPT.

    Доступна ЛЮБОМУ агенту (не только codex-форку): один запрос к модели со встроенным тулом
    image_generation тем же путём, что у CodexBackend (вход и токен — codex CLI). Картинка приходит
    прямо в ответе; отдаём её как обычный tool-результат (картинка в чат + `_parts` в контекст
    вызывающей модели).

    model — модель, которая ведёт запрос и зовёт встроенный тул генерации; саму картинку рисует
    image-модель OpenAI.
    """

    def __init__(self, model: str = "gpt-6.2-sol"):
        super().__init__()
        self._model = model

    @tool("Сгенерировать изображение по текстовому описанию через image-модель OpenAI (codex).")
    async def generate_image(
        self,
        prompt: Annotated[str, "Подробное описание того, что должно быть на картинке."],
        filename: Annotated[str, "Имя файла или путь внутри контейнера (например '/workspace/art.png')."] = "generated_art.png",
    ) -> dict:
        request_text = (
            "Сгенерируй изображение инструментом image_generation. "
            f"Описание: {prompt}\nСделай это один раз, ничего не уточняя."
        )
        body = {
            "model": self._model, "reasoning": {"effort": "low"}, "tools": [{"type": "image_generation"}],
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": request_text}]}],
        }
        generated = None
        try:
            async with http_client() as client:
                async for event in stream_response(client, body, str(uuid.uuid4())):
                    item = event.get("item") or {}
                    if event.get("type") == "response.output_item.done" and item.get("type") == "image_generation_call":
                        generated = item
        except Exception as e:
            log.warning("[codex_image] generation failed: %s", e, exc_info=True)
            return {"error": f"Ошибка генерации: {e}"}
        if not generated or not generated.get("result"):
            return {"error": "codex не вернул изображение"}
        b64 = generated["result"]

        # Кладём в workspace вызывающего агента (как NanoBanana). Нет sandbox — во временный файл,
        # только чтобы показать в чате.
        container_path = filename if filename.startswith("/") else f"/workspace/{filename}"
        sandbox = self.agent.sandbox
        host_path = sandbox.resolve_path(container_path) if sandbox else None
        image_path = host_path or os.path.join(tempfile.gettempdir(), f"codex_image_{uuid.uuid4().hex}.png")
        os.makedirs(os.path.dirname(image_path), exist_ok=True)
        with open(image_path, "wb") as f:
            f.write(base64.b64decode(b64))
        with contextlib.suppress(Exception):
            await self.agent.transport.send_images([image_path])
        if not host_path:
            os.remove(image_path)

        return {
            "status": "success",
            "message": f"Изображение сгенерировано (codex / OpenAI image): {generated.get('revised_prompt') or prompt}",
            **({"container_path": container_path} if host_path else {}),
            "_parts": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}],
        }

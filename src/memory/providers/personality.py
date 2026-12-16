"""PersonalityProvider — система субличностей.

Каждая субличность — Markdown-файл с описанием и содержимым, разделёнными `---`.
Активные субличности попадают в системный промпт целиком.
Агент сам управляет набором активных субличностей через инструменты load/update/create.
"""
import json, logging, os

log = logging.getLogger(__name__)
from typing import Annotated
from agent import tool
from src.memory.providers.base import BaseProvider
from src.memory.memory import Memory


class PersonalityProvider(BaseProvider):
    COMMON_NAME = "common"
    COMMON_DESCRIPTION = "Общие важные факты, которые должны помниться всегда"
    _active_by_file: dict[str, list[str]] = {}

    def __init__(self):
        super().__init__(consolidate_tokens=0)
        self._active_file: str = ""

    @property
    def _active(self) -> list[str]:
        return self._active_by_file[self._active_file]

    @_active.setter
    def _active(self, names: list[str]):
        self._active_by_file[self._active_file] = names

    async def start(self):
        await super().start()
        os.makedirs(self.provider_dir, exist_ok=True)
        self._active_file = os.path.join(self.provider_dir, ".active.json")
        try:
            self._active = json.loads(open(self._active_file, encoding="utf-8").read())
        except (FileNotFoundError, json.JSONDecodeError):
            self._active = []

    def _path(self, name: str) -> str:
        return os.path.join(self.provider_dir, f"{name}.md")

    def _read(self, name: str) -> tuple[str, str]:
        path = self._path(name)
        if not os.path.exists(path):
            return "", ""
        with open(path, encoding="utf-8") as f:
            text = f.read()
        parts = text.split("---", 1)
        description = parts[0].strip()
        content = parts[1].strip() if len(parts) > 1 else ""
        return description, content

    def _write(self, name: str, description: str, content: str):
        with open(self._path(name), "w", encoding="utf-8") as f:
            f.write(f"{description}\n---\n{content}")

    def _ensure_common(self):
        if self.COMMON_NAME not in self._active:
            if self.COMMON_NAME not in self._list():
                self.create(self.COMMON_NAME, self.COMMON_DESCRIPTION, "")
            self.load(self._active + [self.COMMON_NAME])

    def _list(self) -> list[str]:
        return sorted(f[:-3] for f in os.listdir(self.provider_dir) if f.endswith(".md"))

    def get_context_prompt_priority(self) -> int:
        return -10

    async def get_context_prompt(self, user_text: str = "") -> str:

        self._ensure_common()

        all_names = self._list()
        active = [n for n in self._active if n in all_names]

        if not all_names:
            index = "(субличностей пока нет)"
        else:
            lines = []
            for name in all_names:
                description, content = self._read(name)
                if name in active:
                    lines.append(f"- **{name}** — {description} [активна]")
                else:
                    lines.append(f"- **{name}** — {description} ({len(content)} симв.)")
            index = "\n".join(lines)

        instruction = (
            "Субличности — это грани тебя самого в разных контекстах. "
            "Каждая субличность хранит не просто факты, а целостный образ: "
            "что ты знаешь об этой теме, как к ней относишься, что важно учитывать.\n\n"
            "Активные субличности попадают в контекст целиком и влияют на то, как ты отвечаешь. "
            "Вызови personality_load с полным списком нужных субличностей — "
            "те, что не перечислены, автоматически деактивируются. "
            "Обновлять (personality_update) можно только активные субличности.\n\n"
            "Обновляй субличность только если появилась принципиально новая информация, "
            "которой там ещё нет — новый факт, изменение позиции, неожиданный поворот. "
            "Не обновляй если содержимое уже отражает суть, просто другими словами. "
            "Перед обновлением сверься с текущим содержимым — если информация уже есть, пропусти.\n\n"
            "Если для темы разговора нет подходящей субличности — создай через personality_create. "
            "Имя должно отражать контекст, а не просто тему: "
            "не 'cooking', а 'home_chef' — не 'user', а 'friend_alex'.\n\n"
            f"Субличность '{self.COMMON_NAME}' всегда активна — храни в ней общие важные факты, "
            "которые должны помниться независимо от контекста разговора."
        )

        parts = [f"## Субличности\n{index}\n\n{instruction}"]

        for name in active:
            description, content = self._read(name)
            parts.append(f"### [{name}] {description}\n{content}")

        return "\n\n".join(parts)

    @tool("Активировать субличности. Перечисленные загружаются в контекст, остальные автоматически деактивируются.")
    def load(self, names: Annotated[list[str], "Список имён субличностей для активации"]) -> dict:
        available = self._list()
        unknown = [n for n in names if n not in available]
        if unknown:
            return {"error": f"Не найдены: {', '.join(unknown)}. Доступные: {', '.join(available)}"}
        self._active = list(names)
        open(self._active_file, "w", encoding="utf-8").write(json.dumps(self._active, ensure_ascii=False))
        log.info("[PersonalityProvider] активные: %s", self._active)
        return {"active": self._active}

    @tool("Обновить содержимое активной субличности.")
    def update(
        self,
        name: Annotated[str, "Имя субличности"],
        content: Annotated[str, "Полное новое содержимое субличности"],
    ) -> dict:
        if name not in self._active:
            return {"error": f"Субличность '{name}' не активна. Активные: {self._active}. Сначала вызови personality_load."}
        if not os.path.exists(self._path(name)):
            return {"error": f"Субличность '{name}' не найдена."}
        description, _ = self._read(name)
        self._write(name, description, content)
        log.info("[PersonalityProvider] обновлена: %s", name)
        return {"updated": name}

    @tool(
        "Точечно редактировать субличность без полной перезаписи. "
        "old='' → вставить new в конец. "
        "new='' → удалить точное вхождение old. "
        "Оба заданы → заменить первое вхождение old на new."
    )
    def replace(
        self,
        name: Annotated[str, "Имя субличности"],
        old: Annotated[str, "Точный текст для поиска (пустая строка — вставка в конец)"],
        new: Annotated[str, "Новый текст (пустая строка — удаление)"],
    ) -> dict:
        if not os.path.exists(self._path(name)):
            return {"error": f"Субличность '{name}' не найдена."}
        description, content = self._read(name)
        if not old:
            content = content.rstrip("\n") + ("\n\n" if content else "") + new
        elif old not in content:
            return {"error": f"Текст не найден в субличности '{name}'."}
        elif not new:
            content = content.replace(old, "", 1)
        else:
            content = content.replace(old, new, 1)
        self._write(name, description, content.strip())
        log.info("[PersonalityProvider] replace: %s", name)
        return {"ok": True}

    @tool("Создать новую субличность.")
    def create(
        self,
        name: Annotated[str, "Имя субличности (латиница, snake_case, без пробелов)"],
        description: Annotated[str, "Короткое описание (1 строка)"],
        content: Annotated[str, "Начальное содержимое субличности"],
    ) -> dict:
        if os.path.exists(self._path(name)):
            return {"error": f"Субличность '{name}' уже существует. Для обновления используй personality_update."}
        self._write(name, description, content)
        log.info("[PersonalityProvider] создана: %s", name)
        return {"created": name}

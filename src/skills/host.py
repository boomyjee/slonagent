"""Команды на хост-машине — без песочницы, от имени пользователя, под которым запущен слон.

Подключай только агенту, которому доверяешь всю машину: это файлы, сеть и запуск любых программ.

    {"__class__": "src.skills.host.HostSkill"}

Одна заранее заданная программа вместо всего хоста — RunSkill (src/skills/run.py).
"""

import asyncio
import logging
import os
import sys
import tempfile
from typing import Annotated

from agent import Skill, tool

_OUTPUT_LIMIT = 100_000  # символов stdout/stderr в ответе тула


def _decode(output: bytes) -> str:
    """Большинство программ пишут в UTF-8, но cmd и старые консольные утилиты Windows — в OEM-кодировке
    (cp866), и переключить её без консоли нельзя. Невалидный UTF-8 читаем как OEM."""
    try:
        return output.decode("utf-8")
    except UnicodeDecodeError:
        return output.decode("oem" if os.name == "nt" else "utf-8", "replace")


async def run_process(argv: list[str], cwd: str | None, timeout: int, stdin: str | None = None) -> dict:
    """Запускает программу на хосте без shell, ждёт завершения, возвращает код и вывод.
    По таймауту убивает её вместе с потомками."""
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(stdin.encode("utf-8") if stdin is not None else None), timeout=timeout)
    except asyncio.TimeoutError:
        if os.name == "nt":
            # proc.kill() снял бы только сам процесс: его потомки (браузер, сервер) остались бы жить.
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await killer.wait()
        else:
            proc.kill()
        await proc.wait()
        return {"error": f"timeout {timeout}s"}
    return {
        "exit_code": proc.returncode,
        "stdout": _decode(stdout)[-_OUTPUT_LIMIT:],
        "stderr": _decode(stderr)[-_OUTPUT_LIMIT:],
    }


_TIMEOUT_HINT = "Таймаут в секундах; по истечении команда убивается вместе с запущенными ею процессами."


class HostSkill(Skill):
    def __init__(self, cwd: str | None = None):
        super().__init__()
        self.cwd = cwd

    async def start(self):
        # По умолчанию — рабочая папка агента: та же, что /workspace в его песочнице.
        if not self.cwd and self.agent.memory.memory_dir:
            self.cwd = os.path.join(self.agent.memory.memory_dir, "workspace")
            os.makedirs(self.cwd, exist_ok=True)

    async def get_context_prompt(self, user_text: str = "") -> str:
        return (
            f"Тулы host_* выполняются на самой хост-машине ({sys.platform}), не в контейнере. "
            f"Рабочая папка — {self.cwd}: на хосте это тот же /workspace, что в песочнице."
        )

    @tool("Выполнить команду в системной оболочке хост-машины (cmd на Windows, sh на Linux/macOS).")
    async def exec(
        self,
        command: Annotated[str, "Командная строка."],
        timeout: Annotated[int, _TIMEOUT_HINT] = 120,
    ) -> dict:
        logging.info("HostSkill exec: %s", command)
        argv = ["cmd", "/d", "/s", "/c", command] if os.name == "nt" else ["sh", "-c", command]
        return await run_process(argv, self.cwd, timeout)

    @tool("Выполнить команду PowerShell на хост-машине.")
    async def powershell(
        self,
        command: Annotated[str, "Команда или скрипт PowerShell."],
        timeout: Annotated[int, _TIMEOUT_HINT] = 120,
    ) -> dict:
        logging.info("HostSkill powershell: %s", command)
        # Скрипт — файлом в UTF-8 с BOM: со stdin PowerShell читает в OEM-кодировке и портит кириллицу.
        # Первая строка — чтобы и вывод шёл в UTF-8.
        fd, script_path = tempfile.mkstemp(suffix=".ps1")
        with os.fdopen(fd, "w", encoding="utf-8-sig") as f:
            f.write("[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + command)
        try:
            return await run_process(
                ["powershell" if os.name == "nt" else "pwsh", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-File", script_path],
                self.cwd, timeout)
        finally:
            os.remove(script_path)

    @tool("Выполнить Python-код на хост-машине интерпретатором слона (его окружение и пакеты).")
    async def python(
        self,
        code: Annotated[str, "Код на Python. Результат — то, что он напечатает."],
        timeout: Annotated[int, _TIMEOUT_HINT] = 120,
    ) -> dict:
        logging.info("HostSkill python: %d симв.", len(code))
        return await run_process([sys.executable, "-X", "utf8", "-"], self.cwd, timeout, stdin=code)

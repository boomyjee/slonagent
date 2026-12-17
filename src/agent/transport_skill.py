"""Общие инструменты для отправки сообщений и работы с вложениями через транспорт агента."""
import os

from src.agent.skill import Skill, tool


class TransportSkill(Skill):
    def _resolve_paths(self, paths: list[str]) -> tuple[list[str] | None, dict | None]:
        host_paths = []
        for p in paths:
            # С sandbox'ом — резолвим container-path в host. Без — принимаем
            # host-абсолютный путь как есть.
            if self.agent.sandbox:
                host_path = self.agent.sandbox.resolve_path(p)
                if host_path is None:
                    return None, {"error": f"Доступ запрещён: {p}"}
            else:
                host_path = os.path.abspath(p)
            if not os.path.exists(host_path):
                return None, {"error": f"Файл не найден: {p}"}
            host_paths.append(host_path)
        return host_paths, None

    @tool(lambda self: "Скачать вложение по file_id из attached_file "
          + ("в контейнер." if self.agent.sandbox else "на хост по абсолютному пути."))
    async def download_file(self, file_id: str, dest_path: str):
        if self.agent.sandbox:
            host_dest = self.agent.sandbox.resolve_path(dest_path, for_write=True)
            if host_dest is None:
                return {"error": f"Путь запрещён или недоступен: {dest_path}"}
        else:
            host_dest = os.path.abspath(dest_path)

        dest_dir = os.path.dirname(host_dest)
        if not os.path.isdir(dest_dir):
            return {"error": f"Директория не существует: {dest_dir}"}

        try:
            saved = await self.agent.transport.download_file(file_id, host_dest)
        except OSError as e:
            return {"error": str(e)}
        if not saved:
            return {"error": "Неизвестный file_id. Передай его целиком из attached_file."}
        return {"status": "ok", "saved_to": dest_path}

    @tool("Отправить альбом. Возможно сжатие; для оригиналов — transport_send_files.")
    async def send_images(self, paths: list[str]):
        host_paths, err = self._resolve_paths(paths)
        if err: return err
        await self.agent.transport.send_images(host_paths)
        return {"status": "ok"}

    @tool("Отправить файлы одной группой.")
    async def send_files(self, paths: list[str]):
        host_paths, err = self._resolve_paths(paths)
        if err: return err
        await self.agent.transport.send_files(host_paths)
        return {"status": "ok"}

    @tool("Предложить ответы кнопками или списком. Выбор придёт сообщением.")
    async def send_suggestions(self, text: str, options: list[str]):
        await self.agent.transport.send_suggestions(text, options)
        return {"status": "ok"}

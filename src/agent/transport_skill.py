"""TransportSkill — универсальный agent-side контракт «вывод от агента».

Tool'ы (send_images/send_files/send_suggestions) ходят в self.agent.transport,
который полиморфен — может быть конкретным транспортом или MultiTransport
с фан-аутом на несколько каналов. Транспорт реализует методы (`send_images`
и т.д.) на BaseTransport-уровне с каскадным дефолтом, конкретные транспорты
(Telegram, Web) переопределяют где есть нативная поддержка.
"""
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

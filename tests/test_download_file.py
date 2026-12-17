import base64
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.agent.transport_skill import TransportSkill
from src.skills.sandbox import SandboxSkill
from src.transport.base import BaseTransport
from src.transport.multi import MultiTransport
from src.transport.telegram import TelegramTransport
from src.transport.web import WebFork, WebTransport


class LocalFork(WebFork):
    mount = False


async def test_web_attachment_through_multi(tmp_path):
    web = WebTransport()
    web.fork = LocalFork(SimpleNamespace(memory=SimpleNamespace(memory_dir=str(tmp_path))))
    part, = await web.fork._process_file({"name": "исходник.txt", "data": base64.b64encode(b"hello")})
    file_id = re.search(r'file_id="(web:[a-f0-9]+)"', part["text"])[1]

    tg = TelegramTransport()
    tg.bot = AsyncMock()
    last = AsyncMock()
    multi = MultiTransport([tg, web, last])
    skill = TransportSkill()
    skill.register(SimpleNamespace(transport=multi, sandbox=None))
    dest = tmp_path / "копия.txt"
    result = await skill.download_file(file_id, str(dest))
    assert result == {"status": "ok", "saved_to": str(dest)}
    assert dest.read_bytes() == b"hello"
    tg.bot.get_file.assert_not_called()
    last.download_file.assert_not_called()
    assert await MultiTransport([tg, web]).download_file("unknown:123", str(dest)) is None
    tg.bot.get_file.assert_not_called()
    assert dest.read_bytes() == b"hello"


async def test_telegram_attachment_to_sandbox(tmp_path):
    tg = TelegramTransport()
    tg.chat_id = 1
    tg.bot = AsyncMock()
    tg.process_message = AsyncMock()
    doc = SimpleNamespace(file_id="abc", file_name="test.zip", file_size=5)
    msg = SimpleNamespace(document=doc, message_id=1, from_user=None, forward_origin=None, text=None,
                          caption=None, photo=None, sticker=None, audio=None, video=None, voice=None, video_note=None)
    await tg._handle_messages([msg])
    assert 'file_id="telegram:abc"' in tg.process_message.await_args.kwargs["content_parts"][0]["text"]

    sandbox = SandboxSkill(workspace_dir=str(tmp_path))
    sandbox._mounts = lambda: [(str(tmp_path), "/mnt/ro/folder", True)]
    skill = TransportSkill()
    skill.register(SimpleNamespace(transport=tg, sandbox=sandbox))
    assert "error" in await skill.download_file("telegram:abc", "/mnt/ro/folder/out")
    tg.bot.get_file.assert_not_called()
    tg.bot.get_file.return_value.file_path = "remote.zip"
    result = await skill.download_file("telegram:abc", "/workspace/out")
    assert result == {"status": "ok", "saved_to": "/workspace/out"}
    tg.bot.get_file.assert_awaited_once_with("abc")
    tg.bot.download_file.assert_awaited_once_with("remote.zip", str(tmp_path / "out"))


async def test_multi_stops_on_error(tmp_path):
    first, last = AsyncMock(), AsyncMock()
    first.download_file.side_effect = OSError("read failed")
    multi = MultiTransport([BaseTransport(), first, last])
    skill = TransportSkill()
    skill.register(SimpleNamespace(transport=multi, sandbox=None))
    result = await skill.download_file("abc", str(tmp_path / "out"))
    assert result == {"error": "read failed"}
    last.download_file.assert_not_called()

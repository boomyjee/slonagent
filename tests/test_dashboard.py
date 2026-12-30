"""Dashboard API + WS watcher integration tests.

Spins up a DashboardTransport against a temp directory used as the sandbox
workspace, drives it via FastAPI's TestClient (HTTP + WebSocket), and
verifies the file-API behaviour and end-to-end watcher event delivery.
"""
import asyncio
import logging
import os
import sys
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agent import Agent
from src.transport.web import WebTransport, WebTransportServer
from src.transport.dashboard import DashboardTransport, _LogHandler


class _Sandbox:
    def __init__(self, workspace_dir: str):
        self.workspace_dir = workspace_dir

    def resolve_path(self, container_path: str):
        if container_path == "/workspace" or container_path.startswith("/workspace/"):
            return os.path.realpath(os.path.join(self.workspace_dir, container_path[len("/workspace/"):]))
        return None

    def resolve_host_path(self, host_path: str):
        # Простой стаб: всё под workspace_dir → /workspace/...
        rp = os.path.realpath(host_path)
        ws = os.path.realpath(self.workspace_dir)
        if rp == ws:
            return "/workspace"
        if rp.startswith(ws + os.sep):
            rel = rp[len(ws) + 1:].replace(os.sep, "/")
            return "/workspace/" + rel
        return None


class _Agent:
    def __init__(self, workspace_dir: str):
        self.id = "test"
        self.thread_id = ""
        self.sandbox = _Sandbox(workspace_dir)
        self.skills = [self.sandbox]

    def thread_list(self):
        return {}

    async def process_message(self, *args, **kwargs):
        # BaseTransport binds this on attach; tests don't drive chat.
        pass


class _LoggingAgent(_Agent, Agent):
    """Настоящий по типу: _LogHandler ищет в стеке именно Agent."""

    def __init__(self, id: str):
        super().__init__("")
        self.id = id

    async def process_message(self, *args, **kwargs):
        logging.warning("пишет %s", self.id)


@pytest.fixture
def workspace(tmp_path):
    return str(tmp_path)


@pytest.fixture(autouse=True)
def new_log_handler():
    """Хендлер один на процесс и привязан к лупу, а луп у каждого теста свой."""
    logging.getLogger().removeHandler(_LogHandler._installed)
    _LogHandler._installed = None


@pytest.fixture
async def transport(workspace):
    # Pre-build the FastAPI app so WebTransportServer.start short-circuits
    # and never tries to spawn uvicorn / a tunnel.
    WebTransportServer._app = FastAPI()
    # Non-empty _password_hash so the WS-auth wrapper has a value to compare;
    # tests pass `auth` cookie matching it, which mimics the prod login.
    WebTransportServer._password_hash = "test"
    WebTransport._forks.clear()

    t = DashboardTransport()
    t.set_agent(_Agent(workspace))
    yield t
    t.cleanup()
    WebTransportServer._app = None


@pytest.fixture
def client(transport):
    c = TestClient(WebTransportServer._app, base_url="http://localhost")
    c.cookies.set("auth", WebTransportServer._password_hash)
    return c


# ─── HTTP file API ────────────────────────────────────────────────────────────


def test_list_files_default_root(client, workspace):
    open(os.path.join(workspace, "hello.txt"), "w").close()
    r = client.get("/test/dashboard/api/files?path=/")
    assert r.status_code == 200
    names = [e["name"] for e in r.json()["entries"]]
    assert "hello.txt" in names


def test_list_files_explicit_root_overrides_default(client, tmp_path, workspace):
    other = tmp_path.parent / "other_root"
    other.mkdir()
    (other / "marker.py").write_text("# marker")
    r = client.get(f"/test/dashboard/api/files?root={other}&path=/")
    assert r.status_code == 200
    names = [e["name"] for e in r.json()["entries"]]
    assert "marker.py" in names


def test_read_then_write_file(client, workspace):
    r = client.put("/test/dashboard/api/file",
                   json={"path": "/foo.txt", "content": "hi"})
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    r = client.get("/test/dashboard/api/file?path=/foo.txt")
    assert r.status_code == 200
    assert r.json()["content"] == "hi"


def test_create_and_delete(client, workspace):
    r = client.post("/test/dashboard/api/file/create",
                    json={"path": "/sub", "type": "folder"})
    assert r.status_code == 200
    assert os.path.isdir(os.path.join(workspace, "sub"))

    r = client.request("DELETE", "/test/dashboard/api/file?path=/sub")
    assert r.status_code == 200
    assert not os.path.exists(os.path.join(workspace, "sub"))


def test_api_config_dropped(client):
    r = client.get("/test/dashboard/api/config")
    assert r.status_code == 404


def test_api_root_dropped(client):
    r = client.post("/test/dashboard/api/root", json={"root": ""})
    assert r.status_code == 405  # endpoint not registered


def test_dirs_browser(client, tmp_path):
    sub = tmp_path / "child"
    sub.mkdir()
    r = client.get(f"/test/dashboard/api/dirs?path={tmp_path}")
    assert r.status_code == 200
    names = [e["name"] for e in r.json()["entries"]]
    assert "child" in names


# ─── WS-driven watcher ────────────────────────────────────────────────────────


def _drain_until_files_changed(ws, max_messages=20):
    """Skip chat-style replay events; return the first files_changed.
    Blocks per-call (TestClient WS receive_json ignores timeout args)."""
    for _ in range(max_messages):
        msg = ws.receive_json()
        if msg.get("type") == "files_changed":
            return msg
    pytest.fail(f"no files_changed event after {max_messages} messages")


def test_watcher_delivers_event_on_create(client, workspace):
    with client.websocket_connect("/test/dashboard/ws") as ws:
        ws.send_json({"type": "watch", "root": workspace})
        # Give the awatch loop a moment to bind to the dir before we touch it.
        time.sleep(0.4)
        open(os.path.join(workspace, "newfile.txt"), "w").close()
        msg = _drain_until_files_changed(ws)
        assert msg["root"] == workspace
        assert "/newfile.txt" in msg["paths"]
        assert msg["tree"] is True


def test_watcher_subscription_replaces_previous(client, tmp_path):
    a = tmp_path / "rootA"; a.mkdir()
    b = tmp_path / "rootB"; b.mkdir()

    with client.websocket_connect("/test/dashboard/ws") as ws:
        ws.send_json({"type": "watch", "root": str(a)})
        time.sleep(0.3)
        ws.send_json({"type": "watch", "root": str(b)})
        time.sleep(0.4)

        # Touching /a after switch must produce no event for this socket.
        (a / "should-not-arrive.txt").write_text("x")
        (b / "expected.txt").write_text("y")

        msg = _drain_until_files_changed(ws)
        assert msg["root"] == str(b)
        assert "/expected.txt" in msg["paths"]


def test_watcher_default_root_when_empty(client, workspace):
    with client.websocket_connect("/test/dashboard/ws") as ws:
        # Empty root -> server falls back to sandbox.workspace_dir.
        ws.send_json({"type": "watch", "root": ""})
        time.sleep(0.4)
        open(os.path.join(workspace, "from_default.txt"), "w").close()
        msg = _drain_until_files_changed(ws)
        assert msg["root"] == workspace
        assert "/from_default.txt" in msg["paths"]


def test_watcher_cleanup_on_disconnect(transport, client, workspace):
    pool = transport.fork._watchers
    with client.websocket_connect("/test/dashboard/ws") as ws:
        ws.send_json({"type": "watch", "root": workspace})
        time.sleep(0.3)
        assert workspace in pool._watchers
    # Allow the on_ws_close hook to run.
    time.sleep(0.3)
    assert workspace not in pool._watchers


# ─── /workspace/.public — без пароля ──────────────────────────────────────────


@pytest.fixture
def anonymous(workspace):
    """Настоящий сервер с проверкой пароля, клиент без куки."""
    WebTransportServer._app = None
    WebTransport._forks.clear()

    async def start():
        # uvicorn планируется на этот loop и не успевает стартовать: нам нужно только приложение.
        WebTransportServer.start({"port": 0, "password_hash": "test"})
        t.set_agent(_Agent(workspace))

    t = DashboardTransport()
    asyncio.run(start())
    os.makedirs(os.path.join(workspace, ".public", "site"))
    yield TestClient(WebTransportServer._app, base_url="http://localhost")
    t.cleanup()
    WebTransportServer._app = None


async def test_logs_go_to_dashboard_of_agent_in_stack(transport, monkeypatch):
    shown = []

    async def send(event, replay=False):
        shown.append((event["category"], event["text"].split(" - ")[-1]))

    monkeypatch.setattr(transport.fork, "send", send)
    await _LoggingAgent("test").process_message()
    await _LoggingAgent("test:sub").process_message()
    await _LoggingAgent("other").process_message()
    logging.warning("ничей")
    await asyncio.sleep(0.05)
    assert shown == [("agent", "пишет test"), ("agent", "пишет test:sub"), ("global", "ничей")]


async def test_logs_from_tasks_and_threads_go_to_who_started_them(transport, monkeypatch):
    shown = []

    async def send(event, replay=False):
        shown.append(event["text"].split(" - ")[-1])

    async def in_task():
        logging.warning("задача")
        await asyncio.to_thread(logging.warning, "поток из задачи")

    class Starter(_LoggingAgent):
        async def process_message(self):
            await asyncio.to_thread(logging.warning, "поток")
            await asyncio.create_task(in_task())

    monkeypatch.setattr(transport.fork, "send", send)
    await Starter("other").process_message()
    await Starter("test").process_message()
    await asyncio.to_thread(logging.warning, "ничей поток")
    await asyncio.sleep(0.05)
    assert shown == ["поток", "задача", "поток из задачи", "ничей поток"]


async def test_global_logs_go_to_every_dashboard(transport, monkeypatch):
    other = DashboardTransport()
    other.set_agent(_LoggingAgent("other"))
    shown = []
    for name, fork in (("test", transport.fork), ("other", other.fork)):
        async def send(event, replay=False, name=name):
            shown.append((name, event["category"]))
        monkeypatch.setattr(fork, "send", send)
    logging.warning("ничей")
    await asyncio.sleep(0.05)
    other.cleanup()
    assert sorted(shown) == [("other", "global"), ("test", "global")]


async def test_foreign_object_does_not_break_tasks_and_threads(transport):
    class Foreign:
        @property
        def agent(self):
            raise RuntimeError("не готов")
        fork = transport = __dict__ = agent

        async def work(self):
            return await asyncio.create_task(asyncio.sleep(0, "ok")), await asyncio.to_thread(str, "ok")

    class Proxy(Foreign):
        __slots__ = ()

        def __getattribute__(self, name):
            if name == "work":
                return super().__getattribute__(name)
            raise RuntimeError(name)

    assert await Foreign().work() == ("ok", "ok")
    assert await Proxy().work() == ("ok", "ok")


@pytest.mark.asyncio
async def test_busy_status_is_repeated_and_not_stored(transport, monkeypatch):
    sleep, delays, sent = asyncio.sleep, [], []

    async def fast_sleep(seconds):
        delays.append(seconds)
        await sleep(0)

    fork = transport.fork
    fork_send = fork.send

    async def send(event, replay=False):
        sent.append(event["active"])
        await fork_send(event, replay=replay)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(fork, "send", send)

    async def let_it_repeat():
        for _ in range(20):
            await sleep(0)

    await transport.send_processing(True)
    await let_it_repeat()
    assert len(sent) > 2 and all(sent)
    assert set(delays) == {4}

    await transport.send_processing(False)
    count = len(sent)
    await let_it_repeat()
    assert sent[-1] is False and len(sent) == count

    await transport.send_processing(True)
    task = transport._processing_task
    transport.cleanup()
    await let_it_repeat()
    assert task.cancelled()
    assert not [e for e in fork.replay_transport if e["method"] == "send_processing"]


def test_route_belongs_to_its_agent(anonymous, monkeypatch):
    fork = WebTransport._forks["test"]
    monkeypatch.setattr(fork, "ref_agent", _LoggingAgent("test"))
    monkeypatch.setattr(fork.ref_agent, "thread_list", _LogHandler._find_agent_id, raising=False)
    anonymous.cookies.set("auth", WebTransportServer._password_hash)
    assert anonymous.get("/test/dashboard/api/thread_list").json() == "test"
    assert _LogHandler._find_agent_id() is None


def test_public_folder_is_open_without_password(anonymous, workspace):
    with open(os.path.join(workspace, ".public", "kadr.txt"), "w", encoding="utf-8") as f:
        f.write("всем")
    with open(os.path.join(workspace, ".public", "site", "index.html"), "w") as f:
        f.write("<h1>site</h1>")

    assert anonymous.get("/test/dashboard/~/workspace/.public/kadr.txt").text == "всем"
    assert "site" in anonymous.get("/test/dashboard/~/workspace/.public/site/").text


def test_public_directory_redirects_before_serving_index(anonymous, tmp_path):
    site = tmp_path / ".public" / "site" / "Дело #43"
    site.mkdir()
    (site / "index.html").write_text('<img src="page.txt">')
    (site / "page.txt").write_text("ok")
    path = "/test/dashboard/~/workspace/.public/site/Дело%20%2343"
    query = "?p=01&x=a%2Fb&x=+&empty="
    r = anonymous.get(path + query, follow_redirects=True)
    assert [step.status_code for step in r.history] == [308]
    assert r.history[0].headers["location"] == r.history[0].request.url.raw_path.decode().split("?")[0] + "/" + query
    assert r.status_code == 200 and 'src="page.txt"' in r.text
    assert anonymous.get(r.url.join("page.txt"), follow_redirects=False).text == "ok"


def test_rest_of_workspace_still_needs_password(anonymous, workspace):
    with open(os.path.join(workspace, "secret.txt"), "w", encoding="utf-8") as f:
        f.write("нет")

    assert anonymous.get("/test/dashboard/~/workspace/secret.txt").status_code == 401
    assert anonymous.get("/test/dashboard/~/workspace/.public/%2e%2e/secret.txt").status_code == 401

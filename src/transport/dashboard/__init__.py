import asyncio, contextvars, json, logging, mimetypes, os, re, sys
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from agent import Agent, Skill, tool
from src.transport.base import BaseTransport
from src.transport.web import WebTransport, WebFork
from src.transport.web.fork import file_response
from src.transport.web.server import WebTransportServer
from src.memory.memory import Memory
from src.transport.dashboard.files import FilesAPI
from src.transport.dashboard.git import GitAPI
from src.transport.dashboard.sandbox_proxy import SandboxProxy
from src.transport.dashboard.watcher import WatcherPool

log = logging.getLogger(__name__)


class _LogHandler(logging.Handler):
    """Process-wide stdlib log handler — fan-out to per-fork dashboards.
    Агента находит по стеку вызовов. Ничьи записи идут во все дашборды категорией global.
    Без активного фока с этим id запись игнорируется."""
    _instances: dict[str, "DashboardFork"] = {}
    _installed: "logging.Handler | None" = None
    _task_started_by = contextvars.ContextVar("task_started_by", default=None)

    def __init__(self):
        super().__init__()
        self._loop = asyncio.get_running_loop()

        # У новой задачи и потока свой стек, запустившего в нём нет. Поэтому запоминаем его при запуске:
        # для задачи — в её контексте, для потока — аргументом в его стеке. Читает _find_agent_id.
        def create_task(loop, coro, context=None):
            if context is None:
                context = contextvars.copy_context()
                context.run(self._task_started_by.set, self._find_agent_id())
            return asyncio.Task(coro, loop=loop, context=context)

        def run_in_thread(thread_started_by, func, *args):
            return func(*args)

        run_in_executor = self._loop.run_in_executor
        self._loop.run_in_executor = lambda executor, func, *args: run_in_executor(
            executor, run_in_thread, self._find_agent_id(), func, *args)
        self._loop.set_task_factory(create_task)

    @classmethod
    def _find_agent_id(cls) -> str | None:
        """id агента, с которого началась работа: самый верхний в стеке вызовов.
        Нет его в стеке — тот, кто запустил эту задачу или поток."""
        agent_id = None
        started_by = cls._task_started_by.get()
        frame = sys._getframe()
        while frame:
            started_by = frame.f_locals.get("thread_started_by", started_by)
            agent = cls._agent_of(frame.f_locals.get("self"))
            if agent and agent.id:  # у временных агентов памяти id пустой
                agent_id = agent.id.split(":")[0]  # субагент "a:sub" пишет в дашборд родителя
            frame = frame.f_back
        return agent_id or started_by

    @staticmethod
    def _agent_of(owner) -> "Agent | None":
        """Агент того, чей метод в стеке: он сам — агент, форк или транспорт, либо хранит кого-то из них."""
        if owner is None:
            return None
        try:
            fields = object.__getattribute__(owner, "__dict__")  # getattr у чужого объекта выполнил бы его код
            for known in (owner, fields.get("agent"), fields.get("fork"), fields.get("transport")):
                if isinstance(known, Agent):
                    return known
                if isinstance(known, WebFork):
                    return known.ref_agent
                if isinstance(known, BaseTransport):
                    return known.agent
        except Exception:  # чужой или недосозданный объект; ронять create_task из-за него нельзя
            return None

    def _category(self, name: str) -> str:
        if name.startswith(("src.memory", "memory")):
            return "memory"
        if name.startswith(("aiogram", "src.transport", "httpx", "uvicorn", "asyncssh",
                            "google_genai", "sentence_transformers", "huggingface_hub")):
            return "transport"
        return "agent"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            agent_id = self._find_agent_id()
            if agent_id is None:
                category, forks = "global", list(self._instances.values())
            else:
                category, forks = self._category(record.name), [self._instances.get(agent_id)]
            if not any(forks) or self._loop.is_closed():
                return
            record.agent_id = agent_id
            text = self.format(record)
            event = {"type": "log", "category": category, "level": record.levelname, "text": text}
            # Defer coroutine creation into the closure so a loop that's
            # already shutting down doesn't leave an un-awaited coroutine
            # behind ("RuntimeWarning: coroutine ... was never awaited").
            for fork in forks:
                self._loop.call_soon_threadsafe(
                    lambda fork=fork: asyncio.ensure_future(fork.send(event, replay=True))
                )
        except Exception:
            self.handleError(record)


class DashboardSkill(Skill):
    """Per-agent skill with dashboard-only knowledge: open_tab tool and
    web-hosting context prompt. Reaches the shared fork via `transport.fork`."""

    def __init__(self, transport: "DashboardTransport"):
        self.transport = transport
        super().__init__()

    async def get_context_prompt(self, user_text: str = "") -> str:
        fork = self.transport.fork
        if not fork.ref_agent.sandbox:
            return ""
        url = await fork.get_url("")
        return (
            f"Базовый URL песочницы: {url}. Допиши к нему:\n"
            "/~<абсолютный путь> — файл, например /~/workspace/index.html. "
            ".py выполняется как CGI: request.{method,path,query,headers,cookies,body}, "
            "header(name, value) для заголовков ответа, print() для тела.\n"
            "/~/workspace/.public/… открыт всем без пароля — клади туда только то, что можно показать всем.\n"
            "/web-hook — POST придёт тебе сообщением.\n"
            "/sandbox/PORT/ — прокси HTTP(S) и WebSocket к 127.0.0.1:PORT в контейнере."
        )

    @tool("Открыть вкладку дашборда или переключиться на неё и обновить. "
          "URI: /<path> (файл), git:<path> (diff/log/status), git-show:<repo>:<ref>:<file>, "
          "git-blame:<path>, url:<полный URL> (iframe), logs.")
    async def open_tab(self, uri: str) -> str:
        try:
            await self.transport.fork.send_targeted({"type": "open_tab", "uri": uri})
        except RuntimeError as e:
            return f"Не получилось: {e}"
        return f"Открыта вкладка {uri}"


class DashboardFork(WebFork):
    """Per-agent.id fork: chat + logs + IDE-like file/git/web-hosting/sandbox-proxy.
    Mounted под /{agent_id}/dashboard/."""

    prefix = "/dashboard"

    _WEB_INDEX_NAMES = ("index.html", "index.htm", "index.py")

    def __init__(self, ref_agent):
        self._proxy = SandboxProxy(self)
        self._files = FilesAPI(self)
        self._git = GitAPI(self)
        self._watchers = WatcherPool(self._files)
        self._default_root: str | None = None
        super().__init__(ref_agent)
        # Singleton stdlib log handler — install once, register fork in
        # _instances so emit() can route by agent id.
        if _LogHandler._installed is None:
            handler = _LogHandler()
            handler.setFormatter(logging.Formatter("%(asctime)s %(name)s - %(levelname)s - %(message)s"))
            logging.getLogger().addHandler(handler)
            _LogHandler._installed = handler
        _LogHandler._instances[ref_agent.id] = self

    def cleanup(self):
        _LogHandler._instances.pop(self.ref_agent.id, None)
        super().cleanup()

    @property
    def default_root(self) -> str:
        if self._default_root is None:
            sandbox = self.ref_agent.sandbox
            self._default_root = sandbox.workspace_dir if sandbox \
                else os.path.join(self.ref_agent.memory.memory_dir, "workspace")
            os.makedirs(self._default_root, exist_ok=True)
        return self._default_root

    # ─── routes ────────────────────────────────────────────────────────────

    def register_routes(self):
        self._files.register()
        self._git.register()
        # Все методы — для CGI (.py) скриптов могут понадобиться POST/PUT/etc.
        # Не-.py файлы вне GET отвечают 405 внутри хендлера.
        for m in ("get", "post", "put", "patch", "delete", "options", "head"):
            self.register_route(m, "/~/{filepath:path}", self._serve_sandbox_fs, public=self._is_public)
        self.register_route("post", "/web-hook", self._web_hook)
        self.register_route("get", "/api/origins", self._origins)
        self.register_route("get", "/api/context", self._context)
        # Reverse-tunnel proxy for ports bound inside the sandbox container.
        # Tunnel endpoint must be registered before the generic /sandbox/{port}
        # proxy so its static path wins over path-capture routing.
        # /sandbox-tunnel — control-канал воркера в контейнере. Cookie он
        # приложить не может, поэтому гейтится секретным токеном в URL (минтится
        # в SandboxProxy, отдаётся воркеру в _worker_url). auth=False тут значит
        # «не cookie-auth», а не «без auth»: токен проверяется в handle_tunnel.
        # Без него любой клиент через туннель стал бы воркером и собирал куки жертвы.
        self.register_route("websocket", "/sandbox-tunnel/{token}", self._proxy.handle_tunnel, auth=False)
        # Браузерная сторона — обычный cookie-auth (у браузера cookie есть); иначе
        # внешний клиент через туннель делал бы SSRF к любому порту контейнера.
        self.register_route("websocket", "/sandbox/{port:int}/{filepath:path}", self._proxy.handle_ws)
        for m in ("get", "post", "put", "patch", "delete", "options", "head"):
            self.register_route(m, "/sandbox/{port:int}/{filepath:path}", self._proxy.handle_http)
        super().register_routes()

    def _is_public(self, path_params: dict) -> bool:
        """Путь /~/… открыт без пароля, если и после `..` и симлинков он внутри /workspace/.public."""
        sandbox = self.ref_agent.sandbox
        if not sandbox:
            return False
        host_path = sandbox.resolve_path("/" + path_params["filepath"].rstrip("/"))
        return host_path is not None and self.safe_path(sandbox.resolve_path("/workspace/.public"), host_path) is not None

    async def _serve_sandbox_fs(self, filepath: str, request: Request):
        sandbox = self.ref_agent.sandbox
        if not sandbox:
            return Response("No sandbox", status_code=404)
        container_path = "/" + filepath.rstrip("/")
        host_path = sandbox.resolve_path(container_path)
        if host_path is None:
            return Response("Not allowed", status_code=403)
        path = Path(host_path)
        if path.is_dir():
            raw_path = request.scope["raw_path"]
            if not raw_path.endswith(b"/"):
                query = request.scope["query_string"]
                location = raw_path + b"/" + (b"?" + query if query else b"")
                return RedirectResponse(location.decode("utf-8"), status_code=308)
            for name in self._WEB_INDEX_NAMES:
                cand = path / name
                if cand.is_file():
                    path = cand
                    container_path = container_path.rstrip("/") + "/" + name
                    break
            else:
                return Response("Not found", status_code=404)
        if not path.is_file():
            return Response("Not found", status_code=404)
        if path.suffix == ".py":
            return await self._proxy.handle_cgi(container_path, request)
        if request.method != "GET":
            return Response("Method not allowed", status_code=405)
        mime = self._MIME.get(path.suffix.lstrip("."), "text/plain")
        # Медиа отдаём с настоящим типом: бинарник под text/plain браузер не играет, а скачивает.
        # Остальное по-прежнему text/plain — .md/.csv с «родным» типом тоже ушли бы в загрузку.
        guessed = mimetypes.guess_type(path.name)[0] or ""
        if path.suffix.lstrip(".") not in self._MIME and guessed.startswith(("video/", "audio/", "image/")):
            mime = guessed
        headers = {"Cache-Control": "no-store"} if path.suffix.lstrip(".") in self._MIME else {}
        # для html тянем кодировку из meta
        if mime == "text/html":
            data = path.read_bytes()
            m = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', data[:4096], re.I)
            charset = m.group(1).decode("ascii", errors="ignore") if m else None
            headers["Content-Type"] = f"text/html; charset={charset}" if charset else "text/html"
            return Response(data, headers=headers)
        return file_response(path, request, media_type=mime, headers=headers)

    async def _origins(self):
        """Наши адреса: дома (local) и через туннель (external; None, если туннель не настроен). Дашборд спрашивает один раз
        при загрузке: ссылку на любой из них открывает через тот, на котором открыт сам, а «Copy URL» отдаёт внешний."""
        return JSONResponse({"local": WebTransportServer.local_url(), "external": WebTransportServer.tunnel_url()})

    async def _context(self, thread_id: str = ""):
        """Из чего состоит контекст модели в треде — для панели «Контекст»: тулы и системный промпт по скиллам,
        история по типам записей. Токены — оценка по длине текста, как Memory считает память."""
        agent = await Agent.get(self.ref_agent.id, thread_id)
        user_text = agent.memory.last_user_query()
        tools, prompts, history = [], [], {}
        for skill in agent.skills:
            name = type(skill).__name__
            tools_text = ""
            for decl in skill.get_tools():
                fn = decl["function"]
                extra = await skill.get_tool_prompt(fn["name"])
                parameters = json.dumps(fn.get("parameters") or {}, ensure_ascii=False, indent=2)
                tools_text += f"## {fn['name']}\n{fn['description']}\n{extra}\n{parameters}\n\n"
            prompt = await skill.get_context_prompt(user_text)
            tools.append({"title": name, "text": tools_text, "tokens": Memory.count_text_tokens(tools_text)})
            prompts.append({"title": name, "text": prompt, "tokens": Memory.count_text_tokens(prompt)})
        for turn in agent.memory._turns:
            content = turn.get("content") or ""
            if isinstance(content, list):
                content = "\n".join(block.get("text", "") if block.get("type") == "text" else "[картинка]"
                                    for block in content if isinstance(block, dict))
            calls = [f'{call["function"]["name"]}({call["function"].get("arguments") or ""})'
                     for call in turn.get("tool_calls") or ()]
            kind = {"user": "Пользователь", "assistant": "Модель"}.get(turn.get("role")) or f"Результаты {turn.get('name')}"
            group = history.setdefault(kind, {"title": kind, "text": "", "tokens": 0})
            group["text"] += "\n".join(filter(None, [content, *calls])) + "\n\n"
            group["tokens"] += Memory.count_tokens([turn])  # картинки — как в памяти
        sections = {"Тулы": tools, "Системный промпт": prompts, "История": list(history.values())}
        return JSONResponse([
            {"title": title, "items": sorted((item for item in items if item["text"]), key=lambda item: -item["tokens"])}
            for title, items in sections.items()
        ])

    async def _web_hook(self, request: Request):
        body = (await request.body()).decode()
        text = f"[web-hook] {body}"
        await self.send({
            "type": "transport", "method": "inject_message",
            "thread_id": "", "text": text,
        }, replay=True)
        if "" not in self.transports:
            await Agent.get(self.ref_agent.id, "")
        await self.transports[""].process_message(
            content_parts=[{"type": "text", "text": text}],
            trigger_answer=True,
        )
        return Response("ok")

    # ─── ws extensions ─────────────────────────────────────────────────────

    async def ws_handle_message(self, msg: dict, ws=None):
        await self._watchers.ws_handle_message(msg, ws)
        await super().ws_handle_message(msg, ws)

    def on_ws_close(self, ws):
        self._watchers.on_ws_close(ws)


class DashboardTransport(WebTransport):
    """Thin BaseTransport adapter — owns DashboardSkill (per-agent), spawns
    a DashboardFork on first set_agent of a given agent.id."""

    _fork_cls = DashboardFork

    def create_fork(self, agent):
        return DashboardFork(ref_agent=agent)

    def get_skills(self):
        return [*super().get_skills(), DashboardSkill(self)]

"""Singleton-ish HTTP-сервер для WebTransport: один FastAPI/uvicorn на процесс,
общий auth-middleware, опциональный sish-tunnel.

Конфигурируется через `WebTransportServer.start(config)` из main.py до создания
любых WebTransport-инстансов. Дальше первый WebTransport.set_agent через
`WebTransportServer.ensure_server()` лениво поднимает uvicorn.

WebTransport-инстансы регистрируют свои URL через `register_route` (с refcount
по url, чтоб одни и те же fork-уровневые роуты делил несколько инстансов
одного форка)."""

import asyncio, base64, contextlib, hashlib, hmac, inspect, logging, os, platform, re, secrets, sys
from datetime import date, timedelta
from urllib.parse import urlparse

from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from starlette.routing import Match

log = logging.getLogger(__name__)


_MEDIA_CHUNK = 2 * 1024 * 1024
_MEDIA_EXT = (".mp4", ".m4a", ".mov", ".webm", ".mkv", ".mp3", ".wav", ".flac", ".ogg", ".opus", ".aac")


def _media_ranges(app):
    """На Range-запрос к медиафайлу отдаём не больше _MEDIA_CHUNK: 206 с Content-Range короче запрошенного (RFC 9110
    так позволяет), плеер браузера сам дозапрашивает дальше. Chrome просит видео до конца файла и, поставив его на паузу,
    перестаёт читать ответ, не закрывая: по HTTP/1.1 такое видео держит одно из 6 соединений браузера на адрес, и
    несколько видео на паузе вешают весь дашборд (редактор шортсов держит три). Короткий ответ дочитывается в буфер
    плеера, запрос кончается. Замер 03.11: 8 видео на паузе — мелкие запросы ждали до 8 с, с нарезкой и 30 видео — 4 мс."""
    async def media_ranges(scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "GET" and scope["path"].lower().endswith(_MEDIA_EXT):
            hh = []
            for k, v in scope["headers"]:
                if k == b"range":
                    m = re.fullmatch(rb"\s*bytes=(\d+)-(\d*)\s*", v)
                    if m:
                        a = int(m.group(1)); e = a + _MEDIA_CHUNK - 1
                        if not m.group(2) or int(m.group(2)) > e:
                            v = b"bytes=%d-%d" % (a, e)
                hh.append((k, v))
            scope = dict(scope, headers=hh)
        await app(scope, receive, send)
    return media_ranges


class WebTransportServer:
    _app: FastAPI | None = None
    _port: int = 8765
    _password_hash: str = ""
    # Параметры туннеля — из конфига, пишутся в start(). Пустой домен — туннель не настроен.
    _sish_domain: str = ""
    _sish_port: int = 2222
    _sish_key: str = ""
    _sish_subdomain: str = ""
    _spawn_locks: dict[str, asyncio.Lock] = {}
    # agent-rpc токен: HMAC(_secret_seed, agent_id|password_hash). Seed случайный на процесс — после рестарта
    # токены прежнего процесса недействительны, чужой агент вычислить токен не может.
    _secret_seed: bytes | None = None
    _server = None  # uvicorn.Server — для тестов которым нужно остановить процесс

    @classmethod
    def agent_token(cls, agent_id: str) -> str:
        if cls._secret_seed is None:
            cls._secret_seed = secrets.token_bytes(32)
        msg = f"{agent_id}|{cls._password_hash}".encode()
        return hmac.new(cls._secret_seed, msg, hashlib.sha256).hexdigest()[:32]

    @classmethod
    def register_route(cls, method: str, url: str, handler, auth: bool = True,
                       asset_route: bool = False, public=None):
        """public — функция path_params → bool: открыт ли этот запрос без пароля."""
        if method == "websocket" and auth:
            handler = cls._with_ws_auth(handler)
        getattr(cls._app, method)(url)(handler)
        route = cls._app.router.routes[-1]
        route._asset_route = asset_route  # см. _is_public_request
        route._public = public
        return route

    @classmethod
    def remove_route(cls, route):
        try: cls._app.router.routes.remove(route)
        except ValueError: pass

    @classmethod
    def _is_public_request(cls, request) -> bool:
        """Открыт ли запрос без пароля — решает обслуживающий его роут:
        - credential-free статик-ассет: путь с asset-расширением И роут объявил
          asset_route=True. Так исключение остаётся на статик-роутах WebFork
          (_static/_manifest) и не распространяется на data-роуты
          (dashboard /~/*.json, /sandbox/*.js, /uploads/*.png);
        - путь, который открыла функция роута public(path_params)."""
        for route in cls._app.router.routes:
            match, child_scope = route.matches(request.scope)
            if match == Match.FULL:
                if getattr(route, "_asset_route", False) and \
                        request.url.path.endswith((".js", ".json", ".svg", ".png", ".ico")):
                    return True
                public = getattr(route, "_public", None)
                return bool(public and public(child_scope["path_params"]))
        return False

    @classmethod
    def _with_ws_auth(cls, handler):
        async def secured(*args, **kwargs):
            # HTTP-middleware на WS-handshake не запускается — auth дублируется тут.
            ws = next(v for v in (*args, *kwargs.values()) if isinstance(v, WebSocket))
            if not cls._same_origin(ws.headers):
                await ws.close(code=4403)
                return
            if not cls._ct_eq(ws.cookies.get("auth"), cls._password_hash):
                await ws.close(code=4401)
                return
            await handler(*args, **kwargs)
        # Сохраняем сигнатуру хендлера, чтобы FastAPI прокинул path-параметры
        # (port/filepath у sandbox-прокси), а не только ws.
        secured.__signature__ = inspect.signature(handler)
        return secured

    @staticmethod
    def _ct_eq(a: str | None, b: str | None) -> bool:
        """Constant-time сравнение секретов (None/empty-safe)."""
        return bool(a) and bool(b) and secrets.compare_digest(a, b)

    @staticmethod
    def _same_origin(headers) -> bool:
        """CSRF/WS-hijack guard. Кука auth — samesite=none, т.е. браузер шлёт её
        кросс-сайтово; поэтому отдельно сверяем, что Origin совпадает с Host, на
        котором обслужен запрос (same-origin — работает и за sish-туннелем, и на
        localhost, без хардкода домена). Origin нет → non-browser клиент, CSRF к
        нему неприменим (чужой куки у него нет), пропускаем. Браузер всегда шлёт
        Origin на WS-handshake и на кросс-сайтовый POST, так что атака отсекается."""
        origin = headers.get("origin")
        if not origin:
            return True
        return urlparse(origin).netloc == headers.get("host")

    @classmethod
    def _make_auth_token(cls, day: date = None) -> str:
        d = day or date.today()
        return hashlib.sha256(f"{d.isoformat()}{cls._password_hash}".encode()).hexdigest()[:16]

    @classmethod
    def _check_auth_token(cls, token: str) -> bool:
        today = date.today()
        return cls._ct_eq(token, cls._make_auth_token(today)) or \
               cls._ct_eq(token, cls._make_auth_token(today - timedelta(days=1)))

    @classmethod
    def local_url(cls, path: str = "") -> str:
        return f"http://localhost:{cls._port}{path}"

    @classmethod
    def tunnel_url(cls, path: str = "") -> str | None:
        """Внешний адрес — из конфига туннеля (поддомен + домен sish), а не от живого подключения: он один и тот же,
        пока туннель лежит и когда поднимется. None — туннель не настроен."""
        if not cls._sish_domain:
            return None
        return f"https://{cls._sish_subdomain}.{cls._sish_domain}:8443{path}"

    @classmethod
    async def _start_tunnel(cls):
        """Start SSH tunnel via sish using asyncssh. Returns the connection."""
        import asyncssh
        key = asyncssh.import_private_key(cls._sish_key)
        conn = await asyncssh.connect(
            cls._sish_domain, cls._sish_port, known_hosts=None, client_keys=[key], username="tunnel",
            keepalive_interval=15, keepalive_count_max=4,
        )
        # Force IPv4 — the v6 connect hangs for ~2s before fail
        await conn.forward_remote_port(cls._sish_subdomain, 80, "127.0.0.1", cls._port)
        log.info("[tunnel] %s -> localhost:%d", cls.tunnel_url(), cls._port)
        return conn

    @classmethod
    async def get_url(cls, path: str = "", host: str | None = None, scheme: str = "http") -> str:
        """Адрес, по которому нас открывать: через туннель, если он настроен, иначе локальный.
        host/scheme — для адреса хоста изнутри контейнера (ws к agent-rpc и sandbox-tunnel)."""
        if host is not None:
            return f"{scheme}://{host}:{cls._port}{path}"
        return cls.tunnel_url(path) or cls.local_url(path)

    @classmethod
    async def get_auth_url(cls, path: str = "") -> str:
        """Как get_url, но дописывает ?token=... если в конфиге задан пароль —
        для шеринга в Telegram WebApp итд."""
        url = await cls.get_url(path)
        if cls._password_hash:
            sep = "&" if "?" in url else "?"
            url += f"{sep}token={cls._make_auth_token()}"
        return url

    @classmethod
    def start(cls, config: dict):
        """Поднимает uvicorn-сервер процесса. Должен вызываться один раз из
        main.py до создания WebTransport-инстансов."""
        if cls._app is not None:
            return
        cls._port = config.get("port", 8765)
        cls._password_hash = config.get("password_hash", "")
        cls._sish_domain = config.get("sish_domain", "")
        cls._sish_port = config.get("sish_port", 2222)
        cls._sish_key = config.get("sish_key", "")
        # platform.node() (hostname), а не uuid.getnode() (MAC) — последний
        # на машине с кучей виртуальных адаптеров меняется между ребутами.
        machine = f"{platform.node()}:{os.path.abspath(sys.argv[0])}"
        cls._sish_subdomain = config.get("sish_subdomain") or "web-" + hashlib.sha1(machine.encode()).hexdigest()[:6]
        loop = asyncio.get_running_loop()
        cls._app = FastAPI()

        _REALM = "SlonAgent"
        _401 = Response(status_code=401, headers={"WWW-Authenticate": f'Basic realm="{_REALM}"'})
        _NO_PASSWORD = PlainTextResponse(
            "No password configured. Set password_hash in config.", status_code=503,
        )

        def _lazy_spawn(app):
            async def lazy_spawn(scope, receive, send):
                if scope["type"] in ("http", "websocket"):
                    m = re.match(r"^/([^/]+)/", scope.get("path", ""))
                    if m and (agent_id := m.group(1)) != "main":
                        from agent import Agent
                        lock = cls._spawn_locks.setdefault(agent_id, asyncio.Lock())
                        async with lock:
                            try:
                                await Agent.get(agent_id, "")
                            except Exception:
                                log.exception("[lazy-spawn] failed for %s", agent_id)
                await app(scope, receive, send)
            return lazy_spawn
        cls._app.add_middleware(_media_ranges)

        @cls._app.middleware("http")
        async def auth_middleware(request: Request, call_next):
            if not cls._password_hash:
                return _NO_PASSWORD
            # CSRF: state-changing запрос с чужого Origin отвергаем до auth, чтобы
            # авто-сабмит формы со стороннего сайта (/web-hook, dashboard POST) не
            # прошёл на куке. Безопасные методы и same-origin — мимо.
            if request.method not in ("GET", "HEAD", "OPTIONS") and not cls._same_origin(request.headers):
                return PlainTextResponse("cross-origin request rejected", status_code=403)
            # Credential-free static assets (bundle .js, manifest, icons) are
            # public — browsers fetch them without a cookie, else PWA install /
            # bookmarklet break. Scoped to routes that opt in (asset_route=True);
            # data routes stay gated. The bare entry path has no asset extension,
            # so it still 401s and triggers the Basic-auth prompt.
            if cls._is_public_request(request):
                return await call_next(request)
            # Cookie from a previous successful auth.
            if cls._ct_eq(request.cookies.get("auth"), cls._password_hash):
                return await call_next(request)
            # Daily token in query string (for Telegram WebApp etc).
            token = request.query_params.get("token", "")
            if token and cls._check_auth_token(token):
                response = await call_next(request)
                response.set_cookie(
                    "auth", cls._password_hash,
                    max_age=30 * 24 * 3600,
                    httponly=True, secure=True, samesite="none", path="/",
                )
                return response
            auth = request.headers.get("authorization", "")
            if auth.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth[6:]).decode()
                    password = decoded.split(":", 1)[1]
                    if cls._ct_eq(hashlib.sha256(password.encode()).hexdigest(), cls._password_hash):
                        response = await call_next(request)
                        response.set_cookie(
                            "auth", cls._password_hash,
                            max_age=30 * 24 * 3600,
                            httponly=True, secure=True, samesite="none", path="/",
                        )
                        return response
                except Exception:
                    pass
            return _401

        cls._app.add_middleware(_lazy_spawn)

        @cls._app.get("/")
        async def root():
            return RedirectResponse("/main/dashboard/")

        # /agent-rpc/{agent_id}/{token} — единственный agent-rpc эндпоинт на процесс.
        from src.transport.web.agent_rpc import handle_agent_rpc, refresh_rpc_url

        @cls._app.websocket("/agent-rpc/{agent_id}/{token}")
        async def _agent_rpc(ws: WebSocket, agent_id: str, token: str):
            if not cls._ct_eq(token, cls.agent_token(agent_id)):
                await refresh_rpc_url(agent_id)
                await ws.close(code=4401)
                return
            await handle_agent_rpc(agent_id, ws)

        async def _run():
            import uvicorn
            uv_config = uvicorn.Config(
                cls._app,
                host="0.0.0.0",
                port=cls._port,
                ws="wsproto",
                # Вложения (голос/фото/файлы) идут base64 внутри одного WS-сообщения;
                # дефолтные 16 МиБ рвали соединение (1009) на WAV длиннее ~2 мин.
                ws_max_size=100 * 1024 * 1024,
                log_config=None,
            )
            server = uvicorn.Server(uv_config)
            server.install_signal_handlers = lambda: None
            server.capture_signals = lambda: contextlib.nullcontext()
            cls._server = server
            log.info("WebTransportServer: http://localhost:%d", cls._port)
            await server.serve()

        logging.getLogger("asyncssh").setLevel(logging.WARNING)
        logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

        loop.call_soon_threadsafe(lambda: asyncio.create_task(_run()))

        if cls.tunnel_url():
            async def _tunnel():
                # Ретраи без конца: первые MAX_FAILS подряд — каждые 5 с (сетевые
                # мерцания), дальше — раз в 5 минут. Успешный коннект сбрасывает
                # счётчик. Раньше после 5 неудач тоннель сдавался навсегда — 3.10.2026
                # сбой сети на хосте убил его на сутки, лечилось только рестартом.
                fails, MAX_FAILS = 0, 5
                tunnel_conn = None
                while True:
                    try:
                        tunnel_conn = await cls._start_tunnel()
                        fails = 0
                    except Exception as e:
                        fails += 1
                        delay = 5 if fails < MAX_FAILS else 300
                        log.warning("Tunnel start failed (%d), retry in %ds: %s", fails, delay, e)
                        await asyncio.sleep(delay)
                        continue
                    try:
                        await tunnel_conn.wait_closed()
                    except Exception as e:
                        log.warning("Tunnel watcher error: %s", e)
                    log.warning("Tunnel closed: %s", cls.tunnel_url())
                    await asyncio.sleep(5)
            loop.call_soon_threadsafe(asyncio.create_task, _tunnel())

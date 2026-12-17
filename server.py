"""A single-origin desktop UI. No file browsing, CORS or arbitrary Git operations."""
import json
import os
import queue
import select
import socket
import time
import sys
import threading
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, Request, build_opener

import ai_connect
from updater import UpdateManager
import scanner
from scanner import ScanError, detect_project
from state_store import (Board, Busy, Locked, ROOT, SYNC_DEFAULTS, add_project, auto_bind_projects, default_data_root,
                         empty_state, load_config, project_list, public_project, public_sync, remove_project, render,
                         render_requirements, render_weekly_report, safe, update_project, validate_project_id, view)
from sync_engine import (MAX_BYTES, BackgroundSync, NoRedirect, SyncClient, cancel_browser_login, expire_session, import_remote_project,
                         list_remote_projects, login, logout, poll_browser_login, save_sync_config, server_status,
                         start_browser_login, sync_all, sync_config, sync_project, test_connection, updated_options)

STATIC = {
    "/": ("static/index.html", "text/html; charset=utf-8"),
    "/board.css": ("static/board.css", "text/css; charset=utf-8"),
    "/board.js": ("static/board.js", "text/javascript; charset=utf-8"),
    "/favicon.ico": ("assets/app.ico", "image/x-icon"),
}


def mcp_info(root):
    # Only the application and its resources directory can supply executables.
    candidates = (base / "runtime" / "python" / "python.exe" for base in (ROOT, ROOT.parent))
    python = next((str(path) for path in candidates if path.is_file()), sys.executable)
    script = str(ROOT / "mcp_server.py")
    command = f'"{python}" "{script}"'
    if root != ROOT:
        command += f' --data-dir "{root}"'
    prompt = (f"请在当前 AI 客户端为我注册名为 release-board 的用户级 MCP 服务，"
              f"使用 stdio 方式，启动命令为 {command}，然后验证工具列表。")
    return dict(ok=True, pythonPath=python, scriptPath=script, command=command, prompt=prompt)


class LocalEventHub:
    """Use bounded per-reader queues. Writers never wait on the network."""
    def __init__(self):
        self.lock = threading.RLock()
        self.subscribers = set()
        self.closed = False

    def subscribe(self):
        with self.lock:
            reader = queue.Queue(maxsize=32)
            if self.closed:
                reader.put_nowait(None)
            else:
                self.subscribers.add(reader)
            return reader

    def unsubscribe(self, reader):
        with self.lock:
            self.subscribers.discard(reader)

    def broadcast(self, event):
        with self.lock:
            for reader in self.subscribers:
                if reader.full():
                    try:
                        reader.get_nowait()
                    except queue.Empty:
                        pass
                reader.put_nowait(event)

    def close(self):
        with self.lock:
            self.closed = True
            self.broadcast(None)
            self.subscribers.clear()


class BoardServer(ThreadingHTTPServer):
    def stop_background(self):
        self.hub.close()

    def shutdown(self):
        self.stop_background()
        super().shutdown()

    def server_close(self):
        self.stop_background()
        super().server_close()


def file_stamp(path):
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size
    except OSError:
        return None


def git_watch_paths(repo):
    """Read gitdir pointers only when a checkout or its HEAD changes."""
    marker = Path(repo) / ".git"
    git = common = marker
    try:
        if marker.is_file():
            git = (marker.parent / marker.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")).resolve()
            common = (git / (git / "commondir").read_text(encoding="utf-8").strip()).resolve()
        paths = [git / "HEAD", common / "packed-refs", common / "refs/heads"]
        if git != marker:
            paths.append(marker)
        head = paths[0].read_text(encoding="utf-8").strip()
        if head.startswith("ref: refs/heads/") and ".." not in head:
            paths.append(common / head[5:])
        return paths
    except (OSError, ValueError):
        return [marker, git / "HEAD", common / "packed-refs", common / "refs/heads"]


def event_opener(coordinator):
    # Keep the connecting phase short. Register the socket before reading HTTP
    # headers so even a buffering proxy can't hold up logout or desktop shutdown.
    class StreamSocket:
        def connect(self):
            super().connect()
            coordinator.cloud_socket = self.sock
            self.sock.settimeout(40)
            if coordinator.stop.is_set() or coordinator.reconnect.is_set():
                self.close()
                raise ConnectionAbortedError

    class Plain(StreamSocket, HTTPConnection):
        pass

    class Secure(StreamSocket, HTTPSConnection):
        pass

    class Events(HTTPHandler, HTTPSHandler):
        def http_open(self, request):
            return self.do_open(Plain, request)

        def https_open(self, request):
            return self.do_open(Secure, request)

    return build_opener(NoRedirect(), ProxyHandler({}), Events())


def sse_events(response):
    event, data, size = "", [], 0
    while raw := response.readline(MAX_BYTES + 1):
        size += len(raw)
        if size > MAX_BYTES:
            raise ValueError("事件过大。")
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if event in ("ready", "update") and data:
                yield event, json.loads("\n".join(data))
            event, data, size = "", [], 0
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())


class RealtimeCoordinator:
    """Own polling and stream lifetimes independently of browser visibility."""
    interval = 2.5
    fallback = 20

    def __init__(self, server, enabled):
        self.server = server
        self.root = server.root
        self.hub = server.hub
        self.stop = threading.Event()
        self.reconnect = threading.Event()
        self.cloud_socket = None
        self.options = None
        self.threads = []
        self.active = enabled
        self.connected = False
        self.devices = []
        self.last_event = None
        self.stamps = {}
        self.refs = {}
        self.due = {}
        self.check = threading.Event()
        self.bind = True
        self.settings = None

    def status(self):
        with self.hub.lock:
            return dict(onlineDevices=self.devices, realtime=dict(active=self.active, connected=self.connected,
                                                                  lastEventAt=self.last_event))

    def notify(self, key=None, *, kind="project"):
        with self.hub.lock:
            self.last_event = scanner.now()
            self.hub.broadcast(dict(type=kind, projectId=key, at=self.last_event, **self.status()))

    def start(self):
        if self.active:
            self.inspect(initial=True)
            for target in (self.watch, self.listen, self.reconcile):
                thread = threading.Thread(target=target, daemon=True, name="board-" + target.__name__)
                self.threads.append(thread)
                thread.start()

    def interrupt(self):
        self.reconnect.set()
        sock = self.cloud_socket
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        if self.stop.is_set():
            return
        self.active = False
        self.stop.set()
        self.interrupt()
        self.check.set()
        for thread in self.threads:
            thread.join(timeout=6)

    def configure(self, settings):
        sync = settings.get("sync", SYNC_DEFAULTS)
        options = sync if sync["enabled"] and sync["token"] and sync["serverUrl"] else None
        if self.active and options != self.options:
            self.options = options
            self.connected, self.devices = False, []
            self.interrupt()
            self.notify(kind="presence")

    def listen(self):
        opener = event_opener(self)
        delay = 2
        while not self.stop.is_set():
            self.reconnect.clear()
            if self.stop.is_set():
                return
            options = self.options
            if not options:
                self.reconnect.wait()
                continue
            try:
                request = Request(options["serverUrl"] + "/api/events", headers={
                    "Authorization": "Bearer " + options["token"], "Accept": "text/event-stream",
                    "X-Board-Device-Name": quote(options["deviceName"] or socket.gethostname(), safe="")})
                with opener.open(request, timeout=5) as response:
                    if self.reconnect.is_set() or self.stop.is_set():
                        continue
                    if response.headers.get_content_type() != "text/event-stream":
                        raise ValueError
                    for event, payload in sse_events(response):
                        if self.stop.is_set() or options != self.options:
                            break
                        devices = payload["onlineDevices"]
                        if not isinstance(devices, list) or not all(isinstance(d, dict) and
                                                                    isinstance(d.get("deviceName"), str) for d in devices):
                            raise ValueError
                        self.connected = True
                        delay = 2
                        self.devices = devices
                        self.notify(kind="presence")
                        if event == "ready":
                            self.remote(options, payload["projects"], complete=bool(options["username"]))
                        elif payload["type"] == "project":
                            self.remote(options, [dict(id=payload["projectId"], versionToken=payload["versionToken"])])
            except HTTPError as exc:
                exc.close()
                if exc.code == 401 and self.options == options and not self.stop.is_set():
                    self.expired(options)
            except (OSError, ValueError, HTTPException, TypeError, KeyError, Busy, AttributeError, RecursionError):
                pass
            finally:
                self.cloud_socket = None
                if self.connected:
                    self.connected = False
                    self.devices = []
                    self.notify(kind="presence")
            if self.reconnect.wait(delay):
                delay = 2
            else:
                delay = min(delay * 2, 30)

    def expired(self, options):
        if self.options == options and expire_session(self.root, options):
            self.options = None
            self.devices = []
            self.interrupt()
            self.notify(kind="presence")

    def remote(self, options, projects, *, complete=False):
        """Use version tokens to avoid echoing a notification to its sender."""
        settings = load_config(self.root)
        if settings.get("sync") != options:
            return
        local = {p["id"]: p for p in settings["projects"]}
        for row in projects:
            if self.stop.is_set() or self.options != options:
                return
            try:
                key = validate_project_id(row["id"])
                item = local.pop(key, None)
                if item is None:
                    if (key not in settings.get("deferredImports", [])
                            and not (self.root / "data" / key / "state.json").exists()):
                        result = import_remote_project(self.root, key, expected_sync=options)
                        if result["ok"]:
                            self.bind = True
                            self.check.set()
                            self.notify(key)
                elif item["syncEnabled"]:
                    board = Board(self.root, settings, project=key)
                    state = board.read()
                    dirty = state.get("syncedVersionToken") != state["versionToken"]
                    missing_origin = item["repoPath"] and not item.get("repoFingerprint") and not row.get("repoFingerprint")
                    if (dirty or (missing_origin and scanner.repo_fingerprint(item["repoPath"]))
                            or not row.get("versionToken") or state.get("remoteVersionToken") != row["versionToken"]):
                        self.server.cloud.submit(board, pull_only=True)
            except (ValueError, KeyError, OSError, Busy, TypeError):
                continue
        if complete:
            for item in local.values():
                if item["syncEnabled"] and not self.stop.is_set():
                    self.server.cloud.submit(Board(self.root, settings, project=item["id"]))

    def reconcile(self):
        deadline = time.monotonic() + self.fallback
        while not self.stop.is_set():
            self.check.clear()
            if self.stop.is_set():
                break
            try:
                periodic = time.monotonic() >= deadline
                if periodic:
                    deadline = time.monotonic() + self.fallback
                if self.bind or periodic:
                    self.bind = False
                    for board in auto_bind_projects(self.root):
                        self.server.cloud.submit(board)
                        self.notify(board.id)
                options = self.options
                if periodic and options and not self.stop.is_set():
                    client = SyncClient(options, timeout=5)
                    if not self.connected and options["username"]:
                        heartbeat = client.heartbeat()
                        if heartbeat.get("status") == 401:
                            self.expired(options)
                            continue
                        if heartbeat.get("ok") and options == self.options and not self.connected:
                            self.devices = heartbeat["onlineDevices"]
                            self.notify(kind="presence")
                    response = client.list_remote_projects()
                    if response["ok"]:
                        self.remote(options, response["projects"], complete=True)
                    elif response.get("status") == 401:
                        self.expired(options)
            except (OSError, KeyError, TypeError, ValueError, Busy):
                pass
            self.check.wait(max(0, deadline - time.monotonic()))

    def changed(self, key, paths):
        stamps = tuple(file_stamp(p) for p in paths)
        previous = self.stamps.get(key)
        self.stamps[key] = stamps
        return previous is not None and stamps != previous

    def inspect(self, *, initial=False):
        config_changed = self.changed("config", [self.root / "config.json"])
        if initial or config_changed or self.settings is None:
            self.settings = (self.server.settings if self.server.settings is not None and
                             not (self.root / "config.json").is_file() else load_config(self.root))
            self.configure(self.settings)
            if not initial:
                self.notify()
                self.bind = True
                self.check.set()
        db = scanner.t3_directory() / "statev2.sqlite"
        sessions = self.changed("sessions", [db, db.with_name(db.name + "-wal")])
        if sessions and any(not p["repoPath"] for p in self.settings["projects"]):
            self.bind = True
            self.check.set()
        for item in self.settings["projects"]:
            key, repo = item["id"], item["repoPath"]
            path = self.root / "data" / key / "state.json"
            if self.changed(("state", key), [path]):
                self.notify(key)
                if item["syncEnabled"] and self.options:
                    board = Board(self.root, self.settings, project=key)
                    state = board.read()
                    if state.get("syncedVersionToken") != state["versionToken"]:
                        self.server.cloud.submit(board)
            if not repo:
                continue
            if repo not in self.refs:
                self.refs[repo] = git_watch_paths(repo)
            git = self.changed(("git", repo), self.refs[repo])
            if git:
                self.refs[repo] = git_watch_paths(repo)
                self.changed(("git", repo), self.refs[repo])
            if git or sessions:
                # Account for time already elapsed since the filesystem write.
                stamps = self.stamps[("git", repo) if git else "sessions"]
                age = time.time() - max((s[0] / 1e9 for s in stamps if s), default=0)
                wait = max(0, (2 if git else 1.5) - max(0, age))
                self.due[key] = (time.monotonic() + wait, git or self.due.get(key, (0, False))[1])

    def watch(self):
        tick = time.monotonic() + self.interval
        while not self.stop.is_set():
            try:
                if time.monotonic() >= tick:
                    tick = time.monotonic() + self.interval
                    self.inspect()
                for key, (due, git) in list(self.due.items()):
                    if time.monotonic() < due:
                        continue
                    del self.due[key]
                    try:
                        board = Board(self.root, project=key)
                        if git:
                            board.refresh(fetch=False, include_azure=False)
                        else:
                            before = board.read()["versionToken"]
                            if board.refresh_sessions()["versionToken"] == before:
                                continue
                        self.server.cloud.submit(board)
                        self.notify(key)
                    except Busy:
                        self.due[key] = (time.monotonic() + .5, git)
                    except (ValueError, scanner.ScanError, OSError, KeyError):
                        continue
            except (OSError, KeyError, ValueError, Busy):
                self.settings = None
            deadline = min([tick, *(t for t, _ in self.due.values())])
            self.stop.wait(max(0, deadline - time.monotonic()))


class LocalServer(BoardServer):
    def stop_background(self):
        self.coordinator.close()
        self.cloud.close()
        super().stop_background()


class BaseHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if sys.stderr is not None:
            super().log_message(fmt, *args)

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def stream(self, reader, ready, authorized=None):
        """The caller subscribes before reading its snapshot, outside all network writes."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()

        def send(event, payload):
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode())
            self.wfile.flush()

        send("ready", ready)
        ping = time.monotonic() + 25
        while not self.server.hub.closed:
            try:
                event = reader.get(timeout=min(1, max(0, ping - time.monotonic())))
            except queue.Empty:
                # Detect FIN promptly even on an otherwise quiet board.
                if select.select([self.connection], [], [], 0)[0]:
                    break
                if time.monotonic() < ping:
                    continue
                if authorized and not authorized():
                    break
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                ping = time.monotonic() + 25
            else:
                if event is None or (authorized and not authorized()):
                    break
                send("update", event)

    def reply(self, data, status=200, content_type="application/json; charset=utf-8", *, cookies=()):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "object-src 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(data)


class Handler(BaseHandler):
    def log_message(self, fmt, *args):
        # A status probe can include an operator-supplied URL in the query string.
        if not getattr(self, "path", "").startswith("/api/sync/"):
            super().log_message(fmt, *args)

    def reply(self, data, status=200, *args, **kwargs):
        if self.command == "POST" and status == 200:
            route = urlsplit(self.path).path
            if route.startswith(("/api/projects/", "/api/sync/")) and not route.endswith(("/detect", "/test")):
                if route.endswith(("/config", "/login", "/setup", "/logout", "/poll")):
                    self.server.coordinator.configure(load_config(self.server.root))
                if not route.endswith("/poll") or data.get("sync"):
                    self.server.coordinator.notify()
        super().reply(data, status, *args, **kwargs)

    def sync_reply(self, result, options=None):
        if result.get("status") == 401 and options is not None:
            expire_session(self.server.root, options)
        self.reply(result, 200 if result["ok"] else result.get("status", 400))

    def saved(self, board, model):
        self.server.coordinator.notify(board.id)
        if board.sync_enabled:
            self.server.cloud.submit(board)
        if "versionToken" in model:
            model.update(self.server.coordinator.status())
        self.reply(model)

    def handle_request(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if (self.headers.get_all("Host") != [host] or self.headers.get_all("Origin", []) not in ([], ["http://" + host])
                or self.headers.get_all("Sec-Fetch-Site", []) not in ([], ["same-origin"], ["none"])):
            return self.reply({"error": "仅允许本机同源访问。"}, 403)
        url = urlsplit(self.path)
        route = url.path
        if self.command == "GET" and route in STATIC:
            filename, content_type = STATIC[route]
            return self.reply((ROOT / filename).read_bytes(), content_type=content_type)
        root = self.server.root
        settings = self.server.settings
        if settings is None or (root / "config.json").is_file():
            settings = load_config(root)
        query = parse_qs(url.query, keep_blank_values=True)
        if any(len(values) != 1 for values in query.values()):
            raise ValueError("查询参数不能重复。")
        project = query.get("project", [None])[0]
        options = settings.get("sync", SYNC_DEFAULTS)
        if self.command == "GET":
            if route == "/api/events":
                reader = self.server.hub.subscribe()
                try:
                    return self.stream(reader, dict(self.server.coordinator.status(), serverTime=scanner.now()))
                finally:
                    self.server.hub.unsubscribe(reader)
            if route == "/api/projects/discover":
                return self.reply(dict(ok=True, projects=scanner.discover_t3_projects()))
            if route == "/api/auth/status":
                return self.reply(dict(mode="local", authenticated=True))
            if route == "/api/app/update-check":
                return self.reply(self.server.updates.check(options))
            if route == "/api/ai/clients":
                return self.reply(ai_connect.clients(root, mcp_info(root)))
            if route == "/api/mcp-info":
                return self.reply(mcp_info(root))
            if route == "/api/health":
                tokens = {p["id"]: Board(root, settings, project=p["id"]).read()["versionToken"]
                          for p in settings["projects"]}
                default = settings["defaultProjectId"]
                return self.reply(dict(ok=True, pid=os.getpid(), port=self.server.server_port,
                                       defaultProjectId=default, projectTokens=tokens, versionToken=tokens.get(default, "0")))
            if route == "/api/projects":
                return self.reply(project_list(settings))
            if route == "/api/config":
                return self.reply(dict(project_list(settings), sync=public_sync(settings), port=settings["port"]))
            if route == "/api/sync/config":
                return self.reply(dict(sync_config(root, settings, project), **self.server.coordinator.status()))
            if route == "/api/sync/server-status":
                return self.reply(server_status(query.get("serverUrl", [""])[0]))
            if route == "/api/sync/devices":
                return self.sync_reply(SyncClient(options).account("devices"), options)
            if route == "/api/sync/remote-projects":
                return self.sync_reply(list_remote_projects(options), options)
            if route == "/api/state":
                if not settings["projects"] and project is None:
                    return self.reply(dict(view(empty_state()), empty=True, projectId=None, projectName=None,
                                           mode="local", sync=public_sync(settings), **self.server.coordinator.status(),
                                           azureEnabled=False, staleDays=settings["staleDays"]))
                return self.reply(dict(Board(root, settings, project=project).model(), **self.server.coordinator.status()))
            exports = {"/api/export-summary": render, "/api/export-requirements": render_requirements,
                       "/api/export-weekly": render_weekly_report}
            if route in exports:
                board = Board(root, settings, project=project)
                options = {"days": int(query.get("days", ["7"])[0])} if route == "/api/export-weekly" else {}
                text = exports[route](view(board.read()), **options)
                return self.reply(text.encode("utf-8"), content_type="text/plain; charset=utf-8")
        else:
            if self.headers.get_content_type() != "application/json":
                return self.reply({"error": "需要 JSON 请求。"}, 415)
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                return self.reply({"error": "请求长度无效。"}, 413)
            body = json.loads(self.rfile.read(size).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("请求必须是 JSON 对象。")
            if route == "/api/app/update-install":
                if body or not self.server.update_key or self.headers.get("X-Board-Update") != self.server.update_key:
                    return self.reply(dict(ok=False, error="请从桌面应用发起更新。"), 403)
                return self.reply(self.server.updates.install(options))
            if route == "/api/ai/connect":
                if body.keys() - {"clients"}:
                    raise ValueError("请选择 AI 客户端。")
                return self.reply(ai_connect.connect(root, mcp_info(root), body.get("clients")))
            if route == "/api/sync/browser-login/start":
                return self.sync_reply(start_browser_login(self.server, body))
            if route == "/api/sync/browser-login/poll":
                return self.sync_reply(poll_browser_login(self.server, body))
            if route == "/api/sync/browser-login/cancel":
                return self.reply(cancel_browser_login(self.server, body.get("loginId")))
            if route in ("/api/sync/login", "/api/sync/setup", "/api/sync/logout"):
                cancel_browser_login(self.server)
            if route in ("/api/sync/login", "/api/sync/setup"):
                return self.sync_reply(login(root, body, setup=route == "/api/sync/setup"))
            if route == "/api/sync/logout":
                return self.reply(logout(root))
            if route in ("/api/sync/password", "/api/sync/devices/revoke"):
                action = route.removeprefix("/api/sync/")
                fields = {"currentPassword", "newPassword"} if action == "password" else {"id"}
                if body.keys() != fields:
                    raise ValueError("账号请求参数无效。")
                return self.sync_reply(SyncClient(options).account(action, body), options)
            if route == "/api/projects/detect":
                if body.keys() != {"repoPath"}:
                    raise ValueError("请提供仓库路径。")
                return self.reply(detect_project(body["repoPath"]))
            if route == "/api/projects/add":
                project_info = add_project(root, body)
                if project_info["syncEnabled"] and options.get("token") and project_info["repoPath"]:
                    self.server.cloud.submit(Board(root, project=project_info["id"]))
                return self.reply(project_info)
            if route in ("/api/projects/update", "/api/projects"):
                if project is not None and project != body.get("id"):
                    raise ValueError("项目选择不一致。")
                if body.keys() == {"id", "syncEnabled"}:
                    save_sync_config(root, {"projects": [body]})
                    return self.reply(body)
                board = update_project(root, body)
                return self.saved(board, public_project(board.config))
            if route == "/api/projects/delete":
                if body.keys() not in ({"id"}, {"project"}):
                    raise ValueError("请提供要移除的项目 ID。")
                return self.reply(remove_project(root, body.get("id", body.get("project"))))
            if route.startswith("/api/sync/") and "projectId" in body:
                if "project" in body:
                    raise ValueError("项目选择不能重复。")
                body["project"] = body.pop("projectId")
            if "project" in body:
                selected = body.pop("project")
                if not isinstance(selected, str) or (project is not None and project != selected):
                    raise ValueError("项目选择无效或不一致。")
                project = selected
            if route == "/api/sync/config":
                return self.reply(save_sync_config(root, body, project))
            if route == "/api/sync/test":
                return self.reply(test_connection(updated_options(settings, body.get("sync", body))))
            if route == "/api/sync/import":
                return self.sync_reply(import_remote_project(root, body.get("id", project)), options)
            if route == "/api/sync/now":
                if body.keys() - {"all"} or type(body.get("all", False)) is not bool or (body.get("all") and project):
                    raise ValueError("请选择单个项目或全部项目。")
                if body.get("all"):
                    return self.reply(sync_all(root, settings))
                return self.reply(sync_project(Board(root, settings, project=project)))
            board = Board(root, settings, project=project)
            if route == "/api/sessions/sync":
                if body.keys() != {"sessions"}:
                    raise ValueError("请提供 sessions 数组。")
                return self.saved(board, board.sync_sessions(body["sessions"]))
            if route == "/api/refresh":
                if body.keys() - {"fetch", "azure"} or any(type(v) is not bool for v in body.values()):
                    raise ValueError("fetch 和 azure 必须为布尔值。")
                return self.saved(board, board.refresh(fetch=body.get("fetch", True), include_azure=body.get("azure", True)))
            if route in ("/api/branches/annotate", "/api/prod/annotate"):
                group = "branches" if route == "/api/branches/annotate" else "prodItems"
                return self.saved(board, board.annotate(group, body.pop("key", None), body, by="user", existing=True))
            if route == "/api/requirements/create":
                return self.saved(board, board.create_requirement(body, by="user"))
            if route == "/api/requirements/update":
                return self.saved(board, board.update_requirement(body.pop("id", None), body, by="user"))
            if route == "/api/requirements/delete":
                if body.keys() != {"id"}:
                    raise ValueError("删除需求时只需提供需求编号。")
                return self.saved(board, board.delete_requirement(body["id"]))
        return self.reply({"error": "未找到请求的资源。"}, 404)

    def do_GET(self):
        try:
            self.handle_request()
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except (Busy, Locked) as exc:
            self.reply({"error": str(exc)}, 409)
        except ScanError as exc:
            self.reply({"error": safe(str(exc))}, 503)
        except (ValueError, UnicodeError) as exc:
            self.reply({"error": safe(str(exc))}, 400)
        except OSError as exc:
            self.reply({"error": exc.args[0] if len(exc.args) == 1 else "本机文件读写失败。"}, 500)

    do_POST = do_GET


def runtime_port(configured):
    value = os.environ.get("RELEASE_BOARD_PORT", "").strip()
    if not value:
        return configured
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise ValueError("RELEASE_BOARD_PORT must be an integer between 1 and 65535.")
    return int(value)


def create_server(board=None, port=None, *, root=None, realtime=True):
    root = board.root if board else Path(root or default_data_root()).resolve()
    settings = board.settings if board else load_config(root)
    port = runtime_port(settings["port"]) if port is None else port
    server = LocalServer(("127.0.0.1", port), Handler)
    server.root = root
    server.hub = LocalEventHub()
    server.coordinator = RealtimeCoordinator(server, realtime)
    server.cloud = BackgroundSync(server.coordinator.notify)
    server.update_key = os.environ.get("RELEASE_BOARD_UPDATE_KEY")
    server.updates = UpdateManager(os.environ.get("RELEASE_BOARD_APP_EXE") if os.name == "nt" and server.update_key else None)
    server.pending_browser_login = None
    server.browser_login_lock = threading.Lock()
    # Only an explicitly injected in-memory board needs a fallback configuration.
    server.settings = settings if board and not (root / "config.json").is_file() else None
    server.coordinator.start()
    return server


def watch_installer_stop(server):
    """Let a per-user Windows upgrade drain HTTP requests without exposing a stop API."""
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.restype = ctypes.c_void_p
    handle = kernel.CreateEventW(None, True, False, f"Local\\ReleaseBoard-Stop-{os.getpid()}")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())

    def wait():
        event = ctypes.c_void_p(handle)
        try:
            if kernel.WaitForSingleObject(event, -1) == 0:
                server.shutdown()
        finally:
            kernel.CloseHandle(event)

    server.daemon_threads = False
    threading.Thread(target=wait, daemon=True).start()


if __name__ == "__main__":
    with create_server() as server:
        if os.name == "nt":
            watch_installer_stop(server)
        if sys.stdout is not None:
            print(json.dumps(dict(ready=True, host=server.server_address[0], port=server.server_port)), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.server_close()

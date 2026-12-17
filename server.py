"""A single-origin desktop UI. No file browsing, CORS or arbitrary Git operations."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from scanner import ScanError, detect_project
from state_store import (Board, Busy, Locked, ROOT, SYNC_DEFAULTS, add_project, default_data_root,
                         empty_state, load_config, project_list, public_project, public_sync, remove_project, render,
                         render_requirements, render_weekly_report, safe, update_project, view)
from sync_engine import (BackgroundSync, SyncClient, cancel_browser_login, expire_session, import_remote_project,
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


class BaseHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if sys.stderr is not None:
            super().log_message(fmt, *args)

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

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

    def sync_reply(self, result, options=None):
        if result.get("status") == 401 and options is not None:
            expire_session(self.server.root, options)
        self.reply(result, 200 if result["ok"] else result.get("status", 400))

    def saved(self, board, model):
        if board.sync_enabled:
            self.server.cloud.submit(board)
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
            if route == "/api/auth/status":
                return self.reply(dict(mode="local", authenticated=True))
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
                return self.reply(sync_config(root, settings, project))
            if route == "/api/sync/server-status":
                return self.reply(server_status(query.get("serverUrl", [""])[0]))
            if route == "/api/sync/devices":
                return self.sync_reply(SyncClient(options).account("devices"), options)
            if route == "/api/sync/remote-projects":
                return self.sync_reply(list_remote_projects(options), options)
            if route == "/api/state":
                if not settings["projects"] and project is None:
                    return self.reply(dict(view(empty_state()), empty=True, projectId=None, projectName=None,
                                           mode="local", sync=public_sync(settings),
                                           azureEnabled=False, staleDays=settings["staleDays"]))
                return self.reply(Board(root, settings, project=project).model())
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
                return self.reply(add_project(root, body))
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
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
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


def create_server(board=None, port=None, *, root=None):
    root = board.root if board else Path(root or default_data_root()).resolve()
    settings = board.settings if board else load_config(root)
    port = runtime_port(settings["port"]) if port is None else port
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.root = root
    server.cloud = BackgroundSync()
    server.pending_browser_login = None
    server.browser_login_lock = threading.Lock()
    # Only an explicitly injected in-memory board needs a fallback configuration.
    server.settings = settings if board and not (root / "config.json").is_file() else None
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

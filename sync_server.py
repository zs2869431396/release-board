"""Single-tenant, self-hosted Release Board sync and browser API."""
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import scanner
from server import BaseHandler, STATIC
from state_store import (ROOT, Busy, annotate_entry, append_requirement, delete_requirement, edit_requirement,
                         empty_state, exclusive, find_requirement, normalize_config, render, render_requirements,
                         render_weekly_report, validate_project_id, view, write_json)
from sync_engine import (MAX_BYTES, board_state, merge_project_state, scrub_project_payload, select,
                         validate_payload)

SESSION_TTL = 7 * 24 * 3600
COOKIE = "board_session"
SYNC_PREFIX = "/api/sync/project/"


def project_info(state):
    project = dict(id=state["projectId"], name=state.get("projectName", state["projectId"]),
                   qaBranch=state.get("qaBranch", "origin/qa"), mainBranch=state.get("mainBranch", "origin/main"))
    normalize_config(dict(defaultProjectId=project["id"], projects=[dict(project, repoPath="")]))
    return project


def summary(state):
    devices = [select(device, ("deviceId", "deviceName", "syncedAt"))
               for device in state["deviceSnapshots"].values()]
    return dict(project_info(state), updatedAt=state["updatedAt"], requirementCount=len(state["requirements"]),
                devices=devices, versionToken=state["versionToken"])


class CloudStore:
    """Serialize index and project transactions across threads and processes."""
    def __init__(self, directory, token):
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = self.root / ".projects.lock"
        self.index = self.root / "projects.json"
        self.token = token
        # Recover an interrupted index update from the authoritative project files.
        with exclusive(self.lock):
            projects = [summary(self.read(p.parent.name)) for p in sorted(self.root.glob("*/state.json"))]
            if projects or self.index.exists():
                self.write_index(projects)

    def path(self, key):
        path = self.root / validate_project_id(key) / "state.json"
        if path.resolve() != path:
            raise ValueError("项目目录无效。")
        return path

    def read(self, key):
        return json.loads(self.path(key).read_text(encoding="utf-8"))

    def projects(self):
        if not self.index.exists():
            return []
        return json.loads(self.index.read_text(encoding="utf-8"))["projects"]

    def write_index(self, projects):
        write_json(self.index, dict(projects=sorted(projects, key=lambda p: p["id"])))

    def save(self, state):
        key = state["projectId"]
        path = self.path(key)
        project = project_info(state)
        state.update(projectName=project["name"], qaBranch=project["qaBranch"], mainBranch=project["mainBranch"],
                     updatedAt=scanner.now(), versionToken=str(time.time_ns()))
        validate_payload(state, key)
        if len(json.dumps(state, ensure_ascii=False).encode("utf-8")) > MAX_BYTES - 1024:
            raise ValueError("项目快照过大。")
        projects = [row for row in self.projects() if row["id"] != key]
        projects.append(summary(state))
        path.parent.mkdir(exist_ok=True)
        write_json(path, state)
        self.write_index(projects)
        return state

    def sync(self, key, payload):
        incoming = scrub_project_payload(payload, sync={"token": self.token})
        validate_payload(incoming, key)
        snapshots = incoming["deviceSnapshots"]
        if snapshots and set(snapshots) != {payload.get("deviceId")}:
            raise ValueError("只允许写入本设备快照。")
        previous = self.read(key) if self.path(key).exists() else {}
        incoming["projectId"] = key
        incoming.pop("updatedAt", None)
        merged = merge_project_state(previous, incoming)
        return self.save(merged)

    def create(self, body):
        key = validate_project_id(body.get("id"))
        if self.path(key).exists():
            raise ValueError("项目已存在。")
        return self.sync(key, dict(projectId=key, projectName=body.get("name", key),
                                   **select(body, ("qaBranch", "mainBranch"))))

    def model(self, shared):
        projects = self.projects()
        state = board_state(shared) if shared else empty_state()
        active = state.get("projectId")
        return dict(view(state), mode="cloud", projects=projects, activeProjectId=active, projectId=active,
                    empty=not projects, azureEnabled=False, staleDays=7,
                    syncStatus=dict(enabled=True, lastSyncedAt=shared.get("updatedAt"), lastSyncError=None))

    def edit(self, shared, method, route, body):
        state = board_state(shared)
        device = dict(deviceId="cloud", deviceName="Cloud")
        if route in ("/api/entry", "/api/branches/annotate") and method in ("POST", "PATCH"):
            key = body.pop("key", None) or body.pop("branch", None)
            annotate_entry(state, "branches", key, body)
        elif route in ("/api/requirements", "/api/requirements/create") and method == "POST":
            append_requirement(state, body, "user", device)
        elif route.startswith("/api/requirements/"):
            key = route.removeprefix("/api/requirements/")
            if method == "POST" and key in ("update", "delete"):
                method, key = ("PATCH" if key == "update" else "DELETE"), body.pop("id", None)
            if method == "DELETE" and not body:
                delete_requirement(state, key)
            elif method == "PATCH":
                edit_requirement(state, find_requirement(state, key), body, "user", device=device)
            else:
                raise ValueError("需求操作无效。")
        else:
            raise FileNotFoundError
        project = project_info(shared)
        clean = scrub_project_payload(state, project, {"token": self.token})
        return self.model(self.save(merge_project_state({}, clean)))


class CloudHandler(BaseHandler):
    def log_message(self, fmt, *args):
        # Request targets, including query parameters, can contain private identifiers.
        pass

    def matches(self, value):
        return isinstance(value, str) and hmac.compare_digest(value.encode(), self.server.token)

    def bearer(self):
        headers = self.headers.get_all("Authorization", [])
        return len(headers) == 1 and headers[0].startswith("Bearer ") and self.matches(headers[0][7:])

    def sign(self, message):
        return hmac.new(self.server.token, message.encode(), hashlib.sha256).hexdigest()

    def authenticated_cookie(self):
        try:
            jar = SimpleCookie(self.headers.get("Cookie", ""))
            message, signature = jar[COOKIE].value.rsplit(".", 1)
            expiry, nonce = message.split(".")
            return (int(expiry) > time.time() and bool(nonce)
                    and hmac.compare_digest(self.sign(message), signature))
        except (CookieError, ValueError, TypeError, KeyError):
            return False

    def https(self):
        return self.server.cookie_secure or self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def cookie(self, clear=False):
        message = f"{int(time.time()) + SESSION_TTL}.{secrets.token_hex(16)}"
        value = "" if clear else message + "." + self.sign(message)
        attrs = f"; Path=/; HttpOnly; SameSite=Lax; Max-Age={0 if clear else SESSION_TTL}"
        return COOKIE + "=" + value + attrs + ("; Secure" if self.https() else "")

    def same_origin(self):
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return False
        scheme = "https" if self.https() else "http"
        origins = self.headers.get_all("Origin", [])
        referers = self.headers.get_all("Referer", [])
        if len(origins) > 1 or len(referers) > 1 or not (origins or referers):
            return False
        for value in origins + referers:
            url = urlsplit(value)
            if url.scheme != scheme or url.netloc.lower() != hosts[0].lower() or url.username is not None:
                return False
        return True

    def login(self, body):
        now, ip = time.monotonic(), self.client_address[0]
        with self.server.login_lock:
            failures = self.server.failures
            for address in list(failures):
                failures[address] = [t for t in failures[address] if t > now - 300]
                if not failures[address]:
                    del failures[address]
            if len(failures.get(ip, [])) >= 10:
                status = 429
            elif self.matches(body.get("token")):
                status = 200
            else:
                failures.setdefault(ip, []).append(now)
                status = 401
        if status == 200:
            return self.reply(dict(ok=True, authenticated=True), cookie=self.cookie())
        self.reply(dict(ok=False, error="登录尝试过多。" if status == 429 else "令牌无效。"), status)

    def body(self, limit):
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1 or self.headers.get("Transfer-Encoding"):
            raise ValueError("请求头无效。")
        size = int(lengths[0]) if lengths else 0
        if not 0 <= size <= limit:
            raise OverflowError
        if not size:
            return {}
        if self.headers.get_content_type() != "application/json":
            raise ValueError("需要 JSON 请求。")
        body = json.loads(self.rfile.read(size).decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError("请提供 JSON 对象。")
        return body

    def static(self, route):
        if route.startswith("/static/"):
            route = route.removeprefix("/static")
        if route == "/index.html":
            route = "/"
        if route in STATIC:
            filename, mime = STATIC[route]
            return self.reply((ROOT / filename).read_bytes(), content_type=mime)
        if route.startswith("/assets/"):
            target = (ROOT / route[1:]).resolve()
            if target.is_relative_to(ROOT / "assets") and target.is_file() and ":" not in route:
                mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                return self.reply(target.read_bytes(), content_type=mime)
        raise FileNotFoundError

    def handle_request(self):
        url = urlsplit(self.path)
        route, method = unquote(url.path), self.command
        if method == "GET":
            if route == "/healthz":
                return self.reply(dict(ok=True, mode="cloud", service="release-board-sync"))
            if not route.startswith("/api/"):
                return self.static(route)
            if route == "/api/auth/status":
                return self.reply(dict(mode="cloud", authenticated=self.bearer() or self.authenticated_cookie()))
        if method == "POST" and route == "/api/auth/login":
            if (self.headers.get("Origin") or self.headers.get("Referer")) and not self.same_origin():
                return self.reply(dict(error="来源无效。"), 403)
            return self.login(self.body(65536))
        sync = route.startswith("/api/sync/")
        if not self.bearer():
            if sync or not self.authenticated_cookie():
                return self.reply(dict(ok=False, error="需要登录。"), 401)
            if method != "GET" and not self.same_origin():
                return self.reply(dict(ok=False, error="需要同源请求。"), 403)
        if method == "POST" and route == "/api/auth/logout":
            return self.reply(dict(ok=True, authenticated=False), cookie=self.cookie(clear=True))
        body = self.body(MAX_BYTES if sync else 65536) if method != "GET" else {}
        query = parse_qs(url.query, keep_blank_values=True)
        if any(len(v) != 1 for v in query.values()):
            raise ValueError("查询参数重复。")
        store = self.server.store
        with exclusive(store.lock):
            result = self.dispatch(store, route, {k: v[0] for k, v in query.items()}, body)
        if isinstance(result, str):
            return self.reply(result.encode(), content_type="text/plain; charset=utf-8")
        return self.reply(result)

    def dispatch(self, store, route, query, body):
        method = self.command
        if route.startswith(SYNC_PREFIX) and method in ("POST", "GET"):
            key = validate_project_id(route.removeprefix(SYNC_PREFIX))
            state = store.sync(key, body) if method == "POST" else store.read(key)
            return dict(ok=True, merged=state, serverTime=scanner.now())
        projects = store.projects()
        default = projects[0]["id"] if projects else None
        if method == "GET" and route in ("/api/sync/projects", "/api/projects"):
            return dict(ok=True, projects=projects, defaultProjectId=default, staleDays=7)
        if route == "/api/projects" and method == "POST":
            return dict(ok=True, project=summary(store.create(body)))
        if route == "/api/health" and method == "GET":
            tokens = {p["id"]: p["versionToken"] for p in projects}
            return dict(ok=True, projectTokens=tokens, defaultProjectId=default, versionToken=tokens.get(default, "0"))
        ids = [source.pop(k) for source in (query, body) for k in ("project", "projectId") if k in source]
        if ids and (not all(ids) or len(set(ids)) != 1):
            raise ValueError("项目选择无效。")
        key = ids[0] if ids else default
        if not key and route == "/api/state" and method == "GET":
            return store.model({})
        if not key:
            raise FileNotFoundError
        shared = store.read(key)
        if method == "GET" or (method == "POST" and route in ("/api/refresh", "/api/report/weekly")):
            model = store.model(shared)
            if route in ("/api/state", "/api/refresh"):
                return model
            if route == "/api/requirements":
                return dict(requirements=model["requirements"])
            if route.startswith("/api/requirements/"):
                return find_requirement(model, route.removeprefix("/api/requirements/"))
            if route == "/api/entry":
                return dict(entries=model["entries"])
            if route in ("/api/report/weekly", "/api/export-weekly"):
                report = render_weekly_report(model, int(query.get("days", body.get("days", 7))))
                return dict(report=report) if route == "/api/report/weekly" else report
            if route == "/api/export-summary":
                return render(model)
            if route == "/api/export-requirements":
                return render_requirements(model)
            raise FileNotFoundError
        return store.edit(shared, method, route, body)

    def do_GET(self):
        try:
            self.handle_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except FileNotFoundError:
            self.reply(dict(ok=False, error="未找到项目或资源。"), 404)
        except Busy:
            self.reply(dict(ok=False, error="项目繁忙，请重试。"), 409)
        except OverflowError:
            self.reply(dict(ok=False, error="请求过大。"), 413)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            self.reply(dict(ok=False, error="请求或快照无效。"), 400)
        except OSError:
            self.reply(dict(ok=False, error="存储操作失败。"), 500)

    do_POST = do_PATCH = do_DELETE = do_GET


def create_server(host=None, port=None, *, data_dir=None, token=None, cookie_secure=None):
    token = (os.environ.get("SYNC_TOKEN", "") if token is None else token).strip()
    if len(token) < 16:
        raise ValueError("SYNC_TOKEN must contain at least 16 characters.")
    host = host or os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "18421")) if port is None else port
    store = CloudStore(data_dir or os.environ.get("DATA_DIR", "./cloud-data"), token)
    server = ThreadingHTTPServer((host, port), CloudHandler)
    server.store = store
    server.token = token.encode()
    server.cookie_secure = os.environ.get("COOKIE_SECURE") == "1" if cookie_secure is None else cookie_secure
    server.login_lock = threading.Lock()
    server.failures = {}
    return server


if __name__ == "__main__":
    try:
        with create_server() as server:
            server.serve_forever()
    except ValueError as exc:
        raise SystemExit(str(exc))
    except KeyboardInterrupt:
        pass

"""Single-tenant, self-hosted Release Board sync and browser API."""
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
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

SESSION_TTL = 30 * 24 * 3600
DEVICE_TTL = 90 * 24 * 3600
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


class AuthError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def username(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{2,40}", value.strip()):
        raise AuthError(400, "账号名需为 2–40 个英文字母、数字、点、短横线或下划线。")
    return value.strip()


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), iterations=200_000).hex()


def owner(name, password):
    name = username(name)
    if not isinstance(password, str) or not 6 <= len(password) <= 128:
        raise AuthError(400, "密码长度需为 6–128 个字符。")
    salt = secrets.token_hex(16)
    return dict(username=name, salt=salt, passwordHash=password_hash(password, salt))


def device_field(value, default):
    if not isinstance(value, str) or len(value) > 128 or re.search(r"[\x00-\x1f\ud800-\udfff]", value):
        raise AuthError(400, "设备信息无效。")
    return value.strip() or default


class Account:
    """One transaction under the store lock. Reload even when another process owns the last write."""
    def __init__(self, path, *, initialize=False):
        self.path = path
        self.now = int(time.time())
        if initialize and not path.exists():
            self.data = dict(user=None, signingSecret=secrets.token_hex(32), generation=1, sessions=[], browsers={})
        else:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        self.user = self.data["user"]
        self.sessions = [s for s in self.data["sessions"] if s["expiresAt"] > self.now]
        self.browsers = {key: expiry for key, expiry in self.data["browsers"].items() if expiry > self.now}
        self.current = None
        self.browser = None
        self.legacy = False

    def save(self):
        self.data.update(user=self.user, sessions=self.sessions, browsers=self.browsers)
        write_json(self.path, self.data)

    def bootstrap(self):
        name, password = os.environ.get("ADMIN_USERNAME"), os.environ.get("ADMIN_PASSWORD")
        if not self.user and name and password:
            try:
                self.user = owner(name, password)
            except AuthError as exc:
                raise ValueError(str(exc)) from None
            self.save()
        elif not self.path.exists():
            self.save()

    def verify(self, password):
        return (self.user and isinstance(password, str) and 6 <= len(password) <= 128
                and hmac.compare_digest(password_hash(password, self.user["salt"]), self.user["passwordHash"]))

    def sign(self, message):
        return hmac.new(bytes.fromhex(self.data["signingSecret"]), message.encode(), hashlib.sha256).hexdigest()

    def new_cookie(self):
        expiry = self.now + SESSION_TTL
        self.browser = secrets.token_hex(16)
        self.browsers[self.browser] = expiry
        message = f"{expiry}.{self.data['generation']}.{self.browser}"
        return message + "." + self.sign(message)

    def authenticate(self, headers, fallback):
        values = headers.get_all("Authorization", [])
        if values:
            if len(values) != 1 or not values[0].startswith("Bearer "):
                return False
            token = values[0][7:].encode()
            if fallback and hmac.compare_digest(token, fallback.encode()):
                self.legacy = True
                return True
            digest = hashlib.sha256(token).hexdigest()
            for session in self.sessions:
                if hmac.compare_digest(digest, session["tokenHash"]):
                    self.current = session
                    # A local rename travels with the next authenticated request, including a device listing.
                    name = unquote(headers.get("X-Board-Device-Name", ""))
                    name = device_field(name, session["deviceName"])
                    if session["lastSeenAt"] < self.now or name != session["deviceName"]:
                        session.update(lastSeenAt=self.now, deviceName=name)
                        self.save()
                    return True
            return False
        try:
            jar = SimpleCookie(headers.get("Cookie", ""))
            message, signature = jar[COOKIE].value.rsplit(".", 1)
            expiry, generation, nonce = message.split(".")
            if (self.user and self.browsers.get(nonce) == int(expiry)
                    and self.data["generation"] == int(generation)
                    and hmac.compare_digest(self.sign(message), signature)):
                self.browser = nonce
                return True
        except (CookieError, ValueError, TypeError, KeyError):
            pass
        return False

    def revoke(self, session):
        self.sessions.remove(session)
        self.browsers.pop(session["browser"], None)

    def login(self, body, setup):
        password = body.get("password")
        if setup:
            if self.user:
                raise AuthError(409, "此服务器已有账号，请直接登录。")
            self.user = owner(body.get("username"), password)
        else:
            name = username(body.get("username"))
            if not self.verify(password) or name.lower() != self.user["username"].lower():
                raise AuthError(401, "账号或密码不正确。")
        if type(body.get("issueToken", False)) is not bool:
            raise AuthError(400, "设备登录选项无效。")
        result = dict(ok=True, authenticated=True, username=self.user["username"])
        cookie = self.new_cookie()
        if body.get("issueToken"):
            device = device_field(body.get("deviceId", ""), secrets.token_hex(16))
            name = device_field(body.get("deviceName", ""), "桌面设备")
            for old in list(self.sessions):
                if old["deviceId"] == device:
                    self.revoke(old)
            token = "rbdev_" + secrets.token_urlsafe(32)
            self.sessions.append(dict(id=secrets.token_hex(16), deviceId=device, deviceName=name,
                                      tokenHash=hashlib.sha256(token.encode()).hexdigest(),
                                      browser=self.browser, createdAt=self.now,
                                      lastSeenAt=self.now, expiresAt=self.now + DEVICE_TTL))
            result["token"] = token
        self.save()
        return result, cookie

    def manage(self, method, route, body):
        if method == "POST" and route == "/api/auth/logout":
            if self.current:
                self.revoke(self.current)
            self.browsers.pop(self.browser, None)
            self.save()
            return dict(ok=True, authenticated=False), ""
        if self.legacy or not self.user:
            raise AuthError(403, "请使用账号登录后管理设备。")
        if method == "POST" and route == "/api/auth/password":
            if not self.verify(body.get("currentPassword")):
                raise AuthError(400, "当前密码不正确。")
            self.user = owner(self.user["username"], body.get("newPassword"))
            self.data["generation"] += 1
            self.browsers.clear()
            self.sessions = [self.current] if self.current else []
            cookie = self.new_cookie() if self.browser else None
            self.save()
            return dict(ok=True), cookie
        if method == "GET" and route == "/api/auth/devices":
            fields = ("id", "deviceId", "deviceName", "createdAt", "lastSeenAt")
            return dict(ok=True, devices=[dict(select(s, fields), current=s is self.current)
                                          for s in self.sessions]), None
        if method == "POST" and route == "/api/auth/devices/revoke":
            target = next((s for s in self.sessions if s["id"] == body.get("id")), None)
            if not target:
                raise AuthError(404, "设备已移除或不存在。")
            self.revoke(target)
            self.save()
            return dict(ok=True), None
        raise FileNotFoundError


class CloudStore:
    """Serialize index and project transactions across threads and processes."""
    def __init__(self, directory, token=""):
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = self.root / ".projects.lock"
        self.index = self.root / "projects.json"
        self.auth = self.root / "auth.json"
        self.token = token
        # Recover an interrupted index update from the authoritative project files.
        with exclusive(self.lock):
            Account(self.auth, initialize=True).bootstrap()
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
        name = body.get("name", body.get("id"))
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            raise ValueError("请输入项目名称。")
        name = name.strip()
        if body.get("id"):
            key = validate_project_id(body["id"])
        else:
            base = scanner.project_id(name)[:80].rstrip("-")
            try:
                validate_project_id(base)
            except ValueError:
                base = "project-" + base
            key, suffix = base, 2
            while self.path(key).exists():
                key = f"{base}-{suffix}"
                suffix += 1
        if self.path(key).exists():
            raise ValueError("项目已存在。")
        return self.sync(key, dict(projectId=key, projectName=name,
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

    def https(self):
        return self.server.cookie_secure or self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def cookie(self, value):
        if value is None:
            return None
        attrs = f"; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL if value else 0}"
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

    def login(self, account, body, setup):
        # Serialized with account creation so concurrent requests cannot overrun the limit.
        now, ip = time.monotonic(), self.client_address[0]
        failures = self.server.failures
        for address in list(failures):
            failures[address] = [t for t in failures[address] if t > now - 300]
            if not failures[address]:
                del failures[address]
        if len(failures.get(ip, [])) >= 10:
            raise AuthError(429, "登录尝试过多，请稍后再试。")
        try:
            result = account.login(body, setup)
        except AuthError:
            failures.setdefault(ip, []).append(now)
            raise
        failures.pop(ip, None)
        return result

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
        sync = route.startswith("/api/sync/")
        body = self.body(MAX_BYTES if sync else 65536) if method != "GET" else {}
        query = parse_qs(url.query, keep_blank_values=True)
        if any(len(v) != 1 for v in query.values()):
            raise ValueError("查询参数重复。")
        store = self.server.store
        with exclusive(store.lock):
            account = Account(store.auth)
            result, cookie = self.authorized(account, route, {k: v[0] for k, v in query.items()}, body)
        if isinstance(result, str):
            return self.reply(result.encode(), content_type="text/plain; charset=utf-8")
        return self.reply(result, cookie=self.cookie(cookie))

    def authorized(self, account, route, query, body):
        method, store = self.command, self.server.store
        if method == "POST" and route in ("/api/auth/setup", "/api/auth/login"):
            browser = any(key in self.headers for key in ("Origin", "Referer", "Sec-Fetch-Site"))
            if browser and not self.same_origin():
                raise AuthError(403, "需要同源请求。")
            return self.login(account, body, route == "/api/auth/setup")
        authenticated = account.authenticate(self.headers, store.token)
        if method == "GET" and route == "/api/auth/status":
            name = account.user["username"] if authenticated and account.user else None
            return dict(mode="cloud", authenticated=authenticated, setupRequired=not account.user, username=name), None
        if not authenticated or (account.browser and route.startswith("/api/sync/")):
            raise AuthError(401, "需要登录。")
        if method != "GET" and account.browser and not self.same_origin():
            raise AuthError(403, "需要同源请求。")
        if route.startswith("/api/auth/"):
            return account.manage(method, route, body)
        if (account.current and route.startswith(SYNC_PREFIX) and method == "POST"
                and "deviceId" in body and body["deviceId"] != account.current["deviceId"]):
            raise AuthError(403, "设备信息不匹配，请重新登录。")
        return self.dispatch(store, route, query, body), None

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
        except AuthError as exc:
            self.reply(dict(ok=False, error=str(exc)), exc.status)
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
    if token and len(token) < 16:
        raise ValueError("SYNC_TOKEN must contain at least 16 characters.")
    host = host or os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "18421")) if port is None else port
    store = CloudStore(data_dir or os.environ.get("DATA_DIR", "./cloud-data"), token)
    server = ThreadingHTTPServer((host, port), CloudHandler)
    server.store = store
    server.cookie_secure = os.environ.get("COOKIE_SECURE") == "1" if cookie_secure is None else cookie_secure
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

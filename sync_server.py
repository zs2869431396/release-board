"""Single-tenant, self-hosted Release Board sync and browser API."""
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import stat
import threading
import time
from http.client import HTTPException
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import scanner
from server import BaseHandler, BoardServer, LocalEventHub, STATIC
from state_store import (ROOT, Busy, annotate_entry, append_requirement, delete_requirement, edit_requirement,
                         empty_state, exclusive, find_requirement, normalize_config, render, render_requirements,
                         render_weekly_report, validate_project_id, view, write_json)
from sync_engine import (MAX_BYTES, NoRedirect, board_state, merge_project_state, scrub_project_payload, select,
                         validate_payload)

SESSION_TTL = 30 * 24 * 3600
DEVICE_TTL = 90 * 24 * 3600
BROWSER_LOGIN_TTL = 300
MAX_BROWSER_LOGINS = 256
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
COOKIE = "board_session"
SYNC_PREFIX = "/api/sync/project/"


class EventHub(LocalEventHub):
    def __init__(self):
        super().__init__()
        self.online_devices = {}

    def online(self):
        with self.lock:
            now = time.time()
            stale = [key for key, row in self.online_devices.items()
                     if not row["connections"] and now - row["lastSeenAt"] >= 45]
            for key in stale:
                del self.online_devices[key]
            devices = [row.copy() for row in self.online_devices.values()]
            if stale:
                self.publish("presence", devices=devices)
            return devices

    def presence(self, session, delta=0):
        with self.lock:
            key = session["deviceId"]
            previous = self.online_devices.get(key, {})
            identity = previous if delta < 0 and previous else session
            row = dict(select(identity, ("deviceId", "deviceName", "username")),
                       connections=max(0, previous.get("connections", 0) + delta), lastSeenAt=time.time())
            self.online_devices[key] = row
            if not previous or delta or row["deviceName"] != previous["deviceName"]:
                self.publish("presence")
            return self.online()

    def publish(self, kind, project=None, devices=None):
        project = project or {}
        self.broadcast(dict(type=kind, projectId=project.get("projectId"), versionToken=project.get("versionToken"),
                            onlineDevices=self.online() if devices is None else devices, at=scanner.now()))


class CloudServer(BoardServer):
    def service_actions(self):
        self.hub.online()


def project_info(state):
    project = dict(id=state["projectId"], name=state.get("projectName", state["projectId"]),
                   qaBranch=state.get("qaBranch", "origin/qa"), mainBranch=state.get("mainBranch", "origin/main"))
    project["repoFingerprint"] = state.get("repoFingerprint", "")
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


def external_url(key, *, public=False):
    value = os.environ.get(key, "").strip()
    if not value:
        return ""
    try:
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.port == 0 or url.netloc.endswith(":") or "%" in url.netloc
                or re.search(r"[\s\\\x00-\x1f\x7f]", value)
                or not public and ("?" in value or "#" in value or not value.isascii())):
            raise ValueError
    except ValueError:
        raise ValueError(f"{key} must be an HTTP(S) URL without credentials.") from None
    return value if public else value.rstrip("/")


def valid_identity(name):
    return isinstance(name, str) and bool(name.strip()) and not re.search(r"[\x00-\x1f\ud800-\udfff]", name)


class ExternalAuth:
    """Delegate only the configured cookie and login fields to one trusted portal."""
    def __init__(self, base):
        self.base = base
        self.cookie = os.environ.get("EXTERNAL_AUTH_COOKIE", "").strip() or "session"
        if not re.fullmatch(r"[!#$%&'*+\-.^_\x60|~0-9a-zA-Z]+", self.cookie):
            raise ValueError("EXTERNAL_AUTH_COOKIE must be a cookie name.")
        self.login_url = external_url("EXTERNAL_AUTH_LOGIN_URL", public=True) or None
        self.roles = {v.strip().casefold() for v in os.environ.get("EXTERNAL_AUTH_ALLOWED_ROLES", "").split(",")
                      if v.strip()}
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def allowed(self, user):
        return not self.roles or user.get("role", "").casefold() in self.roles

    def cookie_pair(self, header):
        # Preserve the original encoding. Never forward a second cookie or control characters.
        for part in header.split(";"):
            key, sep, value = part.strip().partition("=")
            raw = value[1:-1] if value.startswith('"') and value.endswith('"') else value
            if key == self.cookie and sep and re.fullmatch(r'[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+', raw):
                return key + "=" + value
        return None

    def request(self, action, *, cookie=None, body=None):
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if cookie:
            headers["Cookie"] = cookie
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.base + "/api/auth/" + action, data=data, headers=headers)
        cookies = []
        try:
            with self.opener.open(req, timeout=5) as res:
                cookies = [h for h in res.headers.get_all("Set-Cookie", [])
                           if h.startswith(self.cookie + "=") and not re.search(r"[\x00-\x1f\x7f]", h)]
                if action == "logout":
                    return None, cookies
                if res.status != 200:
                    return None, cookies
                raw = res.read(65537)
                payload = json.loads(raw) if len(raw) <= 65536 else None
        except HTTPError as exc:
            exc.close()
            if exc.code == 403 and action == "login":
                raise AuthError(403, "当前账号无权访问此看板。") from None
            return None, []
        except (ValueError, RecursionError, HTTPException, OSError):
            return None, cookies
        user = payload.get("user") if isinstance(payload, dict) else None
        if (not isinstance(user, dict) or not valid_identity(user.get("username"))
                or user.get("status", "active") != "active"):
            return None, cookies
        name = user["username"].strip()
        display = user.get("display_name")
        return dict(username=name, displayName=display.strip() if valid_identity(display) else name,
                    role=user["role"].strip() if valid_identity(user.get("role")) else ""), cookies

    def logout(self, cookie):
        _, cookies = self.request("logout", cookie=cookie, body={})
        return cookies or [f"{self.cookie}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"]

    def login(self, body):
        name, password = body.get("username"), body.get("password")
        if not valid_identity(name) or not isinstance(password, str) or not password:
            raise AuthError(401, "账号或密码不正确。")
        user, cookies = self.request("login", body=dict(username=name.strip(), password=password))
        pairs = {self.cookie_pair(header.partition(";")[0]) for header in cookies}
        pairs.discard(None)
        if not user or not self.allowed(user) or body.get("issueToken"):
            for pair in pairs:
                self.logout(pair)
        if user and not self.allowed(user):
            raise AuthError(403, "当前账号无权访问此看板。")
        if not user or (not pairs and not body.get("issueToken")):
            raise AuthError(401, "账号或密码不正确。")
        return user, [] if body.get("issueToken") else cookies


class Account:
    """One transaction under the store lock. Reload even when another process owns the last write."""
    def __init__(self, path, external=None, *, initialize=False):
        self.external = external
        self.name = self.display_name = None
        self.role = ""
        self.forbidden = False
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
        self.logins = self.data.setdefault("browserLogins", {})
        expired = [key for key, t in self.logins.items() if t["expiresAt"] <= self.now
                   or t.get("external", False) != bool(self.external)]
        if expired:
            # An approved device that never picked up its credentials cannot use the session.
            unused = set()
            for key in expired:
                token = self.logins.pop(key)["token"]
                if token:
                    unused.add(hashlib.sha256(token.encode()).hexdigest())
            self.sessions = [s for s in self.sessions if s["tokenHash"] not in unused]
            self.save()

    def save(self):
        self.data.update(user=self.user, sessions=self.sessions, browsers=self.browsers)
        write_json(self.path, self.data)

    def bootstrap(self):
        name, password = os.environ.get("ADMIN_USERNAME"), os.environ.get("ADMIN_PASSWORD")
        if not self.external and not self.user and name and password:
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

    def authenticate(self, headers, fallback, upstream, *, touch=True):
        values = headers.get_all("Authorization", [])
        if values:
            if len(values) != 1 or not values[0].startswith("Bearer "):
                return False
            token = values[0][7:].encode()
            if not self.external and fallback and hmac.compare_digest(token, fallback.encode()):
                self.legacy = True
                self.name = self.display_name = self.user and self.user["username"]
                return True
            digest = hashlib.sha256(token).hexdigest()
            for session in self.sessions:
                if hmac.compare_digest(digest, session["tokenHash"]):
                    if session.get("external", False) != bool(self.external):
                        return False
                    if self.external and not self.external.allowed(session):
                        return False
                    self.current = session
                    self.name = session.get("username") or self.user["username"]
                    self.display_name = self.name
                    # A local rename travels with the next authenticated request, including a device listing.
                    name = unquote(headers.get("X-Board-Device-Name", ""))
                    name = device_field(name, session["deviceName"])
                    if touch and (session["lastSeenAt"] < self.now or name != session["deviceName"]):
                        session.update(lastSeenAt=self.now, deviceName=name)
                        self.save()
                    return True
            return False
        if self.external:
            if not upstream:
                return False
            if not self.external.allowed(upstream):
                self.forbidden = True
                return False
            self.name, self.display_name = upstream["username"], upstream["displayName"]
            self.role = upstream["role"]
            self.browser = True
            return True
        try:
            jar = SimpleCookie(headers.get("Cookie", ""))
            message, signature = jar[COOKIE].value.rsplit(".", 1)
            expiry, generation, nonce = message.split(".")
            if (self.user and self.browsers.get(nonce) == int(expiry)
                    and self.data["generation"] == int(generation)
                    and hmac.compare_digest(self.sign(message), signature)):
                self.browser = nonce
                self.name = self.display_name = self.user["username"]
                return True
        except (CookieError, ValueError, TypeError, KeyError):
            pass
        return False

    def owned(self, session):
        return session.get("external", False) == bool(self.external) and (
            not self.external or session["username"].casefold() == self.name.casefold())

    def revoke(self, session):
        self.sessions.remove(session)
        self.browsers.pop(session["browser"], None)
        for key, ticket in list(self.logins.items()):
            if ticket["token"] and hashlib.sha256(ticket["token"].encode()).hexdigest() == session["tokenHash"]:
                del self.logins[key]

    def issue_device(self, body, *, browser=None):
        device = device_field(body.get("deviceId", ""), secrets.token_hex(16))
        name = device_field(body.get("deviceName", ""), "桌面设备")
        for old in list(self.sessions):
            if self.owned(old) and old["deviceId"] == device:
                self.revoke(old)
        token = "rbdev_" + secrets.token_urlsafe(32)
        self.sessions.append(dict(id=secrets.token_hex(16), deviceId=device, deviceName=name, username=self.name,
                                  tokenHash=hashlib.sha256(token.encode()).hexdigest(),
                                  external=bool(self.external), role=self.role, browser=browser, createdAt=self.now,
                                  lastSeenAt=self.now, expiresAt=self.now + DEVICE_TTL))
        return token

    def login(self, body, setup, upstream):
        password = body.get("password")
        if setup:
            if self.user:
                raise AuthError(409, "此服务器已有账号，请直接登录。")
            self.user = owner(body.get("username"), password)
        elif not self.external:
            name = username(body.get("username"))
            if not self.verify(password) or name.lower() != self.user["username"].lower():
                raise AuthError(401, "账号或密码不正确。")
        self.name = (upstream or self.user)["username"]
        self.role = upstream["role"] if upstream else ""
        result = dict(ok=True, authenticated=True, username=self.name)
        cookie = None if self.external else self.new_cookie()
        if body.get("issueToken"):
            result["token"] = self.issue_device(body, browser=self.browser)
        if cookie or body.get("issueToken"):
            self.save()
        return result, cookie

    def start_login(self, body):
        if len(self.logins) >= MAX_BROWSER_LOGINS:
            raise AuthError(429, "登录请求过多，请稍后再试。")
        key, secret = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        code = code[:4] + "-" + code[4:]
        self.logins[key] = dict(id=key, pollSecretHash=hashlib.sha256(secret.encode()).hexdigest(),
                                userCode=code, deviceId=device_field(body.get("deviceId", ""), secrets.token_hex(16)),
                                deviceName=device_field(body.get("deviceName", ""), "桌面设备"),
                                status="pending", createdAt=self.now, expiresAt=self.now + BROWSER_LOGIN_TTL,
                                username=None, token=None, external=bool(self.external))
        self.save()
        return dict(ok=True, loginId=key, pollSecret=secret, userCode=code,
                    authorizePath="/?authorize=" + key, expiresIn=BROWSER_LOGIN_TTL)

    def poll_login(self, body):
        key, secret = body.get("loginId"), body.get("pollSecret")
        ticket = self.logins.get(key)
        if not ticket:
            return dict(ok=True, status="expired")
        if not isinstance(secret, str) or not hmac.compare_digest(
                ticket["pollSecretHash"], hashlib.sha256(secret.encode()).hexdigest()):
            raise AuthError(401, "登录凭据无效。")
        result = dict(ok=True, status=ticket["status"])
        if ticket["status"] != "pending":
            del self.logins[key]
            if ticket["status"] == "approved":
                result.update(username=ticket["username"], token=ticket.pop("token"))
            self.save()
        return result

    def browser_request(self, key, body=None):
        if not self.browser:
            raise AuthError(401, "请在浏览器中登录。")
        ticket = self.logins.get(key)
        if not ticket:
            raise AuthError(404, "登录请求已过期或不存在。")
        if body is None:
            return dict(ok=True, loginId=key, **select(ticket, ("status", "deviceName", "userCode", "expiresAt")))
        if ticket["status"] != "pending":
            raise AuthError(409, "此登录请求已处理。")
        if body.get("decision") == "approve":
            # The approving browser keeps its own independent session.
            ticket.update(status="approved", username=self.name, token=self.issue_device(ticket))
        elif body.get("decision") == "deny":
            ticket["status"] = "denied"
        else:
            raise AuthError(400, "请选择允许或拒绝。")
        self.save()
        return dict(ok=True, status=ticket["status"], deviceName=ticket["deviceName"])

    def manage(self, method, route, body):
        if method == "POST" and route == "/api/auth/logout":
            if self.current:
                self.revoke(self.current)
            self.browsers.pop(self.browser, None)
            self.save()
            return dict(ok=True, authenticated=False), None if self.external else ""
        if self.legacy or not self.name:
            raise AuthError(403, "请使用账号登录后管理设备。")
        if method == "POST" and route == "/api/auth/password":
            if self.external:
                raise AuthError(400, "密码由主站账号统一管理，请前往主站修改。")
            if not self.verify(body.get("currentPassword")):
                raise AuthError(400, "当前密码不正确。")
            self.user = owner(self.user["username"], body.get("newPassword"))
            self.data["generation"] += 1
            self.browsers.clear()
            self.logins.clear()
            self.sessions = [self.current] if self.current else []
            cookie = self.new_cookie() if self.browser else None
            self.save()
            return dict(ok=True), cookie
        if method == "GET" and route == "/api/auth/devices":
            fields = ("id", "deviceId", "deviceName", "createdAt", "lastSeenAt")
            return dict(ok=True, devices=[dict(select(s, fields), current=s is self.current)
                                          for s in self.sessions if self.owned(s)]), None
        if method == "POST" and route == "/api/auth/devices/revoke":
            target = next((s for s in self.sessions if self.owned(s) and s["id"] == body.get("id")), None)
            if not target:
                raise AuthError(404, "设备已移除或不存在。")
            self.revoke(target)
            self.save()
            return dict(ok=True), None
        raise FileNotFoundError


class CloudStore:
    """Serialize index and project transactions across threads and processes."""
    def __init__(self, directory, token=""):
        base = external_url("EXTERNAL_AUTH_BASE_URL")
        self.external = ExternalAuth(base) if base else None
        self.hub = EventHub()
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = self.root / ".projects.lock"
        self.index = self.root / "projects.json"
        self.auth = self.root / "auth.json"
        self.token = token
        # Recover an interrupted index update from the authoritative project files.
        with exclusive(self.lock):
            Account(self.auth, self.external, initialize=True).bootstrap()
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
        self.hub.publish("project", state)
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
                                   **select(body, ("qaBranch", "mainBranch", "repoFingerprint"))))

    def release(self):
        directory = self.root / "releases"
        manifest = directory / "latest.json"
        if directory.is_symlink() or directory.resolve() != directory or manifest.is_symlink():
            raise ValueError("无效的发行目录。")
        if not manifest.exists():
            return None
        if not manifest.is_file() or manifest.stat().st_size > 65536:
            raise ValueError("无效的发行清单。")
        info = json.loads(manifest.read_text(encoding="utf-8-sig"))
        name = info["file"]
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,200}", name) or name.endswith((" ", "."))
                or not re.fullmatch(r"[a-fA-F0-9]{64}", info["sha256"])
                or not re.fullmatch(r"v?\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.+-]+)?", info["version"])
                or not isinstance(info.get("notes", ""), str)):
            raise ValueError("无效的发行清单。")
        path = directory / name
        if path.is_reserved() or path.is_symlink() or path.resolve() != path or not path.is_file():
            raise ValueError("无效的发行文件。")
        return path, info

    def model(self, shared):
        projects = self.projects()
        state = board_state(shared) if shared else empty_state()
        active = state.get("projectId")
        return dict(view(state), mode="cloud", projects=projects, activeProjectId=active, projectId=active,
                    onlineDevices=self.hub.online(), repoFingerprint=shared.get("repoFingerprint", ""),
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

    def reserve_attempt(self, attempts, limit):
        # Reserve before contacting the portal so concurrent attempts count toward the limit.
        now, ip = time.monotonic(), self.client_address[0]
        with self.server.attempt_lock:
            for address in list(attempts):
                attempts[address] = [t for t in attempts[address] if t > now - 300]
                if not attempts[address]:
                    del attempts[address]
            if len(attempts.get(ip, [])) >= limit:
                raise AuthError(429, "登录尝试过多，请稍后再试。")
            attempts.setdefault(ip, []).append(now)
        return now

    def login(self, body, setup):
        store = self.server.store
        if store.external and setup:
            raise AuthError(409, "当前服务器已接入主站账号，请直接登录。")
        if type(body.get("issueToken", False)) is not bool:
            raise AuthError(400, "设备登录选项无效。")
        user, cookies = None, []
        if store.external:
            attempt = self.reserve_attempt(self.server.failures, 10)
            user, cookies = store.external.login(body)
        with exclusive(store.lock):
            if not store.external:
                attempt = self.reserve_attempt(self.server.failures, 10)
            result, cookie = Account(store.auth, store.external).login(body, setup, user)
            with self.server.attempt_lock:
                ip = self.client_address[0]
                self.server.failures[ip] = [t for t in self.server.failures.get(ip, []) if t > attempt]
        return self.reply(result, cookies=cookies if store.external else [self.cookie(cookie)])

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
        public = method == "POST" and route in ("/api/auth/browser/start", "/api/auth/browser/poll")
        if method == "POST" and (public or route in ("/api/auth/setup", "/api/auth/login")):
            browser = any(key in self.headers for key in ("Origin", "Referer", "Sec-Fetch-Site"))
            if browser and not self.same_origin():
                raise AuthError(403, "需要同源请求。")
            if not public:
                return self.login(body, route == "/api/auth/setup")
            if route == "/api/auth/browser/start":
                self.reserve_attempt(self.server.starts, 20)
        # Keep the upstream network round trip outside the project and account transaction.
        upstream = None
        if store.external and not public and "Authorization" not in self.headers:
            pair = store.external.cookie_pair(self.headers.get("Cookie", ""))
            if pair:
                if method != "GET" and not self.same_origin():
                    raise AuthError(403, "需要同源请求。")
                if method == "POST" and route == "/api/auth/logout":
                    # A signed-in portal user without an allowed role must also be able to sign out.
                    return self.reply(dict(ok=True, authenticated=False), cookies=store.external.logout(pair))
                upstream, _ = store.external.request("me", cookie=pair)
        with exclusive(store.lock):
            account = Account(store.auth, store.external)
            result, cookie = self.authorized(account, route, {k: v[0] for k, v in query.items()}, body, upstream)
        if method == "GET" and route == "/api/events":
            reader, ready = result
            try:
                self.stream(reader, ready, self.still_authorized)
            finally:
                store.hub.unsubscribe(reader)
                if account.current:
                    store.hub.presence(account.current, -1)
            return
        if method == "GET" and route == "/api/client/download":
            path, _ = result
            with open(path, "rb", opener=lambda p, flags: os.open(p, flags | getattr(os, "O_NOFOLLOW", 0))) as file:
                meta = os.fstat(file.fileno())
                if not stat.S_ISREG(meta.st_mode) or not os.path.samestat(meta, path.lstat()):
                    raise ValueError
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(meta.st_size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                shutil.copyfileobj(file, self.wfile, 256 * 1024)
            return
        if isinstance(result, str):
            return self.reply(result.encode(), content_type="text/plain; charset=utf-8")
        return self.reply(result, cookies=[self.cookie(cookie)] if cookie is not None else [])

    def still_authorized(self):
        # Revoked devices and expired web sessions must not retain a live feed.
        store = self.server.store
        try:
            upstream = None
            if store.external and "Authorization" not in self.headers:
                pair = store.external.cookie_pair(self.headers.get("Cookie", ""))
                upstream, _ = store.external.request("me", cookie=pair)
            with exclusive(store.lock):
                return Account(store.auth, store.external).authenticate(self.headers, store.token, upstream, touch=False)
        except (Busy, OSError, AuthError, ValueError):
            return False

    def authorized(self, account, route, query, body, upstream):
        method, store = self.command, self.server.store
        if method == "POST" and route == "/api/auth/browser/start":
            return account.start_login(body), None
        if method == "POST" and route == "/api/auth/browser/poll":
            return account.poll_login(body), None
        authenticated = account.authenticate(self.headers, store.token, upstream)
        if method == "GET" and route == "/api/auth/status":
            return dict(mode="cloud", authenticated=authenticated, setupRequired=not store.external and not account.user,
                        externalAuth=bool(store.external), loginUrl=store.external.login_url if store.external else None,
                        forbidden=account.forbidden, username=account.name, displayName=account.display_name), None
        if account.forbidden:
            raise AuthError(403, "当前主站账号无权访问此看板。")
        if not authenticated or (account.browser and route.startswith("/api/sync/")):
            raise AuthError(401, "需要登录。")
        if method != "GET" and account.browser and not self.same_origin():
            raise AuthError(403, "需要同源请求。")
        if method == "GET" and route == "/api/events":
            projects = store.projects()
            if account.current:
                store.hub.presence(account.current, 1)
            reader = store.hub.subscribe()
            return (reader, dict(onlineDevices=store.hub.online(), projects=projects, serverTime=scanner.now())), None
        if method == "POST" and route == "/api/sync/heartbeat":
            if not account.current:
                raise AuthError(401, "需要设备登录。")
            return dict(ok=True, onlineDevices=store.hub.presence(account.current)), None
        if method == "GET" and route in ("/api/client/latest", "/api/client/download"):
            release = store.release()
            if route.endswith("/download"):
                if not release:
                    raise FileNotFoundError
                return release, None
            if not release:
                return dict(ok=True, available=False), None
            path, info = release
            return dict(ok=True, available=True, version=info["version"], sha256=info["sha256"].lower(),
                        notes=info.get("notes", ""), size=path.stat().st_size, downloadPath="/api/client/download"), None
        if method == "GET" and route == "/api/auth/devices":
            result, cookie = account.manage(method, route, body)
            online = {device["deviceId"] for device in store.hub.online()
                      if device.get("username", "").casefold() == account.name.casefold()}
            for device in result["devices"]:
                device["online"] = device["deviceId"] in online
            return result, cookie
        if method == "GET" and route.startswith("/api/auth/browser/request/"):
            return account.browser_request(route.removeprefix("/api/auth/browser/request/")), None
        if method == "POST" and route == "/api/auth/browser/approve":
            return account.browser_request(body.get("loginId"), body), None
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
        except (ConnectionError, TimeoutError):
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
    server = CloudServer((host, port), CloudHandler)
    server.hub = store.hub
    server.store = store
    server.cookie_secure = os.environ.get("COOKIE_SECURE") == "1" if cookie_secure is None else cookie_secure
    server.attempt_lock = threading.Lock()
    server.starts = {}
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

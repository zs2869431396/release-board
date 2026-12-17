"""End-to-end sync tests. Each board, checkout and cloud store lives under one disposable root."""
import hashlib
import io
import json
import os
import secrets
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import board_cli
import mcp_server
import server
import sync_server
from state_store import Board, Locked, ROOT, load_config, normalize_config, write_json
from sync_engine import EXPIRED, SyncClient, login, merge_project_state, scrub_project_payload, sync_project
from tests.test_release_board import facts, t3_database
from tests.test_v2 import git, make_repo


class MergeTests(unittest.TestCase):
    def test_equal_clocks_and_retries_preserve_authorship(self):
        first = dict(id="REQ-001", title="first", updatedAt="2026-01-01", userLockedFields=["note"],
                     updatedBy=None, note="review")
        second = dict(first, updatedBy="user", title="second")
        states = [dict(requirements=[r]) for r in (first, second)]
        merged = merge_project_state(*states)
        self.assertEqual(merged, merge_project_state(*reversed(states)))
        for state in states:
            self.assertEqual(merged, merge_project_state(merged, state))

    def test_locks_aliases_offsets_history_and_repeated_merges(self):
        start, later = "2026-01-01T10:00:00+02:00", "2026-01-01T09:00:00Z"
        first = dict(deviceId="a", sessionTitle="handoff", linkedAt=start)
        second = dict(first, deviceId="b", linkedAt=later)
        a = dict(requirements=[dict(id="REQ-001", title="locked", updatedAt=start, updatedBy="user",
                                    userLockedFields=["title"], sessionHistory=[first])],
                 entries={"origin/feat/work": dict(summary="original", lockedFields=["summary"], updatedAt=start)},
                 deviceSnapshots={"a": dict(syncedAt=start), "b": dict(syncedAt=later)})
        b = dict(requirements=[dict(id="REQ-001", title="automatic", note="new", updatedAt=later, updatedBy="ai",
                                    sessionHistory=[second, first])],
                 entries={"feat/work": dict(summary="bot", status="active", updatedAt=later, updatedBy="ai")},
                 deviceSnapshots={"a": dict(syncedAt=later)})
        merged = merge_project_state(a, b)
        self.assertEqual(merged, merge_project_state(b, a))
        self.assertEqual(merged, merge_project_state(merged, merged))
        self.assertEqual(merged, merge_project_state(merged, b))
        row = merged["requirements"][0]
        self.assertEqual((row["title"], row["note"], row["sessionHistory"]), ("locked", "new", [first, second]))
        self.assertEqual(merged["entries"]["feat/work"]["summary"], "original")
        self.assertEqual(merged["entries"]["feat/work"]["status"], "active")
        self.assertEqual(len(merged["deviceSnapshots"]), 2)
        self.assertEqual(merged["deviceSnapshots"]["a"]["syncedAt"], later)

    def test_deletion_wins_tie_and_only_new_creation_can_revive(self):
        deleted = dict(deletedRequirements={"REQ-007": "2026-01-02"})
        row = dict(id="REQ-007", title="old", updatedAt="2026-01-02")
        for item in (row, dict(row, createdAt="2026-01-01", updatedAt="2026-01-03")):
            self.assertFalse(merge_project_state(deleted, dict(requirements=[item]))["requirements"])
        new = dict(row, createdAt="2026-01-04", updatedAt="2026-01-04", title="new")
        result = merge_project_state(dict(requirements=[new]), deleted)
        self.assertEqual(result["requirements"][0]["title"], "new")
        self.assertEqual(result["nextReqSeq"], 8)

    def test_session_capacity_newest_per_device_and_timestamp(self):
        rows = [dict(deviceId="a", sessionId=str(i), updatedAt=f"2026-01-01T00:{i // 60:02}:{i % 60:02}Z")
                for i in range(100)]
        later = dict(rows[-1], updatedAt="2026-01-01T02:00:00Z")
        merged = merge_project_state(dict(recentSessions=rows), dict(recentSessions=[later, dict(later, deviceId="b")]))
        self.assertEqual(len(merged["recentSessions"]), 60)
        self.assertEqual({r["deviceId"] for r in merged["recentSessions"][:2]}, {"a", "b"})
        self.assertEqual(merged, merge_project_state(merged, dict(recentSessions=rows)))

    def test_scrub_nested_metadata_and_preserve_remote_session_tags(self):
        private = secrets.token_hex()
        data = dict(repoPath=private, obsidianMemoPath=private, obsidianRequirementsPath=private, azure={"name": private},
                    facts=dict(azure={"qa": dict(sourceSha="abc", resourceGroup=private, leaseOwner=private)}),
                    requirements=[dict(id="REQ-001", title="work", note="secret=" + private)],
                    recentSessions=[dict(sessionId="mine"), dict(sessionId="other", deviceId="b", deviceName="B")],
                    entries={"feat/work": dict(note="Bearer " + private)})
        cleaned = scrub_project_payload(data, device_id="a", device_name="A", environment_id="dev")
        self.assertNotIn(private, json.dumps(cleaned))
        self.assertEqual(cleaned["recentSessions"][0]["environmentId"], "dev")
        self.assertEqual(cleaned["recentSessions"][1], data["recentSessions"][1])
        self.assertEqual(cleaned["deviceSnapshots"]["a"]["environments"]["qa"], {"sourceSha": "abc"})

    def test_session_wire_allowlist_scrubs_paths_and_credentials(self):
        item = dict(sessionId="one", sessionTitle="搜索", deviceId="desk", deviceName="开发机", status="进行中",
                    branch="feat/search", agent="Codex", updatedAt="2026-01-01T01:00:00Z")
        secret = secrets.token_hex()
        unsafe = dict(item, sessionTitle="file:///tmp/" + secret, agent="Bearer " + secret,
                      branch="api-key=" + secret, deviceName=str(ROOT / secret), sessionId="token=" + secret)
        payload = scrub_project_payload(dict(recentSessions=[dict(item, messages=[secret], cwd=secret), unsafe]))
        self.assertEqual(payload["recentSessions"][0], item)
        self.assertNotIn(secret, str(payload))

    def test_newer_snapshot_expires_only_live_scans_and_keeps_manual_activity(self):
        session = dict(deviceId="a", status="进行中", updatedAt="2026-01-01T10:00:00Z")
        older = dict(deviceSnapshots={"a": dict(syncedAt="2026-01-01", liveT3Sessions=["auto"])},
                     recentSessions=[dict(session, sessionId="auto"), dict(session, sessionId="manual")])
        newer = dict(deviceSnapshots={"a": dict(syncedAt="2026-01-02")})
        shared = merge_project_state(older, newer)
        self.assertEqual([r["sessionId"] for r in shared["recentSessions"]], ["manual"])
        self.assertEqual(shared, merge_project_state(newer, older))
        self.assertEqual(shared, merge_project_state(shared, older))

    def test_config_defaults_and_weak_server_token(self):
        defaults = normalize_config({"projects": []})["sync"]
        self.assertEqual(defaults, dict(enabled=False, deviceId="", deviceName="", username="", token="",
                                        serverUrl="", timeoutSeconds=10))
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-") as tmp:
            with self.assertRaises(ValueError):
                sync_server.create_server(port=0, data_dir=tmp, token=secrets.token_hex(5))
            self.assertEqual(list(Path(tmp).iterdir()), [])
            with sync_server.create_server(port=0, data_dir=tmp, token=""):
                self.assertTrue((Path(tmp) / "auth.json").is_file())


class PortalHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, payload, *cookies):
        self.send_response(status)
        for header in cookies:
            self.send_header("Set-Cookie", header)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def do_GET(self):
        portal = self.server
        cookie = self.headers.get("Cookie")
        portal.calls.append((self.path, cookie))
        if self.path == "/api/auth/me":
            return self.respond(200, dict(user=portal.sessions.get(cookie)))
        self.respond(404, {})

    def do_POST(self):
        portal = self.server
        cookie = self.headers.get("Cookie")
        portal.calls.append((self.path, cookie))
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/auth/logout":
            portal.sessions.pop(cookie, None)
            if portal.logout_error:
                return self.respond(503, {})
            return self.respond(200, {}, "unrelated=; Max-Age=0", "portal_session=; Path=/; Max-Age=0; HttpOnly")
        if self.path != "/api/auth/login" or set(body) != {"username", "password"}:
            return self.respond(400, {})
        if portal.status == 302:
            self.send_response(302)
            self.send_header("Location", "/unexpected")
            self.end_headers()
            return
        if portal.status != 200 or body["password"] != portal.password:
            return self.respond(portal.status if portal.status != 200 else 401, {})
        user = portal.users.get(body["username"])
        pair = portal.sign_in(user)
        self.respond(200, dict(user=user), "unrelated=skip; Path=/", pair + "; Path=/; HttpOnly; SameSite=Lax")


class Portal(ThreadingHTTPServer):
    """Real HTTP boundary for both integration tests and the isolated Edge login flow."""
    def __init__(self):
        super().__init__(("127.0.0.1", 0), PortalHandler)
        self.sessions, self.calls = {}, []
        self.password = secrets.token_urlsafe()
        self.status, self.logout_error = 200, False
        self.users = {
            "Demo": dict(username="Demo", display_name="示例账号", role="Admin", status="active"),
            "Other": dict(username="Other", role="admin"),
            "Member": dict(username="Member", role="member"),
            "Inactive": dict(username="Inactive", role="admin", status="disabled"),
        }
        self.env = dict(EXTERNAL_AUTH_BASE_URL="http://%s:%d/" % self.server_address,
                        EXTERNAL_AUTH_LOGIN_URL="https://portal.example.com/login",
                        EXTERNAL_AUTH_COOKIE="portal_session", EXTERNAL_AUTH_ALLOWED_ROLES=" ADMIN, owner ")

    def sign_in(self, user):
        pair = "portal_session=" + secrets.token_urlsafe()
        self.sessions[pair] = user
        return pair


class CloudTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cloud = self.root / "cloud"
        self.enterContext(patch.dict(os.environ, ADMIN_USERNAME="", ADMIN_PASSWORD="", SYNC_TOKEN="",
                                    EXTERNAL_AUTH_BASE_URL="", T3_USERDATA_DIR=str(self.root / "t3")))
        self.credentials = dict(username="Board.Owner", password=secrets.token_urlsafe())
        self.token = secrets.token_urlsafe()
        self.remote = self.start(sync_server.create_server("127.0.0.1", 0, data_dir=self.cloud, token=self.token,
                                                          cookie_secure=False))
        self.url = "http://%s:%s" % self.remote.server_address
        self.auth = {"Authorization": "Bearer " + self.token}
        self.options = dict(enabled=True, serverUrl=self.url, token=self.token)

    def start(self, service):
        thread = threading.Thread(target=service.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(service.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(service.shutdown)
        return service

    def request(self, path, body=None, *, method=None, status=200, headers=None, target=None, raw=False):
        with closing(HTTPConnection(*(target or self.remote).server_address, timeout=5)) as conn:
            conn.request(method or ("GET" if body is None else "POST"), path,
                         None if body is None else json.dumps(body),
                         {"Content-Type": "application/json", **(headers or {})})
            response = conn.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, data[:240])
            self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
            return (data, response.headers) if raw else json.loads(data)

    def device(self, name):
        root = self.root / name
        root.mkdir()
        project = dict(id="demo", name="Demo", repoPath=str(root / "repo"), qaBranch="integration",
                       mainBranch="stable", syncEnabled=True, ownerAuthors=["Developer"],
                       obsidianRequirementsPath=str(root / "requirements.md"))
        config = dict(projects=[project, dict(id="private", name="Private", repoPath="", qaBranch="qa", mainBranch="main")],
                      defaultProjectId="demo", sync=dict(self.options, deviceId=name, deviceName="Device " + name))
        write_json(root / "config.json", config)
        return Board(root)

    def push(self, *boards):
        for board in boards:
            result = sync_project(board)
            self.assertTrue(result["ok"], result)

    def cli(self, board, *args):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(board_cli.main([*args, "--json"], board=board), 0)
        return json.loads(out.getvalue())

    def test_login_preserves_registered_and_retained_projects(self):
        board = self.device("local")
        board.create_requirement(dict(title="本机编辑"))
        retained = board.root / "data" / "retained" / "state.json"
        retained.parent.mkdir()
        retained.write_bytes(b"untouched")
        self.request("/api/auth/setup", self.credentials)
        for key in ("demo", "private", "retained", "new"):
            self.remote.store.create(dict(id=key, name=key))
        body = dict(self.credentials, serverUrl=self.url, deviceName="  书房  ")
        result = login(board.root, body)
        self.assertTrue(result["ok"])
        self.assertEqual(result["imported"], 1)
        current = load_config(board.root)
        self.assertEqual(current["sync"]["deviceName"], "书房")
        self.assertEqual(current["projects"][:2], board.settings["projects"])
        self.assertEqual(current["sync"]["deviceId"], "local")
        self.assertEqual(current["defaultProjectId"], "demo")
        self.assertTrue(Board(board.root, project="new").sync_enabled)
        self.assertEqual(login(board.root, body)["imported"], 0)
        self.assertEqual(board.read()["requirements"][0]["title"], "本机编辑")
        self.assertEqual(retained.read_bytes(), b"untouched")

    def test_default_login_and_switch_server_never_reuses_previous_opt_ins(self):
        board = self.device("local")
        board.create_requirement(dict(title="仅允许原服务器查看"))
        initial = board.path.read_bytes()
        self.request("/api/auth/setup", self.credentials)
        second = self.start(sync_server.create_server("127.0.0.1", 0, data_dir=self.root / "elsewhere"))
        url = "http://%s:%d" % second.server_address
        self.request("/api/auth/setup", self.credentials, target=second)
        local = self.start(server.create_server(board, port=0))
        with patch("state_store.ROOT", self.root):
            write_json(self.root / "defaults.json", dict(defaultServerUrl=url))
            result = self.request("/api/sync/login", self.credentials, target=local)
        self.assertEqual(result["sync"]["serverUrl"], url)
        self.assertEqual(result["results"], [])
        self.assertFalse(Board(board.root).sync_enabled)
        self.assertFalse(second.store.projects())
        self.assertEqual(board.path.read_bytes(), initial)
        self.assertNotIn("defaultServerUrl", load_config(board.root)["sync"])

    def test_probe_and_login_do_not_forward_saved_credentials_or_follow_redirects(self):
        from urllib.error import HTTPError
        board = self.device("local")
        local = self.start(server.create_server(board, port=0))
        with patch("sync_engine.build_opener") as opener:
            http = opener.return_value.open
            http.side_effect = HTTPError(self.url, 302, "redirect", {"Location": "https://example.org"}, None)
            result = self.request("/api/sync/server-status?serverUrl=example.org", target=local)
            self.assertFalse(result["ok"])
            self.assertEqual(result["serverUrl"], "https://example.org")
            self.assertNotIn("Authorization", http.call_args.args[0].headers)
            result = login(board.root, dict(self.credentials, serverUrl="example.org"))
            self.assertFalse(result["ok"])
            self.assertNotIn("Authorization", http.call_args.args[0].headers)
            self.assertNotIn(self.token.encode(), http.call_args.args[0].data)
            self.assertIsNone(opener.call_args.args[0].redirect_request())
        self.assertEqual(load_config(board.root)["sync"]["token"], self.token)

    def test_failed_login_never_changes_saved_settings_or_logs_secrets(self):
        board = self.device("local")
        local = self.start(server.create_server(board, port=0))
        original = (board.root / "config.json").read_bytes()
        self.request("/api/auth/setup", self.credentials)
        with redirect_stderr(io.StringIO()) as log:
            for change, status in ((dict(password=""), 400), (dict(password=secrets.token_hex()), 401),
                                   (dict(importAll=1), 400), (dict(serverUrl="file:///bad"), 400)):
                body = {**self.credentials, "serverUrl": self.url, **change}
                result = self.request("/api/sync/login", body, target=local, status=status)
                self.assertNotIn(self.token, str(result))
                self.assertNotIn(body["password"] or self.credentials["password"], str(result))
                self.assertEqual((board.root / "config.json").read_bytes(), original)
            for route in ("config", "test"):
                self.request("/api/sync/" + route, dict(serverUrl="https://example.org"), target=local, status=400)
        self.assertNotIn(self.credentials["password"], log.getvalue())
        self.assertNotIn(self.token, log.getvalue())

    def test_desktop_setup_login_password_revoke_relogin_and_logout(self):
        first, second = self.root / "first", self.root / "second"
        a, b = (self.start(server.create_server(root=path, port=0)) for path in (first, second))
        body = dict(self.credentials, serverUrl=self.url)
        probe = "/api/sync/server-status?serverUrl=" + self.url
        self.assertEqual(self.request(probe, target=a), dict(ok=True, setupRequired=True, serverUrl=self.url,
                                                              externalAuth=False, loginUrl=None))
        result = self.request("/api/sync/setup", dict(body, deviceName="Office"), target=a)
        self.assertFalse(self.request(probe, target=b)["setupRequired"])
        self.assertTrue(result["sync"]["authenticated"])
        self.assertEqual(result["sync"]["username"], body["username"])
        self.assertNotIn(body["password"], (first / "config.json").read_text())
        self.request("/api/sync/setup", body, target=b, status=409)
        self.assertFalse((second / "config.json").exists())
        self.request("/api/projects/add", dict(repoPath="", id="demo", name="示例", syncEnabled=True), target=a)
        Board(first).create_requirement(dict(title="来自第一台"))
        self.assertTrue(self.request("/api/sync/now", dict(all=True), target=a)["ok"])
        result = self.request("/api/sync/login", dict(body, importAll=False), target=b)
        self.assertEqual(result["imported"], 0)
        self.assertEqual(result["sync"]["deviceName"], socket.gethostname())
        result = self.request("/api/sync/login", dict(body, deviceName="Home"), target=b)
        self.assertEqual(result["imported"], 1)
        self.assertTrue(result["results"][0]["ok"])
        self.assertEqual(Board(second).read()["requirements"][0]["title"], "来自第一台")
        Board(second).update_requirement("REQ-001", dict(note="来自第二台"))
        self.push(Board(second), Board(first))
        self.assertEqual(Board(first).read()["requirements"][0]["note"], "来自第二台")
        devices = self.request("/api/sync/devices", target=a)["devices"]
        self.assertEqual({(d["deviceName"], d["current"]) for d in devices}, {("Office", True), ("Home", False)})
        self.request("/api/sync/config", dict(sync=dict(deviceName="办公室")), target=a)
        devices = self.request("/api/sync/devices", target=a)["devices"]
        self.assertEqual(next(d["deviceName"] for d in devices if d["current"]), "办公室")
        self.assertIn("办公室", str(self.request("/api/sync/devices", target=b)))
        device = next(d for d in devices if not d["current"])
        self.request("/api/sync/devices/revoke", dict(id=device["id"]), target=a)
        self.assertEqual(sync_project(Board(second))["error"], EXPIRED)
        self.assertEqual(Board(second).read()["lastSyncError"], EXPIRED)
        self.assertTrue(self.request("/api/sync/config", target=b)["sync"]["expired"])
        self.request("/api/sync/login", body, target=b)
        self.assertIsNone(Board(second).read()["lastSyncError"])
        new = secrets.token_hex()
        self.request("/api/sync/password", dict(currentPassword=body["password"], newPassword=new), target=a)
        self.assertEqual(len(self.request("/api/sync/devices", target=a)["devices"]), 1)
        self.request("/api/sync/devices", target=b, status=401)
        self.request("/api/sync/login", body, target=b, status=401)
        self.request("/api/sync/login", dict(body, password=new), target=b)
        session = load_config(first)["sync"]["token"]
        self.assertNotIn(session, str(self.request("/api/sync/config", target=a)))
        original = Board(first).path.read_bytes()
        self.request("/api/sync/logout", {}, target=a)
        self.assertEqual(original, Board(first).path.read_bytes())
        sync = load_config(first)["sync"]
        self.assertEqual((sync["username"], sync["token"], sync["enabled"]), ("", "", False))
        self.request("/api/projects", headers={"Authorization": "Bearer " + session}, status=401)
        self.assertEqual(len(self.request("/api/sync/devices", target=b)["devices"]), 1)
        with patch.object(SyncClient, "_request", return_value=dict(ok=False, error="offline")):
            self.assertTrue(self.request("/api/sync/logout", {}, target=b)["ok"])
        self.assertFalse(load_config(second)["sync"]["token"])

    def test_mcp_paths_and_local_only_routes(self):
        board = self.device("with spaces")
        local = self.start(server.create_server(board, port=0))
        # Simulate a portable install with config and application files together.
        self.enterContext(patch.object(server, "ROOT", board.root))
        self.assertEqual(self.request("/api/mcp-info", target=local)["pythonPath"], sys.executable)
        bundled = board.root / "runtime" / "python" / "python.exe"
        bundled.parent.mkdir(parents=True)
        bundled.touch()
        info = self.request("/api/mcp-info", target=local)
        self.assertTrue(info["ok"])
        self.assertEqual(info["pythonPath"], str(bundled))
        self.assertEqual(info["scriptPath"], str(board.root / "mcp_server.py"))
        self.assertEqual(info["command"], f'"{bundled}" "{info["scriptPath"]}"')
        self.assertIn(info["command"], info["prompt"])
        self.assertIn("release-board", info["prompt"])
        self.assertNotIn(self.token, json.dumps(info))
        for path, body in (("/api/mcp-info", None), ("/api/sync/login", {}), ("/api/sync/setup", {})):
            self.request(path, body, target=local, headers={"Origin": "https://example.org"}, status=403)
            self.request(path, body, headers=self.auth, status=404)

    def test_external_data_root_and_bundled_mcp_paths(self):
        app = self.root / "resources" / "app"
        profile = self.root / "user data" / "Release Board"
        with patch.dict(os.environ, RELEASE_BOARD_DATA_DIR=str(profile)):
            local = self.start(server.create_server(port=0))
        self.assertEqual(local.root, profile)
        self.assertTrue(self.request("/api/state", target=local)["empty"])
        for url, (file, _) in server.STATIC.items():
            self.assertEqual(self.request(url, raw=True, target=local)[0], (ROOT / file).read_bytes())
        self.assertFalse(profile.exists())
        self.request("/api/sync/config", dict(sync=dict(deviceName="Laptop")), target=local)
        self.assertEqual(load_config(profile)["sync"]["deviceName"], "Laptop")
        self.assertTrue((profile / ".config.lock").is_file())
        with patch.object(server, "ROOT", app):
            for base in (profile, app.parent, app):
                exe = base / "runtime" / "python" / "python.exe"
                exe.parent.mkdir(parents=True)
                exe.touch()
                info = self.request("/api/mcp-info", target=local)
                python = sys.executable if base == profile else str(exe)
                self.assertEqual(info["pythonPath"], python)
                self.assertEqual(info["scriptPath"], str(app / "mcp_server.py"))
                self.assertEqual(info["command"], f'"{python}" "{app / "mcp_server.py"}" --data-dir "{profile}"')
                self.assertIn(info["command"], info["prompt"])
        self.assertFalse((app / "config.json").exists())

    def test_two_devices_concurrent_edits_locks_history_and_deletion(self):
        a, b = self.device("A"), self.device("B")
        a.create_requirement(dict(title="start", sessionId="same", agent="one"))
        self.push(a, b)
        a.update_requirement("REQ-001", dict(title="hand edit", note="locked"), by="user")
        b.update_requirement("REQ-001", dict(title="automatic", status="doing", sessionId="same", agent="two"))
        a.annotate("branches", "origin/feat/demo", dict(note="keep"), by="user")
        b.annotate("branches", "feat/demo", dict(summary="latest"))
        self.push(a, b, a)
        row = a.read()["requirements"][0]
        self.assertEqual(row, b.read()["requirements"][0])
        self.assertEqual((row["title"], row["status"], row["note"]), ("hand edit", "doing", "locked"))
        self.assertEqual({s["deviceId"] for s in row["sessions"]}, {"A", "B"})
        self.assertEqual(row["userLockedFields"], ["note", "title"])
        self.assertEqual(b.model()["entries"]["feat/demo"]["note"], "keep")
        self.assertEqual(a.model()["entries"]["origin/feat/demo"]["summary"], "latest")
        with self.assertRaises(Locked):
            b.update_requirement(row["id"], dict(note="no"))
        with self.assertRaises(Locked):
            b.annotate("branches", "feat/demo", dict(note="no"))
        self.assertIn("hand edit", b.requirements_doc.read_text(encoding="utf-8"))
        a.delete_requirement(row["id"])
        self.push(a)
        b.update_requirement(row["id"], dict(status="testing"))
        self.push(b, a)
        self.assertEqual(b.read()["requirements"], [])
        self.assertIn(row["id"], b.read()["deletedRequirements"])
        self.assertEqual(b.create_requirement(dict(title="next"))["requirements"][0]["id"], "REQ-002")

    def test_bind_imported_project_refreshes_and_publishes_git_and_t3(self):
        other = self.device("other")
        other.create_requirement(dict(title="已有需求"))
        other.sync_sessions([dict(sessionId="shared-id", sessionTitle="另一台设备的会话")])
        self.push(other)
        root = self.root / "new"
        root.mkdir()
        local = self.start(server.create_server(root=root, port=0))
        self.request("/api/sync/setup", dict(self.credentials, serverUrl=self.url, deviceName="开发机"), target=local)
        self.request("/api/sync/import", dict(projectId="demo"), target=local)
        self.assertEqual(Board(root).config["repoPath"], "")
        repo = make_repo(root / "different-name")
        git(repo, "branch", "main", "stable")
        git(repo, "branch", "qa", "integration")
        secret = secrets.token_hex()
        db_path = t3_database(self.root / "t3", {"p": repo}, [
            dict(thread_id="shared-id", title="联调", default_provider="codex-" + secret, branch="feat/demo",
                 payload={"messages": [secret]}),
            dict(thread_id="child", title="子任务", payload={"lineage": {"parentThreadId": "shared-id"}})],
            [("shared-id", 1, "running"), ("child", 1, "running")])

        def submit(route, body):
            # Wait for the real background client to finish its loopback request.
            finished = threading.Event()
            run = local.cloud._run

            def observed(board):
                try:
                    run(board)
                finally:
                    finished.set()

            with patch.object(local.cloud, "_run", observed):
                result = self.request(route, body, target=local)
                self.assertTrue(finished.wait(5))
            return result

        bound = submit("/api/projects", dict(id="demo", repoPath=str(repo / "sub")))
        self.assertEqual((bound["id"], bound["name"], bound["repoPath"]), ("demo", "Demo", str(repo)))
        self.assertEqual((bound["qaBranch"], bound["mainBranch"], bound["syncEnabled"]), ("qa", "main", True))
        self.assertEqual(len(load_config(root)["projects"]), 1)
        self.assertEqual(Board(root).read()["requirements"][0]["title"], "已有需求")
        self.push(other)
        web = self.request("/api/state?project=demo", headers=self.auth)
        self.assertNotIn(secret, str(web))
        self.assertNotIn(repo.name, str(web))
        for state in (web, other.model(), Board(root).model()):
            self.assertEqual(len(state["recentSessions"]), 3)
            row = next(s for s in state["recentSessions"] if s["deviceName"] == "开发机" and s["sessionId"] == "shared-id")
            self.assertEqual((row["sessionTitle"], row["agent"], row["branch"], row["status"]),
                             ("联调", "Codex", "feat/demo", "进行中"))
            self.assertEqual(state["deviceSnapshots"][row["deviceId"]]["branches"][0]["key"], "feat/demo")
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES('shared-id',2,'failed')")
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES('child',2,'completed')")
        submit("/api/refresh", dict(project="demo", fetch=False, azure=False))
        # A device still holding the running child must not put it back on the board.
        self.push(other)
        for state in (self.request("/api/state?project=demo", headers=self.auth), other.model(), Board(root).model()):
            rows = state["recentSessions"]
            self.assertEqual(len(rows), 2)
            self.assertEqual(next(r["status"] for r in rows if r["deviceName"] == "开发机"), "出错")

    def test_real_local_branches_sessions_cli_and_cloud_only_import(self):
        a, b = self.device("A"), self.device("B")
        for device in (a, b):
            name = device.device()["deviceId"]
            repo = make_repo(Path(device.config["repoPath"]))
            git(repo, "branch", "-m", "feat/private-" + name)
            device.sync(fetch=False)
            source = device.root / "sessions.json"
            write_json(source, [dict(sessionId="shared", sessionTitle="task")])
            self.cli(device, "sessions-sync", "--file", str(source), "--device-name", "Device " + name,
                     "--environment-id", "env-" + name)
        a.create_requirement(dict(title="offline branch"))
        self.push(a, b, a)
        state = b.model()
        self.assertEqual({(r["deviceName"], r["environmentId"]) for r in state["recentSessions"]},
                         {("Device A", "env-A"), ("Device B", "env-B")})
        self.assertEqual(state["myUnmergedBranches"][0]["key"], "feat/private-B")
        self.assertEqual(state["crossDeviceBranches"][0]["key"], "feat/private-A")
        self.assertFalse(state["crossDeviceBranches"][0]["isRemote"])
        self.assertNotIn("commits", state["crossDeviceBranches"][0])
        self.assertTrue(self.cli(b, "sync-cloud", "--project", "demo")["ok"])
        self.assertEqual(self.cli(a, "sync-remote-projects")["projects"][0]["requirementCount"], 1)
        c = self.root / "C"
        c.mkdir()
        local = self.start(server.create_server(root=c, port=0, realtime=False))
        self.request("/api/sync/setup", dict(self.credentials, serverUrl=self.url), target=local)
        remote = self.request("/api/sync/remote-projects", target=local)["projects"][0]
        self.assertEqual(remote["id"], "demo")
        self.assertEqual(len(remote["devices"]), 2)
        imported = self.request("/api/sync/import", dict(projectId="demo"), target=local)
        self.assertTrue(imported["ok"])
        self.assertEqual(imported["project"]["repoPath"], "")
        with patch("scanner.scan", side_effect=AssertionError("no local checkout")):
            state = Board(c).sync()
        self.assertEqual(state["requirements"][0]["title"], "offline branch")
        self.assertEqual(len(state["recentSessions"]), 2)
        self.assertEqual(set(state["deviceSnapshots"]), {"A", "B"})
        self.assertEqual(len(state["crossDeviceBranches"]), 2)
        self.assertTrue(self.request("/api/sync/now", {}, target=local)["ok"])
        self.assertEqual(set(self.request("/api/state", headers=self.auth)["deviceSnapshots"]), {"A", "B"})
        with patch("mcp_server.Board", return_value=Board(c)):
            context = mcp_server.call_tool("board_context", {})
            self.assertEqual(context["deviceSnapshots"]["A"]["branches"], ["feat/private-A"])
            self.assertIn("environmentId", context["recentSessions"][0])
            mcp_server.call_tool("board_req_upsert", {"title": "from handoff"})
        self.assertEqual(len(self.request("/api/state", headers=self.auth)["requirements"]), 2)

    def test_opt_out_never_contacts_server_and_local_config_is_masked(self):
        a = self.device("A")
        private = Board(a.root, project="private")
        private.create_requirement(dict(title="only here"))
        before = private.path.read_bytes()
        with patch.object(SyncClient, "_request", side_effect=AssertionError("disabled project sent")):
            self.assertFalse(sync_project(private)["ok"])
            with patch("mcp_server.Board", return_value=private):
                mcp_server.call_tool("board_sessions_sync", dict(sessions=[dict(sessionId="private")]))
        self.assertNotEqual(before, private.path.read_bytes())
        local = self.start(server.create_server(root=a.root, port=0))
        self.assertTrue(self.request("/api/sync/test", {}, target=local)["ok"])
        for path in ("/api/sync/config", "/api/config", "/api/state"):
            response = self.request(path, target=local)
            sync = response["sync"]
            self.assertNotIn("tokenPreview", sync)
            self.assertNotIn("hasToken", sync)
            self.assertNotIn(self.token, json.dumps(response))
            self.assertNotIn("token", sync)
        for changes in (dict(deviceName="Desk"), dict(timeoutSeconds=3)):
            self.request("/api/sync/config", dict(sync=changes), target=local)
            self.assertEqual(load_config(a.root)["sync"]["token"], self.token)
        config = (a.root / "config.json").read_bytes()
        self.request("/api/sync/config", dict(sync={"enabled": False}, projects={"private": 1}), status=400, target=local)
        self.assertEqual(config, (a.root / "config.json").read_bytes())
        self.assertEqual([r["projectId"] for r in self.cli(a, "sync-cloud", "--all")["results"]], ["demo"])
        self.assertFalse(self.request("/api/sync/now", {"project": "private"}, target=local)["ok"])
        self.assertFalse((self.cloud / "private").exists())
        self.request("/api/projects/update", dict(id="demo", syncEnabled=False), target=local)
        with patch.object(SyncClient, "_request", side_effect=AssertionError("stale opt-in")):
            self.assertFalse(sync_project(a)["ok"])
        self.assertEqual(self.request("/api/sync/now", dict(all=True), target=local)["results"], [])

    def test_uuid_hostname_and_untouched_local_text_and_cache(self):
        a = self.device("A")
        original = load_config(a.root)
        original["sync"].update(deviceId="", deviceName="")
        secret = secrets.token_hex()
        original["projects"][0]["azure"] = {"name": secret}
        write_json(a.root / "config.json", original)
        a = Board(a.root)
        a.create_requirement(dict(title="local <title>", note="password=" + secret, description="a\nb"))
        local_facts = facts()
        local_facts["azure"]["qa"] = dict(sourceSha="abc", resourceGroup=secret)
        local_facts["myUnmergedBranches"][0]["commits"] = [dict(subject=secret)]
        with patch("scanner.scan", return_value=local_facts):
            a.sync()
        a.annotate("branches", "feat/demo", {"note": self.token})
        a.annotate("prodItems", "pr42", {"note": secret})
        self.push(a)
        device_id = load_config(a.root)["sync"]["deviceId"]
        self.assertEqual(uuid.UUID(device_id).version, 4)
        self.push(Board(a.root))
        self.assertEqual(load_config(a.root)["sync"]["deviceId"], device_id)
        self.assertEqual(Board(a.root).model()["sync"]["deviceName"], socket.gethostname())
        data = (self.cloud / "demo" / "state.json").read_text(encoding="utf-8")
        for private in (secret, self.token, "repoPath", "azure", "obsidianMemoPath", "obsidianRequirementsPath",
                        "resourceGroup", "commits", "config.json"):
            self.assertNotIn(private, data)
        state = a.read()
        self.assertEqual(state["facts"], local_facts)
        self.assertEqual(state["annotations"]["prodItems"]["pr42"]["note"], secret)
        self.assertEqual(state["requirements"][0]["note"], "password=" + secret)
        self.assertEqual(state["requirements"][0]["title"], "local <title>")
        self.assertEqual(json.loads(data)["requirements"][0]["description"], "a\nb")

    def test_unavailable_server_does_not_break_local_or_mcp_saves(self):
        a = self.device("A")
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            settings = load_config(a.root)
            settings["sync"].update(serverUrl="http://%s:%s" % reserved.getsockname(), timeoutSeconds=1)
            write_json(a.root / "config.json", settings)
            a = Board(a.root)
            result = sync_project(a)
            self.assertFalse(result["ok"])
            self.assertEqual(a.model()["sync"]["lastSyncError"], result["error"])
            with patch("mcp_server.Board", return_value=a):
                row = mcp_server.call_tool("board_req_upsert", dict(title="still local"))
            self.assertEqual(row["title"], "still local")
            a.update_requirement(row["id"], dict(status="doing"))
            with patch("scanner.scan", return_value=facts()):
                self.assertEqual(a.sync()["requirements"][0]["status"], "doing")
        settings["sync"].update(self.options)
        write_json(a.root / "config.json", settings)
        self.push(Board(a.root))
        self.assertIsNone(a.model()["sync"]["lastSyncError"])

    def test_background_push_rechecks_edits_made_while_waiting(self):
        a = self.device("A")
        local = self.start(server.create_server(root=a.root, port=0))
        sent, resume, finished = threading.Event(), threading.Event(), threading.Event()
        real_push = SyncClient.sync_project
        real_run = local.cloud._run

        def paused(client, key, payload):
            sent.set()
            resume.wait(5)
            return real_push(client, key, payload)

        def tracked(board):
            try:
                real_run(board)
            finally:
                finished.set()

        with patch.object(SyncClient, "sync_project", paused), patch.object(local.cloud, "_run", tracked):
            try:
                self.request("/api/requirements/create", dict(title="first"), target=local)
                self.assertTrue(sent.wait(2))
                self.request("/api/requirements/update", dict(id="REQ-001", title="second"), target=local)
                self.assertEqual(a.read()["requirements"][0]["title"], "second")
            finally:
                resume.set()
            self.assertTrue(finished.wait(5))
        self.assertEqual(self.request("/api/state", headers=self.auth)["requirements"][0]["title"], "second")
        self.assertEqual(a.read()["requirements"][0]["title"], "second")

    def test_opt_out_during_request_discards_response(self):
        a, b = self.device("A"), self.device("B")
        b.create_requirement(dict(title="remote only"))
        self.push(b)
        local = self.start(server.create_server(root=a.root, port=0, realtime=False))
        real_push = SyncClient.sync_project

        def disable(client, key, payload):
            reply = real_push(client, key, payload)
            self.request("/api/sync/config", {"project": "demo", "syncEnabled": False}, target=local)
            return reply

        with patch.object(SyncClient, "sync_project", disable):
            self.assertFalse(sync_project(a)["ok"])
        self.assertEqual(a.read()["requirements"], [])
        self.assertFalse(a.path.exists())

    def test_cross_device_refresh_timestamp_and_cloud_edits(self):
        a = self.device("A")
        a.create_requirement(dict(title="task", sessionId="one", sessionTitle="before"))
        self.push(a)
        a.update_requirement("REQ-001", dict(sessionId="one", sessionTitle="after"))
        self.push(a)
        self.request("/api/requirements/REQ-001", dict(note="from browser", sessionId="two"), method="PATCH",
                     headers=self.auth)
        self.push(a)
        row = a.read()["requirements"][0]
        self.assertEqual(row["note"], "from browser")
        self.assertEqual(row["sessions"][0]["sessionTitle"], "after")
        self.assertEqual([s["deviceId"] for s in row["sessions"]], ["A", "cloud"])
        self.request("/api/requirements/REQ-001", method="DELETE", headers=self.auth)
        self.push(a)
        self.assertFalse(a.read()["requirements"])

    def test_bearer_required_health_static_and_malformed_payload(self):
        self.assertEqual(self.request("/healthz"), dict(ok=True, mode="cloud", service="release-board-sync"))
        for path in ("/", "/board.css", "/board.js", "/static/index.html", "/assets/app.ico"):
            self.assertTrue(self.request(path, raw=True)[0])
        for route in ("/api/state", "/api/projects", "/api/requirements", "/api/requirements/REQ-001",
                      "/api/entry", "/api/report/weekly", "/api/sync/projects", "/api/sync/project/demo"):
            self.request(route, status=401)
            self.request(route, {}, headers={"Authorization": "Bearer " + secrets.token_urlsafe()}, status=401)
        self.request("/assets/../config.json", status=404)
        self.request("/api/sync/project/..", {}, headers=self.auth, status=400)
        self.request("/api/sync/project/demo", dict(requirements=[dict(id="REQ-001", title="invalid", status="bad")]),
                     headers=self.auth, status=400)
        self.request("/api/sync/project/demo", dict(deviceId="A", deviceSnapshots={"B": dict(syncedAt="2026-01-01")}),
                     headers=self.auth, status=400)
        self.assertFalse((self.cloud / "demo").exists())
        bad = SyncClient(dict(self.options, token=secrets.token_urlsafe())).test_connection()
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], EXPIRED)

    def test_cookie_login_origin_protection_expiry_logout_and_rate_limit(self):
        self.assertFalse(self.request("/api/auth/status")["authenticated"])
        _, headers = self.request("/api/auth/setup", self.credentials, raw=True)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        session = {"Cookie": cookie.split(";")[0]}
        self.assertTrue(self.request("/api/auth/status", headers=session)["authenticated"])
        self.request("/api/state", status=401, headers={"Cookie": session["Cookie"] + "x"})
        self.request("/api/sync/projects", status=401, headers=session)
        self.request("/api/projects", dict(id="demo"), headers=session, status=403)
        origin = dict(session, Origin=self.url)
        self.request("/api/projects", dict(id="demo", name="Demo"), headers=origin)
        created = self.request("/api/requirements", dict(title="browser"), headers=dict(session, Referer=self.url + "/"))
        req = created["requirements"][0]["id"]
        for method in ("PATCH", "DELETE"):
            self.request("/api/requirements/" + req, {}, method=method, headers=dict(session, Origin="null"), status=403)
        changed = self.request("/api/requirements/" + req, dict(note="approved"), method="PATCH", headers=origin)
        self.assertIn("note", changed["requirements"][0]["userLockedFields"])
        self.request("/api/entry", dict(key="origin/feat/work", summary="branch"), headers=origin)
        self.assertIn("browser", self.request("/api/report/weekly", headers=session)["report"])
        model = self.request("/api/state", headers=session)
        self.assertEqual(model["activeProjectId"], "demo")
        self.assertEqual(model["mode"], "cloud")
        self.assertEqual(model["entries"]["feat/work"]["summary"], "branch")
        self.assertEqual(model["projects"][0]["requirementCount"], 1)
        self.request("/api/requirements/" + req, method="DELETE", headers=origin)
        self.assertIn(req, self.remote.store.read("demo")["deletedRequirements"])
        self.assertEqual(self.request("/api/sync/projects", headers=self.auth)["projects"][0]["requirementCount"], 0)
        _, logout = self.request("/api/auth/logout", {}, headers=origin, raw=True)
        self.assertIn("Max-Age=0", logout["Set-Cookie"])
        _, secure = self.request("/api/auth/login", self.credentials, headers={"X-Forwarded-Proto": "https"}, raw=True)
        self.assertIn("Secure", secure["Set-Cookie"])
        with patch("sync_server.time.time", return_value=10**10):
            self.assertFalse(self.request("/api/auth/status", headers=session)["authenticated"])
        for _ in range(10):
            self.request("/api/auth/login", dict(self.credentials, password=secrets.token_urlsafe()), status=401)
        self.request("/api/auth/login", self.credentials, status=429)

    def test_owner_setup_hash_restart_bootstrap_and_optional_legacy_access(self):
        path = self.cloud / "auth.json"
        initial = dict(mode="cloud", setupRequired=True, authenticated=False, username=None, displayName=None,
                       forbidden=False, externalAuth=False, loginUrl=None)
        self.assertEqual(self.request("/api/auth/status"), initial)
        for bad in ({"username": "a"}, {"username": "x" * 41}, {"username": "unsafe/dir"},
                    {"username": "新用户"}, {"password": "tiny"}, {"password": "x" * 129}):
            self.request("/api/auth/setup", {**self.credentials, **bad}, status=400)
        self.assertEqual(self.request("/api/auth/status"), initial)
        for headers in ({"Origin": "https://example.org"}, {"Sec-Fetch-Site": "cross-site"}):
            self.request("/api/auth/setup", self.credentials, status=403, headers=headers)
        body = dict(self.credentials, username="  Board.Owner  ")
        raw, headers = self.request("/api/auth/setup", body, headers={"Origin": self.url}, raw=True)
        self.assertEqual(json.loads(raw), dict(ok=True, authenticated=True, username="Board.Owner"))
        self.assertIn("Max-Age=2592000", headers["Set-Cookie"])
        session = {"Cookie": headers["Set-Cookie"].split(";")[0]}
        self.request("/api/auth/setup", self.credentials, status=409)
        data = json.loads(path.read_text())
        self.assertNotIn(body["password"], str(data))
        self.assertNotIn(self.token, str(data))
        salt = bytes.fromhex(data["user"]["salt"])
        self.assertEqual(len(salt), 16)
        expected = hashlib.pbkdf2_hmac("sha256", body["password"].encode(), salt, 200_000)
        self.assertEqual(data["user"]["passwordHash"], expected.hex())
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.request("/api/auth/login", dict(token=self.token), status=400)
        with patch.dict(os.environ, ADMIN_USERNAME="Another", ADMIN_PASSWORD=secrets.token_hex()):
            restarted = self.start(sync_server.create_server("127.0.0.1", 0, data_dir=self.cloud))
            boot = self.start(sync_server.create_server("127.0.0.1", 0, data_dir=self.root / "bootstrap"))
            self.request("/api/projects", headers=self.auth, status=401, target=restarted)
            self.request("/api/auth/setup", body, status=409, target=boot)
            result = self.request("/api/auth/login", dict(username="another", password=os.environ["ADMIN_PASSWORD"]),
                                  target=boot)
            self.assertEqual(result["username"], "Another")
        self.assertEqual(self.request("/api/auth/status", headers=session, target=restarted),
                         dict(initial, setupRequired=False, authenticated=True, username="Board.Owner",
                              displayName="Board.Owner"))
        self.request("/api/auth/login", dict(self.credentials, username="board.owner"), target=restarted)
        self.request("/api/auth/devices", headers=self.auth, status=403)
        self.request("/api/auth/logout", {}, headers=dict(session, Origin=self.url))
        self.request("/api/projects", headers=session, status=401, target=restarted)

    def web_session(self):
        _, headers = self.request("/api/auth/setup", self.credentials, raw=True)
        return {"Cookie": headers["Set-Cookie"].split(";")[0], "Origin": self.url}

    def test_one_time_browser_approval_sync_and_revocation(self):
        session = self.web_session()
        device = dict(deviceName="开发电脑", deviceId="work")
        old = self.request("/api/auth/login", dict(self.credentials, issueToken=True, **device))
        ticket = self.request("/api/auth/browser/start", device)
        key = ticket["loginId"]
        self.assertRegex(key, r"^[\w-]{32}$")
        self.assertRegex(ticket["userCode"], r"^[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}$")
        self.assertEqual(ticket["authorizePath"], "/?authorize=" + key)
        self.assertEqual(ticket["expiresIn"], 300)
        path = self.cloud / "auth.json"
        stored = json.loads(path.read_bytes())["browserLogins"][key]
        self.assertEqual(stored["expiresAt"] - stored["createdAt"], 300)
        self.assertEqual(stored["pollSecretHash"], hashlib.sha256(ticket["pollSecret"].encode()).hexdigest())
        self.assertNotIn(ticket["pollSecret"], str(stored))
        get = "/api/auth/browser/request/" + key
        self.request(get, status=401)
        self.request(get, headers=self.auth, status=401)
        request = self.request(get, headers=session)
        self.assertEqual(request, dict(ok=True, status="pending", loginId=key, deviceName=device["deviceName"],
                                       userCode=ticket["userCode"], expiresAt=stored["expiresAt"]))
        poll = dict(loginId=key, pollSecret=ticket["pollSecret"])
        self.request("/api/auth/browser/poll", dict(poll, pollSecret="incorrect"), status=401)
        self.assertEqual(self.request("/api/auth/browser/poll", poll), dict(ok=True, status="pending"))
        approve = "/api/auth/browser/approve"
        decision = dict(loginId=key, decision="approve")
        self.request(approve, decision, status=401)
        self.request(approve, decision, headers=self.auth, status=401)
        self.request(approve, decision, headers=dict(session, Origin="https://example.com"), status=403)
        self.request(approve, dict(decision, decision="invalid"), headers=session, status=400)
        self.assertEqual(self.request(approve, decision, headers=session),
                         dict(ok=True, status="approved", deviceName=device["deviceName"]))
        self.request(approve, decision, headers=session, status=409)
        self.assertEqual(self.request(get, headers=session), dict(request, status="approved"))
        self.request("/api/auth/browser/poll", dict(poll, pollSecret="incorrect"), status=401)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request("/api/auth/browser/poll", poll), range(2)))
        self.assertCountEqual([r["status"] for r in results], ["approved", "expired"])
        result = next(r for r in results if r["status"] == "approved")
        self.assertEqual(result["username"], self.credentials["username"])
        self.assertTrue(result["token"].startswith("rbdev_"))
        self.assertNotIn(result["token"].encode(), path.read_bytes())
        self.assertFalse(json.loads(path.read_bytes())["browserLogins"])
        self.request(get, headers=session, status=404)
        auth = {"Authorization": "Bearer " + result["token"]}
        self.request("/api/sync/projects", headers={"Authorization": "Bearer " + old["token"]}, status=401)
        self.request("/api/sync/project/demo", dict(deviceId="work"), headers=auth)
        devices = self.request("/api/auth/devices", headers=session)["devices"]
        self.assertEqual([d["deviceName"] for d in devices], ["开发电脑"])
        self.request("/api/auth/devices/revoke", dict(id=devices[0]["id"]), headers=session)
        self.request("/api/sync/projects", headers=auth, status=401)
        self.assertTrue(self.request("/api/auth/status", headers=session)["authenticated"])

    def test_browser_login_deny_expire_prune_and_throttle(self):
        session = self.web_session()
        start, approve, poll = ("/api/auth/browser/" + op for op in ("start", "approve", "poll"))
        self.request(start, dict(deviceName="bad\nname"), status=400)
        t = self.request(start, {})
        self.request(approve, dict(loginId=t["loginId"], decision="deny"), headers=session)
        self.assertEqual(self.request(poll, t), dict(ok=True, status="denied"))
        self.assertEqual(self.request(poll, t), dict(ok=True, status="expired"))
        t = self.request(start, {})
        pending = self.request(start, {})
        self.request(approve, dict(loginId=t["loginId"], decision="approve"), headers=session)
        with patch.object(sync_server, "MAX_BROWSER_LOGINS", 2):
            self.request(start, {}, status=429)
        for _ in range(15):
            self.request(start, {})
        self.request(start, {}, status=429)
        expires = max(t["expiresAt"] for t in json.loads((self.cloud / "auth.json").read_bytes())["browserLogins"].values())
        with patch("sync_server.time.time", return_value=expires):
            self.request("/api/auth/browser/request/" + pending["loginId"], headers=session, status=404)
            self.assertEqual(self.request(poll, t), dict(ok=True, status="expired"))
        self.request("/api/auth/browser/request/" + pending["loginId"], headers=session, status=404)
        self.request(approve, dict(loginId=t["loginId"], decision="approve"), headers=session, status=404)
        self.assertFalse(json.loads((self.cloud / "auth.json").read_bytes())["browserLogins"])

    def test_desktop_browser_login_cancel_deny_expire_import_and_change_server(self):
        session = self.web_session()
        board = self.device("local")
        # Exercise explicit import and cancellation without the separate automatic importer.
        local = self.start(server.create_server(board, port=0, realtime=False))
        path = board.root / "config.json"
        initial = path.read_bytes()
        self.remote.store.create(dict(id="cloud", name="Cloud"))

        def desktop(action, **body):
            return self.request("/api/sync/browser-login/" + action, body, target=local)

        def start(**kwargs):
            result = desktop("start", serverUrl=self.url + "/", deviceName="开发机", **kwargs)
            self.assertEqual(result["authorizeUrl"], self.url + "/?authorize=" + result["loginId"])
            self.assertNotIn("pollSecret", result)
            self.assertNotIn(self.token, str(result))
            self.assertNotIn(local.pending_browser_login["pollSecret"].encode(), path.read_bytes())
            return result["loginId"]

        key = start()
        self.assertEqual(desktop("poll", loginId="unrelated")["status"], "expired")
        self.assertEqual(desktop("poll", loginId=key)["status"], "pending")
        self.assertEqual(desktop("cancel"), dict(ok=True))
        self.assertIsNone(local.pending_browser_login)
        self.assertEqual(desktop("poll", loginId=key)["status"], "expired")
        key = start()
        self.request("/api/auth/browser/approve", dict(loginId=key, decision="deny"), headers=session)
        self.assertEqual(desktop("poll", loginId=key)["status"], "denied")
        self.assertIsNone(local.pending_browser_login)
        key = start()
        local.pending_browser_login["expiresAt"] = 0
        self.assertEqual(desktop("poll", loginId=key)["status"], "expired")
        self.assertEqual(initial, path.read_bytes())
        key = start()
        self.request("/api/auth/browser/approve", dict(loginId=key, decision="approve"), headers=session)
        result = desktop("poll", loginId=key)
        self.assertEqual((result["status"], result["imported"]), ("approved", 1))
        self.assertEqual([r["projectId"] for r in result["results"] if r["ok"]], ["demo", "cloud"])
        self.assertTrue(result["sync"]["authenticated"])
        self.assertNotIn("token", result["sync"])
        self.assertIsNone(local.pending_browser_login)
        current = load_config(board.root)
        self.assertEqual(current["projects"][:2], board.settings["projects"])
        self.assertEqual(current["sync"]["deviceName"], "开发机")
        self.assertEqual(current["sync"]["deviceId"], "local")
        other = self.start(sync_server.create_server("127.0.0.1", 0, data_dir=self.root / "other"))
        url = "http://%s:%d" % other.server_address
        _, headers = self.request("/api/auth/setup", self.credentials, target=other, raw=True)
        other.store.create(dict(id="another", name="Another"))
        key = desktop("start", serverUrl=url, importAll=False)["loginId"]
        self.request("/api/auth/browser/approve", dict(loginId=key, decision="approve"), target=other,
                     headers={"Cookie": headers["Set-Cookie"].split(";")[0], "Origin": url})
        result = desktop("poll", loginId=key)
        self.assertEqual((result["imported"], result["results"]), (0, []))
        current = load_config(board.root)
        self.assertEqual(len(current["projects"]), 3)
        self.assertFalse(any(p["syncEnabled"] for p in current["projects"]))
        self.assertEqual([p["id"] for p in other.store.projects()], ["another"])

    def test_cancellation_during_one_time_pickup_discards_and_revokes_credential(self):
        session = self.web_session()
        local = self.start(server.create_server(root=self.root / "desktop", port=0))
        base = "/api/sync/browser-login/"
        ticket = self.request(base + "start", dict(serverUrl=self.url), target=local)
        body = dict(loginId=ticket["loginId"])
        self.request("/api/auth/browser/approve", dict(body, decision="approve"), headers=session)
        received, release = threading.Event(), threading.Event()
        original = SyncClient.poll_browser_login

        def hold(client, pending):
            result = original(client, pending)
            received.set()
            release.wait(4)
            return result

        with patch.object(SyncClient, "poll_browser_login", hold), ThreadPoolExecutor(max_workers=1) as pool:
            polling = pool.submit(self.request, base + "poll", body, target=local)
            try:
                self.assertTrue(received.wait(3))
                self.request(base + "cancel", body, target=local)
            finally:
                release.set()
            self.assertEqual(polling.result(), dict(ok=True, status="expired"))
        self.assertIsNone(local.pending_browser_login)
        self.assertFalse((local.root / "config.json").exists())
        self.assertFalse(self.request("/api/auth/devices", headers=session)["devices"])

    def test_uncollected_device_is_removed_on_expiry_or_revocation(self):
        session = self.web_session()
        for revoke in (False, True):
            ticket = self.request("/api/auth/browser/start", {})
            key = ticket["loginId"]
            self.request("/api/auth/browser/approve", dict(loginId=key, decision="approve"), headers=session)
            device, = self.request("/api/auth/devices", headers=session)["devices"]
            if revoke:
                self.request("/api/auth/devices/revoke", dict(id=device["id"]), headers=session)
            else:
                expires = self.request("/api/auth/browser/request/" + key, headers=session)["expiresAt"]
                with patch("sync_server.time.time", return_value=expires):
                    self.assertFalse(self.request("/api/auth/devices", headers=session)["devices"])
            self.assertEqual(self.request("/api/auth/browser/poll", ticket), dict(ok=True, status="expired"))
            self.assertFalse(json.loads((self.cloud / "auth.json").read_bytes())["browserLogins"])

    def use_portal(self, **env):
        portal = self.start(Portal())
        self.cloud = self.root / "delegated"
        with patch.dict(os.environ, {**portal.env, **env}):
            self.remote = self.start(sync_server.create_server("127.0.0.1", 0, data_dir=self.cloud,
                                                              token=self.token, cookie_secure=False))
        self.url = "http://%s:%d" % self.remote.server_address
        return portal

    def test_external_auto_login_browser_approval_and_logout(self):
        portal = self.use_portal(ADMIN_USERNAME="Ignored", ADMIN_PASSWORD=secrets.token_hex())
        expected = dict(mode="cloud", setupRequired=False, externalAuth=True, authenticated=False,
                        username=None, displayName=None, loginUrl=portal.env["EXTERNAL_AUTH_LOGIN_URL"], forbidden=False)
        self.assertEqual(self.request("/api/auth/status"), expected)
        self.request("/api/projects", headers=self.auth, status=401)
        self.request("/api/auth/setup", self.credentials, status=409)
        self.assertIsNone(json.loads((self.cloud / "auth.json").read_bytes())["user"])
        pair = portal.sign_in(portal.users["Demo"])
        session = {"Cookie": "unrelated=skip; " + pair + "; other=omit", "Origin": self.url}
        status = self.request("/api/auth/status", headers=session)
        self.assertEqual(status, dict(expected, authenticated=True, username="Demo", displayName="示例账号"))
        self.assertEqual(portal.calls, [("/api/auth/me", pair)])
        self.request("/api/sync/projects", headers=session, status=401)
        self.request("/api/projects", dict(name="Demo"), headers=session)
        self.request("/api/auth/password", {}, headers=session, status=400)
        local = self.start(server.create_server(root=self.root / "desktop", port=0))
        probe = self.request("/api/sync/server-status?serverUrl=" + self.url, target=local)
        self.assertEqual(probe, dict(ok=True, setupRequired=False, serverUrl=self.url,
                                     externalAuth=True, loginUrl=expected["loginUrl"]))
        start = self.request("/api/sync/browser-login/start", dict(serverUrl=self.url), target=local)
        key = start["loginId"]
        info = self.request("/api/auth/browser/request/" + key, headers=session)
        self.assertEqual(info["userCode"], start["userCode"])
        approve = dict(loginId=key, decision="approve")
        self.request("/api/auth/browser/approve", approve, headers=dict(session, Origin="null"), status=403)
        self.request("/api/auth/browser/approve", approve, headers=session)
        result = self.request("/api/sync/browser-login/poll", dict(loginId=key), target=local)
        self.assertEqual((result["status"], result["sync"]["username"], result["imported"]), ("approved", "Demo", 1))
        self.assertTrue(result["results"][0]["ok"])
        self.assertTrue(all(call == ("/api/auth/me", pair) for call in portal.calls))
        self.assertNotIn(pair.encode(), (self.cloud / "auth.json").read_bytes())
        self.request("/api/auth/logout", {}, headers=dict(session, Origin="null"), status=403)
        _, headers = self.request("/api/auth/logout", {}, headers=session, raw=True)
        self.assertEqual(headers.get_all("Set-Cookie"), ["portal_session=; Path=/; Max-Age=0; HttpOnly"])
        self.assertNotIn(pair, portal.sessions)
        self.assertEqual(self.request("/api/auth/status", headers=session), expected)
        self.assertTrue(self.request("/api/sync/devices", target=local)["devices"][0]["current"])

    def test_external_password_cookie_proxy_and_account_scoped_devices(self):
        portal = self.use_portal()
        credentials = dict(username="Demo", password=portal.password)
        raw, headers = self.request("/api/auth/login", credentials, raw=True)
        self.assertEqual(json.loads(raw), dict(ok=True, authenticated=True, username="Demo"))
        self.assertEqual(len(headers.get_all("Set-Cookie")), 1)
        self.assertTrue(headers["Set-Cookie"].endswith("; Path=/; HttpOnly; SameSite=Lax"))
        pair = headers["Set-Cookie"].split(";")[0]
        self.assertIn(pair, portal.sessions)
        session = {"Cookie": pair, "Origin": self.url}
        self.assertTrue(self.request("/api/auth/status", headers=session)["authenticated"])
        device = dict(credentials, issueToken=True, deviceId="shared")
        result, headers = self.request("/api/auth/login", device, raw=True)
        self.assertIsNone(headers.get("Set-Cookie"))
        self.assertEqual(list(portal.sessions), [pair])
        self.assertEqual(portal.calls[-1][0], "/api/auth/logout")
        auth = {"Authorization": "Bearer " + json.loads(result)["token"]}
        first = self.request("/api/auth/devices", headers=auth)["devices"][0]
        self.assertTrue(first["current"])
        other = self.request("/api/auth/login", dict(device, username="Other"))
        second = {"Authorization": "Bearer " + other["token"]}
        self.assertEqual(len(self.request("/api/auth/devices", headers=second)["devices"]), 1)
        self.request("/api/auth/devices/revoke", dict(id=first["id"]), headers=second, status=404)
        portal.sessions[pair] = dict(portal.users["Demo"], username="DEMO")
        self.assertEqual([dict(first, current=False)], self.request("/api/auth/devices", headers=session)["devices"])
        self.request("/api/auth/devices/revoke", dict(id=first["id"]), headers=session)
        self.request("/api/auth/devices", headers=auth, status=401)
        _, headers = self.request("/api/auth/logout", {}, headers=second, raw=True)
        self.assertIsNone(headers.get("Set-Cookie"))
        self.request("/api/auth/devices", headers=second, status=401)
        local = self.start(server.create_server(root=self.root / "desktop", port=0))
        result = self.request("/api/sync/login", dict(credentials, serverUrl=self.url), target=local)
        self.assertEqual(result["sync"]["username"], "Demo")
        self.assertEqual(list(portal.sessions), [pair])
        password = dict(currentPassword=portal.password, newPassword=secrets.token_hex())
        result = self.request("/api/sync/password", password, target=local, status=400)
        self.assertEqual(result["error"], "密码由主站账号统一管理，请前往主站修改。")

    def test_external_forbidden_and_invalid_users_never_leak_cookies(self):
        portal = self.use_portal()
        pair = portal.sign_in(portal.users["Member"])
        session = {"Cookie": pair, "Origin": self.url}
        state = self.request("/api/auth/status", headers=session)
        self.assertFalse(state["authenticated"])
        self.assertTrue(state["forbidden"])
        self.request("/api/projects", headers=session, status=403)
        self.request("/api/auth/browser/approve", {}, headers=session, status=403)
        for name, status in (("Member", 403), ("Inactive", 401), ("Unknown", 401)):
            for direct in (False, True):
                login_body = dict(username=name, password=portal.password, issueToken=direct)
                _, headers = self.request("/api/auth/login", login_body, raw=True, status=status)
                self.assertIsNone(headers.get("Set-Cookie"))
                self.assertEqual(list(portal.sessions), [pair])
        portal.logout_error = True
        _, headers = self.request("/api/auth/logout", {}, headers=session, raw=True)
        self.assertIn("portal_session=; Max-Age=0", headers["Set-Cookie"])
        for user in ({"username": " "}, portal.users["Inactive"], None, "bad"):
            portal.sessions[pair] = user
            result = self.request("/api/auth/status", headers=session)
            self.assertFalse(result["authenticated"] or result["forbidden"])

    def test_external_login_no_redirects_limits_and_optional_roles(self):
        portal = self.use_portal(EXTERNAL_AUTH_ALLOWED_ROLES="")
        session = {"Cookie": portal.sign_in(portal.users["Member"])}
        self.assertTrue(self.request("/api/auth/status", headers=session)["authenticated"])
        for i in range(10):
            portal.status = (302, 403, 500)[i % 3]
            self.request("/api/auth/login", self.credentials, status=403 if portal.status == 403 else 401)
        self.request("/api/auth/login", self.credentials, status=429)
        self.assertEqual([p for p, _ in portal.calls], ["/api/auth/me"] + ["/api/auth/login"] * 10)

    def test_invalid_external_config_fails_closed(self):
        for key, values in (("EXTERNAL_AUTH_BASE_URL", ["file:///tmp", "https://user@example.com",
                                                       "http://bad host", "http://example.com/#invalid",
                                                       "http://example.com:70000", "https://example.com?x"]),
                            ("EXTERNAL_AUTH_LOGIN_URL", ["javascript:alert(1)", "https://example.com\\@host"]),
                            ("EXTERNAL_AUTH_COOKIE", ["bad name", "x=y", "bad;cookie", "x\r\ninvalid"])):
            for invalid in values:
                env = dict(EXTERNAL_AUTH_BASE_URL="http://portal-app:3000")
                env[key] = invalid
                with self.subTest(key=key, value=invalid), patch.dict(os.environ, env):
                    with self.assertRaisesRegex(ValueError, key):
                        sync_server.create_server(port=0, data_dir=self.root / "bad")
        self.assertFalse((self.root / "bad").exists())

    def test_setup_is_atomic_and_rate_limited(self):
        def attempt(i):
            with closing(HTTPConnection(*self.remote.server_address, timeout=12)) as conn:
                conn.request("POST", "/api/auth/setup", json.dumps(dict(self.credentials, username=f"Owner{i}")),
                             {"Content-Type": "application/json"})
                return conn.getresponse().status
        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertCountEqual(list(executor.map(attempt, range(2))), [200, 409])
        for _ in range(9):
            self.request("/api/auth/setup", self.credentials, status=409)
        self.request("/api/auth/setup", self.credentials, status=429)
        with patch("sync_server.time.monotonic", return_value=10**10):
            self.request("/api/auth/setup", self.credentials, status=409)

    def test_device_rotation_hash_expiry_and_sensitive_payloads(self):
        body = dict(self.credentials, deviceId="desktop", deviceName="Desktop", issueToken=True)
        first = self.request("/api/auth/setup", body)["token"]
        second = self.request("/api/auth/login", body)["token"]
        auth = {"Authorization": "Bearer " + second}
        self.assertNotEqual(first, second)
        self.request("/api/sync/projects", headers={"Authorization": "Bearer " + first}, status=401)
        other = self.request("/api/auth/login", dict(body, deviceId="other"))["token"]
        store = json.loads((self.cloud / "auth.json").read_text())
        self.assertNotIn(second, str(store))
        self.assertNotIn(other, str(store))
        session = store["sessions"][0]
        self.assertEqual(session["expiresAt"] - session["createdAt"], 90 * 86400)
        self.assertEqual(session["tokenHash"], hashlib.sha256(second.encode()).hexdigest())
        self.request("/api/sync/project/demo", dict(deviceId="other"), headers=auth, status=403)
        project = dict(entries={"branch": dict(note=second, summary="mentions " + other)})
        shared = self.request("/api/sync/project/demo", project, headers=auth)
        for sensitive in (second, other):
            self.assertNotIn(sensitive, str(shared))
            self.assertNotIn(sensitive, (self.cloud / "demo" / "state.json").read_text())
        with patch("sync_server.time.time", return_value=session["createdAt"] + 60):
            devices = self.request("/api/auth/devices", headers=auth)["devices"]
            self.assertEqual(devices[0]["lastSeenAt"], session["createdAt"] + 60)
            self.assertNotIn("tokenHash", str(devices))
            self.assertNotIn("browser", str(devices))
        with patch("sync_server.time.time", return_value=session["expiresAt"]):
            self.request("/api/sync/projects", headers=auth, status=401)
        self.request("/api/auth/logout", {}, headers=auth)
        self.request("/api/auth/devices", headers=auth, status=401)

    def test_cookie_password_change_and_name_only_cloud_projects(self):
        _, headers = self.request("/api/auth/setup", self.credentials, raw=True)
        session = {"Cookie": headers["Set-Cookie"].split(";")[0], "Origin": self.url}
        masked = dict(self.credentials, issueToken=True)
        raw, old = self.request("/api/auth/login", masked, raw=True)
        other = {"Authorization": "Bearer " + json.loads(raw)["token"]}
        for name, slug in ((" Release Board! ", "release-board"), ("需求中心", "project"),
                           ("另一个项目", "project-2"), ("CON", "project-con")):
            project = self.request("/api/projects", dict(name=name), headers=session)["project"]
            self.assertEqual((project["id"], project["name"]), (slug, name.strip()))
        self.request("/api/projects", dict(name="   "), headers=session, status=400)
        self.request("/api/auth/password", {}, status=401)
        change = dict(currentPassword=self.credentials["password"], newPassword=secrets.token_hex())
        self.request("/api/auth/password", dict(change, currentPassword=secrets.token_hex()), headers=session, status=400)
        self.request("/api/auth/password", dict(change, newPassword="short"), headers=session, status=400)
        self.request("/api/auth/password", change, headers=dict(session, Origin="null"), status=403)
        _, changed = self.request("/api/auth/password", change, headers=session, raw=True)
        fresh = {"Cookie": changed["Set-Cookie"].split(";")[0]}
        self.assertEqual(self.request("/api/auth/devices", headers=fresh)["devices"], [])
        for stale in (session, other, {"Cookie": old["Set-Cookie"].split(";")[0]}):
            self.request("/api/projects", headers=stale, status=401)
        with patch("sync_server.time.time", return_value=10**10):
            self.request("/api/projects", headers=fresh, status=401)
        self.request("/api/auth/login", self.credentials, status=401)
        self.request("/api/auth/login", dict(self.credentials, password=change["newPassword"]))

    def test_concurrent_browser_creations_update_index_and_do_not_reuse_ids(self):
        self.request("/api/projects", dict(id="demo"), headers=self.auth)
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(lambda n: self.request("/api/requirements", dict(title=str(n)), headers=self.auth),
                              range(8)))
        model = self.request("/api/state", headers=self.auth)
        self.assertEqual(len({r["id"] for r in model["requirements"]}), 8)
        self.assertEqual(model["projects"][0]["requirementCount"], 8)
        self.assertTrue((self.cloud / "projects.json").is_file())


if __name__ == "__main__":
    unittest.main()

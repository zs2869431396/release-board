"""Release Board v3. All checkouts, databases, clients and releases are disposable."""
import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import threading
import time
import tomllib
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import ai_connect
import mcp_server
import scanner
import server
import sync_engine
import sync_server
import updater
from state_store import (APP_VERSION, ROOT, Board, add_project, auto_bind_projects, load_config,
                         save_config, write_json)
from tests.test_release_board import t3_database
from tests.test_v2 import git, make_repo


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-")))
        self.t3 = self.root / "t3"
        self.local = self.root / "local"
        self.home = self.root / "clients"
        self.enterContext(patch.dict(os.environ, T3_USERDATA_DIR=str(self.t3),
                                     RELEASE_BOARD_DATA_DIR=str(self.local), RELEASE_BOARD_AI_HOME=str(self.home),
                                     RELEASE_BOARD_APP_EXE="", RELEASE_BOARD_UPDATE_KEY="", SYNC_TOKEN="",
                                     EXTERNAL_AUTH_BASE_URL="", ADMIN_USERNAME="", ADMIN_PASSWORD=""))
        self.enterContext(patch("tempfile.tempdir", str(self.root)))

    def start(self, service):
        worker = threading.Thread(target=service.serve_forever, args=(.02,), daemon=True)
        worker.start()
        self.addCleanup(service.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(service.shutdown)
        return service

    def request(self, service, path, data=None, *, token=None, headers=None, status=200, binary=False):
        with closing(HTTPConnection(*service.server_address, timeout=6)) as conn:
            fields = {"Content-Type": "application/json", **(headers or {})}
            if token:
                fields["Authorization"] = "Bearer " + token
            conn.request("GET" if data is None else "POST", "/api/" + path,
                         None if data is None else json.dumps(data), fields)
            with conn.getresponse() as response:
                body = response.read()
                self.assertEqual(response.status, status, path)
                if binary:
                    self.assertEqual(response.getheader("Content-Type"), "application/octet-stream")
                    self.assertEqual(int(response.getheader("Content-Length")), len(body))
                    return body
                return json.loads(body)

    def events(self, service, **headers):
        conn = self.enterContext(closing(HTTPConnection(*service.server_address, timeout=4)))
        conn.request("GET", "/api/events", headers=headers)
        response = self.enterContext(conn.getresponse())
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream; charset=utf-8")
        self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
        self.assertEqual(response.getheader("Cache-Control"), "no-cache")
        return response, server.sse_events(response)

    def until(self, check, seconds=4):
        deadline = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), deadline, "Timed out waiting for " + repr(check))
            time.sleep(.04)


class Cloud(Sandbox):
    def setUp(self):
        super().setUp()
        self.cloud = self.start(sync_server.create_server("127.0.0.1", 0, data_dir=self.root / "cloud",
                                                          cookie_secure=False))
        self.url = "http://%s:%d" % self.cloud.server_address
        self.credentials = dict(serverUrl=self.url, username="Demo", password=secrets.token_urlsafe())
        self.assertTrue(sync_engine.login(self.local, dict(self.credentials, deviceName="Office"), setup=True)["ok"])
        self.sync = load_config(self.local)["sync"]
        self.token = self.sync["token"]

    def test_sse_cookie_bearer_presence_project_and_disconnect(self):
        self.request(self.cloud, "events", status=401)
        with closing(HTTPConnection(*self.cloud.server_address, timeout=4)) as conn:
            conn.request("POST", "/api/auth/login", json.dumps(dict(username="Demo", password=self.credentials["password"])),
                         {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                cookie = response.getheader("Set-Cookie").split(";")[0]
        web, browser = self.events(self.cloud, Cookie=cookie)
        self.assertEqual(next(browser)[1]["onlineDevices"], [])
        stream, device = self.events(self.cloud, Authorization="Bearer " + self.token)
        event, ready = next(device)
        self.assertEqual(event, "ready")
        self.assertEqual(ready["projects"], [])
        self.assertEqual(ready["onlineDevices"][0]["connections"], 1)
        self.assertEqual(next(browser)[1]["type"], "presence")
        self.assertTrue(self.request(self.cloud, "auth/devices", token=self.token)["devices"][0]["online"])
        self.assertEqual(self.request(self.cloud, "state", token=self.token)["onlineDevices"][0]["username"], "Demo")
        self.request(self.cloud, "sync/heartbeat", {}, headers=dict(Cookie=cookie), status=401)
        self.assertTrue(self.request(self.cloud, "sync/heartbeat", {}, token=self.token)["ok"])
        for route, body in (("projects", dict(name="Demo")), ("requirements/create", dict(title="New")),
                            ("sync/project/demo", dict(projectId="demo"))):
            self.request(self.cloud, route, body, token=self.token)
            event, update = next(device)
            self.assertEqual((event, update["type"], update["projectId"]), ("update", "project", "demo"))
            self.assertEqual(update["versionToken"], self.cloud.store.read("demo")["versionToken"])
            self.assertEqual(next(browser)[1], update)
        stream.close()
        self.assertEqual(next(browser)[1]["onlineDevices"][0]["connections"], 0)
        with patch("sync_server.time.time", return_value=time.time() + 46):
            self.assertEqual(self.cloud.hub.online(), [])
            self.assertEqual(next(browser)[1]["onlineDevices"], [])
        self.assertFalse(self.request(self.cloud, "auth/devices", token=self.token)["devices"][0]["online"])
        self.cloud.hub.close()
        self.assertEqual(web.read(), b"")

    def test_queue_overflow_and_multiple_connections(self):
        hub = sync_server.EventHub()
        reader = hub.subscribe()
        for i in range(80):
            hub.publish("project", dict(projectId="demo", versionToken=i))
        self.assertEqual(reader.qsize(), 32)
        self.assertEqual(reader.get_nowait()["versionToken"], 48)
        session = dict(deviceId="a", username="demo", deviceName="Laptop")
        hub.presence(session, 1)
        hub.presence(session, 1)
        hub.presence(session, -1)
        with patch("sync_server.time.time", return_value=time.time() + 60):
            self.assertEqual(hub.online()[0]["connections"], 1)
        hub.close()
        self.assertFalse(hub.subscribers)

    def release(self, payload=b"synthetic installer"):
        directory = self.cloud.store.root / "releases"
        directory.mkdir(exist_ok=True)
        info = dict(file="Release-Board-Setup.exe", version="3.10.0", notes="Sample",
                    sha256=hashlib.sha256(payload).hexdigest())
        (directory / info["file"]).write_bytes(payload)
        write_json(directory / "latest.json", info)
        return directory, info

    def test_release_confinement_and_manifest(self):
        self.request(self.cloud, "client/latest", status=401)
        self.request(self.cloud, "client/download", status=401)
        self.assertEqual(self.request(self.cloud, "client/latest", token=self.token), dict(ok=True, available=False))
        self.request(self.cloud, "client/download", token=self.token, status=404)
        directory, info = self.release()
        response = self.request(self.cloud, "client/latest", token=self.token)
        self.assertEqual(response["downloadPath"], "/api/client/download")
        content = self.request(self.cloud, "client/download", token=self.token, binary=True)
        self.assertEqual(response["size"], len(content))
        self.assertEqual(hashlib.sha256(content).hexdigest(), info["sha256"])
        for change in [dict(file="../auth.json"), dict(file="..\\auth.json"), dict(file="missing.exe"),
                       dict(file="a.exe:stream"), dict(sha256="z"*64), dict(sha256="a"*63)]:
            write_json(directory / "latest.json", {**info, **change})
            for route in ("client/latest", "client/download"):
                self.request(self.cloud, route, token=self.token, status=400)
        write_json(directory / "latest.json", info)
        original = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda path: path.name == info["file"] or original(path)):
            self.request(self.cloud, "client/download", token=self.token, status=400)

    def test_update_check_install_and_sha_mismatch(self):
        directory, info = self.release()
        app = self.start(server.create_server(root=self.local, port=0, realtime=False))
        app.updates = updater.UpdateManager(self.root / "current.exe")
        app.update_key = secrets.token_hex()
        fields = {"X-Board-Update": app.update_key}
        result = self.request(app, "app/update-check")
        self.assertEqual(result, dict(ok=True, currentVersion=APP_VERSION, latestVersion=info["version"],
                                      updateAvailable=True, notes="Sample", source="server", canInstall=True))
        self.request(app, "app/update-install", {}, status=403)
        with patch("updater.launch") as launch:
            write_json(directory / "latest.json", dict(info, sha256="0"*64))
            error = self.request(app, "app/update-install", {}, headers=fields, status=400)
            self.assertIn("SHA-256", error["error"])
            launch.assert_not_called()
            self.assertFalse(list(self.root.glob("Release-Board-*.exe")))
            write_json(directory / "latest.json", info)
            self.assertTrue(self.request(app, "app/update-install", {}, headers=fields)["ok"])
            launch.assert_called_once()
            self.assertEqual(launch.call_args.args[0].read_bytes(), b"synthetic installer")

    def test_github_fallback_cache_and_no_credentials(self):
        manager = updater.UpdateManager(self.root / "current.exe")
        url = f"https://github.com/{updater.GITHUB_REPO}/releases/download/v3.1.0/Setup.exe"
        asset = dict(name="Setup.exe", browser_download_url=url, digest="sha256:" + "a"*64)
        real_json = updater.get_json

        def mock_json(address, token=None):
            if address == updater.GITHUB_LATEST:
                self.assertIsNone(token)
                return dict(tag_name="v3.1.0", body="Test", assets=[asset])
            return real_json(address, token)

        with patch("updater.get_json", side_effect=mock_json) as fetch:
            self.assertTrue(manager.check(self.sync)["canInstall"])
            self.assertEqual(manager.check({})["latestVersion"], "3.1.0")
            self.assertEqual(fetch.call_count, 2)
            self.release()
            self.assertEqual(manager.check(self.sync)["source"], "server")
        with patch("updater.github_release", return_value=dict(version="3.0.0-rc.1")):
            self.assertFalse(updater.UpdateManager().check({})["updateAvailable"])

    def test_remote_project_import_bidirectional_edits_and_no_echo(self):
        other = self.root / "second"
        self.assertTrue(sync_engine.login(other, dict(self.credentials, deviceName="Home"))["ok"])
        services = [self.start(server.create_server(root=folder, port=0)) for folder in (self.local, other)]
        for service in services:
            self.until(lambda: service.coordinator.connected and len(service.coordinator.devices) == 2)
            self.assertTrue(self.request(service, "sync/config")["realtime"]["active"])
        stream, events = self.events(services[0])
        self.assertEqual(next(events)[0], "ready")
        self.request(self.cloud, "projects", dict(id="demo", name="Demo"), token=self.token)
        self.until(lambda: all(load_config(root)["projects"] for root in (self.local, other)))
        self.assertEqual(next(events)[0], "update")
        self.request(services[0], "requirements/create", dict(title="Office"))
        self.until(lambda: bool(Board(other).read()["requirements"]))
        self.request(services[1], "requirements/update", dict(id="REQ-001", note="Home"))
        self.until(lambda: Board(self.local).read()["requirements"][0]["note"] == "Home")
        self.request(self.cloud, "requirements/update", dict(id="REQ-001", priority="high"), token=self.token)
        self.until(lambda: all(Board(r).read()["requirements"][0]["priority"] == "high" for r in (self.local, other)))
        version = self.cloud.store.read("demo")["versionToken"]
        time.sleep(2.8)
        self.assertEqual(self.cloud.store.read("demo")["versionToken"], version)
        self.assertEqual(len(self.request(services[0], "state")["onlineDevices"]), 2)
        services[0].shutdown()
        self.assertFalse(any(t.is_alive() for t in services[0].coordinator.threads))
        stream.close()

    def test_wal_git_external_state_and_mcp_push(self):
        repo = make_repo(self.root / "checkout")
        git(repo, "branch", "main", "stable")
        db_path = t3_database(self.t3, {"p": repo}, [dict(thread_id="t", title="Before")])
        db = self.enterContext(closing(sqlite3.connect(db_path)))
        db.execute("PRAGMA journal_mode=WAL")
        add_project(self.local, dict(repoPath=str(repo), syncEnabled=True))
        board = Board(self.local)
        board.refresh(fetch=False, include_azure=False)
        self.assertTrue(sync_engine.sync_project(board)["ok"])
        app = self.start(server.create_server(root=self.local, port=0))
        self.until(lambda: app.coordinator.connected)
        remote = lambda: self.cloud.store.read(board.id)
        with patch("scanner.scan", wraps=scanner.scan) as scan:
            with db:
                db.execute("UPDATE orchestration_v2_projection_threads SET title=?, updated_at=?",
                           ("From WAL", scanner.now()))
            self.assertTrue(db_path.with_name(db_path.name + "-wal").is_file())
            self.until(lambda: remote()["recentSessions"][0]["sessionTitle"] == "From WAL", 5)
            scan.assert_not_called()
            git(repo, "switch", "-qc", "dashboard")
            self.until(lambda: scan.called, 5)
            self.assertEqual(scan.call_args.kwargs, dict(fetch=False, include_azure=False))
            self.until(lambda: any(r["key"] == "dashboard" for d in remote()["deviceSnapshots"].values()
                                   for r in d["branches"]), 5)
        board.create_requirement(dict(title="External"))
        self.until(lambda: bool(remote()["requirements"]), 4)
        self.until(lambda: not app.cloud.pending)
        mcp_server.call_tool("board_req_upsert", dict(id="REQ-001", note="Direct MCP"), root=self.local)
        self.assertEqual(remote()["requirements"][0]["note"], "Direct MCP")

    def test_fallback_and_unauthorized_session_expiry(self):
        with patch.object(server.RealtimeCoordinator, "fallback", .3), patch.object(server.RealtimeCoordinator, "listen", lambda self: None):
            app = self.start(server.create_server(root=self.local, port=0))
            self.request(self.cloud, "projects", dict(name="Demo"), token=self.token)
            self.until(lambda: bool(load_config(self.local)["projects"]))
            self.assertTrue(app.coordinator.devices)
            self.request(self.cloud, "auth/logout", {}, token=self.token)
            self.until(lambda: not load_config(self.local)["sync"]["enabled"])
        app.shutdown()
        settings = load_config(self.local)
        settings["sync"] = self.sync
        save_config(self.local, settings)
        app = self.start(server.create_server(root=self.local, port=0))
        self.until(lambda: not load_config(self.local)["sync"]["token"])
        self.assertFalse(app.coordinator.connected)

    def test_upgrade_publishes_legacy_origin_and_respects_existing_opt_out(self):
        repo = make_repo(self.root / "legacy")
        git(repo, "remote", "add", "origin", "ssh://git@example.invalid:2222/team/legacy.git")
        fingerprint = hashlib.sha256(b"example.invalid:2222/team/legacy").hexdigest()
        project = dict(id="legacy", name="Legacy", repoPath=str(repo), qaBranch="integration", mainBranch="stable",
                       syncEnabled=True)
        private = dict(project, id="private", repoPath="", syncEnabled=False)
        save_config(self.local, dict(defaultProjectId="legacy", sync=self.sync, projects=[project, private]))
        self.assertTrue(sync_engine.sync_project(Board(self.local))["ok"])
        self.assertEqual(Board(self.local).config["repoFingerprint"], fingerprint)
        self.assertEqual(self.cloud.store.projects()[0]["repoFingerprint"], fingerprint)
        app = self.start(server.create_server(root=self.local, port=0))
        self.until(lambda: app.coordinator.connected)
        self.request(self.cloud, "projects", dict(id="private", name="Another"), token=self.token)
        self.request(self.cloud, "requirements/create?project=private", dict(title="Remote only"), token=self.token)
        self.request(self.cloud, "requirements/create?project=legacy", dict(title="Synced"), token=self.token)
        self.until(lambda: bool(Board(self.local).read()["requirements"]))
        self.assertFalse(Board(self.local, project="private").sync_enabled)
        self.assertFalse(Board(self.local, project="private").read()["requirements"])

    def test_unauthenticated_and_browser_cannot_install(self):
        app = self.start(server.create_server(root=self.local, port=0, realtime=False))
        self.request(app, "app/update-install", {}, status=403)
        self.request(app, "ai/connect", {}, headers={"Origin": "https://example.invalid"}, status=403)
        self.request(self.cloud, "ai/clients", token=self.token, status=404)
        self.request(self.cloud, "projects/discover", token=self.token, status=404)

    def test_auto_bind_on_cloud_import_without_origin_leak(self):
        repo = make_repo(self.root / "Library")
        git(repo, "remote", "add", "origin", "git@example.invalid:org/library.git")
        t3_database(self.t3, {"p": repo}, [dict(thread_id="work", title="From projection")])
        fingerprint = scanner.repo_fingerprint(repo)
        app = self.start(server.create_server(root=self.local, port=0))
        self.until(lambda: app.coordinator.connected)
        self.request(self.cloud, "projects", dict(name="Other", repoFingerprint=fingerprint), token=self.token)
        self.until(lambda: bool(self.cloud.store.read("other")["recentSessions"]), 8)
        self.assertEqual(Board(self.local).config["repoPath"], str(repo))
        self.assertEqual(self.cloud.store.projects()[0]["repoFingerprint"], fingerprint)
        self.assertNotIn("example.invalid", json.dumps(self.cloud.store.read("other")))
        self.assertNotIn(str(repo), str(self.cloud.store.read("other")))
        self.request(self.cloud, "sync/project/other", dict(repoFingerprint="not a hash"), token=self.token, status=400)


class ClientTests(Sandbox):
    def test_semver_and_version_sources(self):
        versions = ["2.99.0", "3.0.0-alpha", "3.0.0-beta.2", "3.0.0-beta.10", "v3.0.0", "3.0.1", "3.10.0"]
        self.assertEqual(sorted(reversed(versions), key=updater.semver), versions)
        self.assertEqual(updater.semver("3.0.0+build"), updater.semver("v3.0.0"))
        for bad in ("3.4", "03.1.1", "3.1.1-01", "3.4.5/"):
            self.assertRaises(ValueError, updater.semver, bad)
        for filename in ("package.json", "package-lock.json"):
            package = json.loads((ROOT / "desktop" / filename).read_text(encoding="utf-8"))
            self.assertEqual(package["version"], APP_VERSION)
            if filename == "package-lock.json":
                self.assertEqual(package["packages"][""]["version"], APP_VERSION)
        response = mcp_server.dispatch(dict(jsonrpc="2.0", id=1, method="initialize"))
        self.assertEqual(response["result"]["serverInfo"]["version"], APP_VERSION)

    def test_atomic_registration_and_backups(self):
        app = self.start(server.create_server(root=self.local, port=0, realtime=False))
        paths = ai_connect.config_paths()
        self.assertFalse(any(c["installed"] for c in self.request(app, "ai/clients")["clients"]))
        prior = dict(theme="night", mcpServers={"other": dict(command="other", args=["one"])})
        for path in paths.values():
            path.parent.mkdir(parents=True, exist_ok=True)
            write_json(path, prior)
        before = '# keep\r\n[profile]\r\ntext = "值"\r\n[mcp_servers.other]\r\ncommand = "other"\r\n'
        after = '[other]\r\nanswer = 42\r\n'
        paths["codex"].write_bytes((before + '[mcp_servers.release-board]\r\ncommand = "old"\r\n' + after).encode())
        originals = {k: p.read_bytes() for k, p in paths.items()}
        self.assertTrue(all(c["installed"] for c in self.request(app, "ai/clients")["clients"]))
        self.request(app, "ai/connect", dict(clients=["t3"]))
        self.assertEqual(paths["codex"].read_bytes(), originals["codex"])
        self.assertEqual(paths["claude"].read_bytes(), originals["claude"])
        for _ in range(2):
            status = self.request(app, "ai/connect", {})
            self.assertTrue(all(c["connected"] and c["upToDate"] for c in status["clients"]))
            self.assertIn("release-board", status["prompt"])
        command = dict(command=server.mcp_info(self.local)["pythonPath"],
                       args=[str(ROOT / "mcp_server.py"), "--data-dir", str(self.local)])
        expected = dict(t3=dict(enabled=True, transport=dict(type="stdio", **command, env=[])),
                        codex=command, claude=dict(type="stdio", **command))
        for key, path in paths.items():
            self.assertEqual(path.with_name(path.name + ".bak").read_bytes(), originals[key])
            if key == "codex":
                content = path.read_bytes()
                self.assertTrue(content.startswith(before.encode()) and content.endswith(after.encode()))
                spec = tomllib.loads(content.decode())["mcp_servers"]["release-board"]
            else:
                config = json.loads(path.read_bytes())
                spec = config["mcpServers"].pop("release-board")
                self.assertEqual(config, prior)
            self.assertEqual(spec, expected[key])
        self.request(app, "ai/connect", dict(clients=["../bad"]), status=400)

    def test_t3_transport_detection_and_reconnect(self):
        path = ai_connect.config_paths()["t3"]
        path.parent.mkdir(parents=True)
        info = server.mcp_info(self.local)
        command = dict(command=info["pythonPath"], args=[info["scriptPath"], "--data-dir", str(self.local)])
        env = [dict(key="EXAMPLE", value="keep")]
        transport = dict(type="stdio", **command, env=env)
        for entry, connected, current, expected_env in (
            (dict(enabled=True, transport=transport), True, True, env),
            (dict(enabled=True, **command), True, False, []),
            (dict(enabled=True, transport=dict(transport, command="old")), True, False, env),
            (dict(enabled=True, transport=dict(transport, args=[])), True, False, env),
            (dict(enabled=False, transport=transport), False, False, env),
            (dict(enabled=1, transport=transport), False, False, env),
            (dict(transport=transport), False, False, env),
            (dict(enabled=True, transport=dict(transport, type="http")), False, False, env),
            (dict(enabled=True, transport=[]), False, False, []),
            (None, False, False, []),
        ):
            with self.subTest(entry=entry):
                write_json(path, dict(mcpServers={"release-board": entry}))
                rows = ai_connect.clients(self.local, info)["clients"]
                row = next(c for c in rows if c["id"] == "t3")
                self.assertEqual((row["connected"], row["upToDate"]), (connected, current))
                self.assertNotIn("EXAMPLE", json.dumps(row))
                result = ai_connect.connect(self.local, info, ["t3"])
                self.assertTrue(next(c for c in result["clients"] if c["id"] == "t3")["upToDate"])
                written = json.loads(path.read_bytes())["mcpServers"]["release-board"]
                self.assertEqual(written, dict(enabled=True, transport=dict(transport, env=expected_env)))

    def test_codex_append_preserves_existing_tables_and_backup_on_failure(self):
        path = ai_connect.config_paths()["codex"]
        path.parent.mkdir(parents=True)
        original = b'# profile\n[mcp_servers.other]\ncommand="old"\n'
        path.write_bytes(original)
        info = server.mcp_info(self.local)
        with patch("ai_connect.atomic_write", side_effect=OSError("backup")):
            self.assertRaises(OSError, ai_connect.connect, self.local, info, ["codex"])
        self.assertEqual(path.read_bytes(), original)
        ai_connect.connect(self.local, info, ["codex"])
        self.assertTrue(path.read_bytes().startswith(original))
        self.assertEqual(set(tomllib.loads(path.read_text(encoding="utf-8"))["mcp_servers"]), {"release-board", "other"})

    def test_broken_client_configuration_is_never_replaced(self):
        paths = ai_connect.config_paths()
        paths["t3"].parent.mkdir(parents=True)
        paths["t3"].write_text("{}", encoding="utf-8")
        paths["codex"].parent.mkdir(parents=True)
        paths["codex"].write_text("[broken", encoding="utf-8")
        self.assertRaises(ValueError, ai_connect.connect, self.local, server.mcp_info(self.local))
        self.assertEqual(paths["t3"].read_bytes(), b"{}")
        self.assertEqual(paths["codex"].read_bytes(), b"[broken")
        self.assertFalse(list(self.home.rglob("*.bak")))

    def test_fingerprints_discovery_matching_and_worktrees(self):
        repo = make_repo(self.root / "Actual")
        other = make_repo(self.root / "Other")
        linked = self.root / "linked"
        git(repo, "worktree", "add", "--detach", str(linked))
        git(repo, "remote", "add", "origin", "https://user@example.invalid:443/Org/Project.GIT/")
        git(other, "remote", "add", "origin", "git@example.invalid:org/project")
        digest = hashlib.sha256(b"example.invalid/org/project").hexdigest()
        self.assertEqual(scanner.repo_fingerprint(repo), digest)
        self.assertEqual(scanner.repo_fingerprint(other), digest)
        self.assertEqual(scanner.repo_fingerprint(linked), digest)
        demo = make_repo(self.root / "Demo-App")
        self.assertEqual(scanner.repo_fingerprint(demo), "")
        db = t3_database(self.t3, dict(a=repo, b=demo, removed=other, missing=self.root / "absent"), [])
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE projection_projects SET deleted_at='gone' WHERE project_id='removed'")
        projects = scanner.discover_t3_projects()
        self.assertEqual({p["repoPath"] for p in projects}, {str(repo), str(demo)})
        self.assertNotIn("example.invalid", str(projects))
        add_project(self.local, dict(id="one", repoPath="", repoFingerprint=digest))
        add_project(self.local, dict(id="two", repoPath="", name="DEMO _app"))
        self.assertEqual({b.id for b in auto_bind_projects(self.local)}, {"one", "two"})
        for path in (linked, repo / "sub", other):
            self.assertEqual(Board(self.local, repo_path=path).id, "one")
        self.assertFalse(Board(self.local).sync_enabled)
        self.assertEqual(Board(self.local, project="two").config["repoPath"], str(demo))
        self.assertRaises(ValueError, add_project, self.local, dict(id="three", repoPath="", repoFingerprint="bad"))

    def test_legacy_prefix_must_be_unique_and_mismatch_never_falls_back(self):
        folders = [make_repo(self.root / name) for name in ("Demo-One", "Demo-Two", "Gallery-Web")]
        t3_database(self.t3, dict(enumerate(folders)), [])
        for key, fingerprint in [("demo", ""), ("gallery", ""), ("demo-one", "0"*64)]:
            add_project(self.local, dict(id=key, repoPath="", repoFingerprint=fingerprint))
        self.assertEqual([b.id for b in auto_bind_projects(self.local)], ["gallery"])
        self.assertEqual(Board(self.local).config["repoPath"], "")

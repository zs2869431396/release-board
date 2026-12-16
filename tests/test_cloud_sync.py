"""End-to-end sync tests. Each board, checkout and cloud store lives under one disposable root."""
import base64
import io
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import board_cli
import mcp_server
import server
import sync_server
from state_store import Board, Locked, ROOT, load_config, normalize_config, write_json
from sync_engine import (SyncClient, decode_pairing_code, encode_pairing_code, merge_project_state,
                         quick_connect, scrub_project_payload, sync_project)
from tests.test_release_board import facts
from tests.test_v2 import git, make_repo


class PairingCodeTests(unittest.TestCase):
    def test_compact_pairing_roundtrip_and_scrubbing(self):
        token = secrets.token_urlsafe()
        url = "https://example.org:8443/board"
        code = encode_pairing_code(" " + url + "// ", token)
        self.assertRegex(code, r"^rb-sync://[A-Za-z0-9_-]+$")
        raw = base64.urlsafe_b64decode(code.removeprefix("rb-sync://") + "==")
        self.assertEqual(raw, json.dumps(dict(v=1, u=url, t=token), separators=(",", ":")).encode())
        self.assertEqual(decode_pairing_code(code), dict(serverUrl=url, token=token))
        clean = scrub_project_payload(dict(entries={"work": dict(note="连接码 " + code)}))
        self.assertNotIn(code, json.dumps(clean))

    def test_missing_or_malformed_pairing_fields(self):
        token = secrets.token_urlsafe()
        url = "http://localhost:8080"
        invalid = [(u, token) for u in (None, 1, "", "file:///x", "https://", "https://a:b@example.org",
                                         url + "?x", url + "#test", "https://bad port", "http://x:65536")]
        invalid += [(url, t) for t in (None, 1, "", " " * 16, token[:15], token + "\r\nX")]
        values = [[], None, {}, dict(v=2, u=url, t=token), dict(v=True, u=url, t=token)]
        for u, t in invalid:
            with self.assertRaises(ValueError):
                encode_pairing_code(u, t)
            values.append(dict(v=1, u=u, t=t))
        codes = [None, 1, "", url, "rb-sync://", "rb-sync://_", "rb-sync://$!", "rb-sync://AA",
                 encode_pairing_code(url, token) + "="]
        for value in values:
            codes.append("rb-sync://" + base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("="))
        for code in codes:
            with self.assertRaisesRegex(ValueError, "^连接码格式无效，请重新从已配置的电脑复制。$"):
                decode_pairing_code(code)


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
        self.assertEqual(len(merged["recentSessions"]), 80)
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

    def test_config_defaults_and_weak_server_token(self):
        defaults = normalize_config({"projects": []})["sync"]
        self.assertEqual(defaults, dict(enabled=False, deviceId="", deviceName="", token="", serverUrl="", timeoutSeconds=10))
        with tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-") as tmp:
            for token in ("", secrets.token_hex(5)):
                with self.assertRaises(ValueError):
                    sync_server.create_server(port=0, data_dir=tmp, token=token)
            self.assertEqual(list(Path(tmp).iterdir()), [])


class CloudTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cloud = self.root / "cloud"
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

    def test_quick_connect_preserves_registered_and_retained_projects(self):
        board = self.device("local")
        board.create_requirement(dict(title="本机编辑"))
        original = board.path.read_bytes()
        retained = board.root / "data" / "retained" / "state.json"
        retained.parent.mkdir()
        retained.write_bytes(b"untouched")
        for key in ("demo", "private", "retained", "new"):
            self.remote.store.create(dict(id=key, name=key))
        code = encode_pairing_code(self.url, self.token)
        result = quick_connect(board.root, code, device_name="  书房  ")
        self.assertEqual(result, dict(ok=True, projectCount=4, importedCount=1, deviceName="书房", serverUrl=self.url))
        current = load_config(board.root)
        self.assertEqual(current["projects"][:2], board.settings["projects"])
        self.assertEqual(current["sync"]["deviceId"], "local")
        self.assertEqual(current["defaultProjectId"], "demo")
        self.assertTrue(Board(board.root, project="new").sync_enabled)
        self.assertEqual(quick_connect(board.root, code)["importedCount"], 0)
        self.assertEqual(board.path.read_bytes(), original)
        self.assertEqual(retained.read_bytes(), b"untouched")

    def test_quick_connect_rejects_errors_without_changing_config(self):
        board = self.device("local")
        original = (board.root / "config.json").read_bytes()
        for code in ("invalid", encode_pairing_code(self.url, self.token + "bad")):
            result = quick_connect(board.root, code)
            self.assertFalse(result["ok"])
            self.assertNotIn(self.token, result["error"])
            self.assertEqual((board.root / "config.json").read_bytes(), original)

    def test_local_pairing_api_first_run_import_and_no_credential_logs(self):
        source = self.start(server.create_server(self.device("old"), port=0))
        new = self.root / "new"
        new.mkdir()
        target = self.start(server.create_server(root=new, port=0))
        self.request("/api/sync/pairing-code", {}, target=target, status=400)
        project = self.remote.store.create(dict(id="demo", name="示例"))
        self.remote.store.edit(project, "POST", "/api/requirements/create", dict(title="记录"))
        for body in ({}, dict(code=1), dict(code="bad"), dict(code="bad", importAll=1)):
            self.request("/api/sync/quick-connect", body, target=target, status=400)
        self.assertFalse((new / "config.json").exists())
        with redirect_stderr(io.StringIO()) as log:
            issued = self.request("/api/sync/pairing-code", {}, target=source)
            self.assertTrue(issued["ok"])
            code = issued["code"]
            self.assertEqual(decode_pairing_code(code), dict(serverUrl=self.url, token=self.token))
            result = self.request("/api/sync/quick-connect", dict(code=code, importAll=False), target=target)
            self.assertEqual(result, dict(ok=True, projectCount=1, importedCount=0, serverUrl=self.url,
                                          deviceName=socket.gethostname()))
            self.assertTrue(self.request("/api/state", target=target)["empty"])
            result = self.request("/api/sync/quick-connect", dict(code=code, deviceName="新电脑"), target=target)
            self.assertEqual(result, dict(ok=True, projectCount=1, importedCount=1, serverUrl=self.url,
                                          deviceName="新电脑"))
            self.assertEqual(self.request("/api/state", target=target)["requirements"][0]["title"], "记录")
        self.assertNotIn(code, log.getvalue())
        self.assertNotIn(self.token, log.getvalue())
        self.assertTrue(load_config(new)["sync"]["enabled"])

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
        for path, body in (("/api/mcp-info", None), ("/api/sync/pairing-code", {}),
                           ("/api/sync/quick-connect", {"code": "invalid"})):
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
        local = self.start(server.create_server(root=c, port=0))
        self.request("/api/sync/config", dict(sync=self.options), target=local)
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
            self.assertTrue(sync["hasToken"])
            self.assertEqual(sync["tokenPreview"], "****" + self.token[-4:])
            self.assertNotIn(self.token, json.dumps(response))
            self.assertNotIn("token", sync)
        for changes in (dict(token=""), dict(timeoutSeconds=3)):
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
        local = self.start(server.create_server(root=a.root, port=0))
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
        self.assertIn("401", bad["error"])

    def test_cookie_login_origin_protection_expiry_logout_and_rate_limit(self):
        self.assertFalse(self.request("/api/auth/status")["authenticated"])
        _, headers = self.request("/api/auth/login", dict(token=self.token), raw=True)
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
        _, secure = self.request("/api/auth/login", dict(token=self.token), headers={"X-Forwarded-Proto": "https"}, raw=True)
        self.assertIn("Secure", secure["Set-Cookie"])
        with patch("sync_server.time.time", return_value=10**10):
            self.assertFalse(self.request("/api/auth/status", headers=session)["authenticated"])
        for _ in range(10):
            self.request("/api/auth/login", dict(token=secrets.token_urlsafe()), status=401)
        self.request("/api/auth/login", dict(token=self.token), status=429)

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

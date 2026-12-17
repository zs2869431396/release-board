import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import scanner
from server import create_server, runtime_port
from state_store import (Board, Busy, Locked, ROOT, add_project, default_data_root, exclusive, load_config,
                         normalize_sync, public_sync, render_weekly_report, save_config, view, write_json)
from tests.test_release_board import facts, t3_database


def git(path, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="Developer", GIT_COMMITTER_NAME="Developer",
               GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_EMAIL="test@example.invalid")
    return subprocess.run(["git", "-C", str(path), "-c", "commit.gpgSign=false", *args],
                          check=True, env=env, capture_output=True, timeout=15).stdout.decode().strip()


def make_repo(path):
    path.mkdir(exist_ok=True)
    git(path, "init", "-q", "-b", "stable")
    git(path, "config", "user.name", "Developer")
    git(path, "commit", "--allow-empty", "-qm", "initial")
    git(path, "switch", "-qc", "integration")
    git(path, "commit", "--allow-empty", "-qm", "for release")
    git(path, "switch", "-qc", "feat/demo")
    git(path, "commit", "--allow-empty", "-qm", "in development")
    (path / "sub").mkdir()
    return path


class ProjectsFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.dict(os.environ, T3_USERDATA_DIR=str(self.root / "t3")))
        self.settings = dict(port=18420, staleDays=3, defaultProjectId="alpha",
                             projects=[self.project("alpha"), self.project("beta")])
        write_json(self.root / "config.json", self.settings)
        self.alpha = Board(self.root)
        self.beta = Board(self.root, project="beta")

    def project(self, name):
        return dict(id=name, name=name.title(), repoPath=str(self.root / name),
                    qaBranch="origin/integration", mainBranch="origin/stable",
                    ownerAuthors=["Developer"], alwaysMineBranches=[], azure=None,
                    obsidianMemoPath=str(self.root / (name + "-memo.md")),
                    obsidianRequirementsPath=str(self.root / (name + "-requirements.md")))

    def copy_app(self):
        for file in ("state_store.py", "scanner.py", "board_cli.py", "mcp_server.py"):
            shutil.copyfile(ROOT / file, self.root / file)


class StorageTests(ProjectsFixture):
    def test_personal_build_default_and_server_url_validation(self):
        with patch("state_store.ROOT", self.root):
            self.assertEqual(public_sync(self.settings)["defaultServerUrl"], "")
            path = self.root / "defaults.json"
            for invalid in ("broken", "[]", '{"defaultServerUrl":"file:///root"}'):
                path.write_text(invalid)
                self.assertEqual(public_sync(self.settings)["defaultServerUrl"], "")
            write_json(path, {"defaultServerUrl": " Board.Example.org:8443/board/ "})
            self.assertEqual(public_sync(self.settings)["defaultServerUrl"], "https://board.example.org:8443/board")
            self.assertEqual(public_sync(self.settings)["serverUrl"], "")
            self.assertEqual(normalize_sync(dict(serverUrl="example.org"))["serverUrl"], "https://example.org")
            for value in ("http://localhost:8080", "http://127.0.0.1:1234", "https://example.org"):
                self.assertEqual(normalize_sync(dict(serverUrl=value + "//"))["serverUrl"], value)
            for value in ("http://example.org", "https://", "https://user@example.org", "https://example.org:0",
                          "bad host", "example.org:65536", "file:///foo", "example.org/?a", "example.org/#b"):
                with self.assertRaises(ValueError, msg=value):
                    normalize_sync(dict(serverUrl=value))

    def test_two_projects_independent_data_locks_and_documents(self):
        with patch("scanner.scan", return_value=facts()):
            self.alpha.sync()
            self.alpha.create_requirement(dict(title="alpha-only"), by="user")
            self.alpha.annotate("branches", "feat/demo", dict(summary="alpha-branch"), by="user")
            self.alpha.sync_sessions([dict(sessionId="alpha-private")])
            before = [p.read_bytes() for p in (self.alpha.path, self.alpha.memo, self.alpha.requirements_doc)]
            with exclusive(self.alpha.sync_lock), exclusive(self.alpha.state_lock):
                with self.assertRaises(Busy):
                    self.alpha.sync()
                self.beta.sync()
                self.beta.create_requirement(dict(title="beta-only"))
                self.beta.annotate("branches", "feat/demo", dict(summary="beta-branch"))
                self.beta.update_requirement("REQ-001", dict(title="beta-revised"))
        self.assertEqual(before, [p.read_bytes() for p in (self.alpha.path, self.alpha.memo, self.alpha.requirements_doc)])
        for board in (self.alpha, self.beta):
            directory = self.root / "data" / board.id
            self.assertEqual(board.path, directory / "state.json")
            for lock in (".sync.lock", ".state.lock"):
                self.assertTrue((directory / lock).exists())
            self.assertIn(board.id + "-branch", board.memo.read_text(encoding="utf-8"))
            self.assertIn(board.id + "-", board.requirements_doc.read_text(encoding="utf-8"))
            state = board.read()
            self.assertEqual(len(state["requirements"]), 1)
            self.assertEqual(list(state["annotations"]["branches"]), ["feat/demo"])
            self.assertEqual(state["annotations"]["prodItems"], {})
        self.assertNotIn("alpha", self.beta.path.read_text(encoding="utf-8"))
        self.assertEqual(self.beta.read()["recentSessions"], [])
        with self.assertRaises(Locked):
            self.alpha.update_requirement("REQ-001", dict(title="beta"))
        with self.assertRaises(Locked):
            self.alpha.annotate("branches", "feat/demo", dict(summary="beta"))
        self.assertFalse((self.root / "state.json").exists())

    def test_single_repository_config_is_read_only_and_does_not_import_other_data(self):
        legacy = self.project("original")
        for key in ("name", "id", "qaBranch", "mainBranch"):
            legacy.pop(key)
        write_json(self.root / "config.json", dict(legacy, port=18420))
        with patch("scanner.scan", return_value=facts()):
            self.alpha.sync()
        self.alpha.annotate("branches", "feat/demo", dict(note="保留标注"), by="user")
        self.alpha.create_requirement(dict(title="保留需求", agent="A", sessionId="one"), by="user")
        old = self.alpha.read()
        old["nextReqSeq"] = 27
        for key in ("projectId", "projectName", "azureEnabled", "recentSessions", "staleDays"):
            old.pop(key)
        old["requirements"][0].pop("sessions")
        write_json(self.root / "state.json", old)
        original = (self.root / "config.json").read_bytes()
        board = Board(self.root)
        self.assertEqual((self.root / "config.json").read_bytes(), original)
        self.assertFalse(board.path.exists())
        self.assertEqual(board.read()["requirements"], [])
        config = load_config(self.root)
        self.assertEqual(config["defaultProjectId"], "original")
        self.assertEqual(config["staleDays"], 7)
        self.assertEqual(config["projects"][0]["name"], "original")
        # A snapshot restored explicitly under the project ID retains its sequence, sessions and locks.
        write_json(board.path, old)
        state = board.read()
        history = state["requirements"][0].pop("sessions")
        self.assertEqual(history[0]["sessionId"], "one")
        self.assertEqual({k: state[k] for k in old}, old)
        self.assertEqual(board.create_requirement(dict(title="新需求"))["requirements"][-1]["id"], "REQ-027")
        self.assertEqual(Board(self.root).read()["nextReqSeq"], 28)
        with self.assertRaises(Locked):
            board.update_requirement("REQ-001", dict(title="不可改"))
        with self.assertRaises(Locked):
            board.annotate("branches", "feat/demo", dict(note="不可改"))

    def test_no_ambiguous_storage_or_output_paths(self):
        for options in (dict(id="../alpha"), dict(id="alpha"), dict(id="UPPER"), dict(id="con"),
                        dict(repoPath=self.alpha.config["repoPath"]), dict(obsidianMemoPath=str(self.alpha.memo)),
                        dict(obsidianRequirementsPath=str(self.alpha.memo))):
            with self.subTest(options=options), self.assertRaises(ValueError):
                Board(self.root, dict(self.settings, projects=[self.project("alpha"),
                                                              dict(self.project("beta"), **options)]))
        with self.assertRaises(ValueError):
            Board(self.root, project="missing")

    def test_session_handoffs_no_duplicate_or_lost_primary(self):
        b = self.beta
        b.create_requirement(dict(title="交接", agent="A", sessionTitle="开始", sessionId="one", branch="a"))
        def update(**kwargs):
            return b.update_requirement("REQ-001", kwargs)["requirements"][0]
        update(agent="B", sessionTitle="接手", sessionId="two", branch="b")
        update(sessionTitle="改名", sessionId="two")
        update(agent="C", sessionTitle="跟进", sessionId="", branch="c")
        update(agent="C", sessionTitle="跟进")
        row = update(agent="D", sessionTitle="验收", branch="d")
        self.assertEqual(row["agent"], "D")
        self.assertEqual([(s["agent"], s["sessionTitle"], s["sessionId"], s["branch"]) for s in row["sessions"]],
                         [("A", "开始", "one", "a"), ("B", "改名", "two", "b"),
                          ("C", "跟进", "", "c"), ("D", "验收", "", "d")])
        self.assertTrue(all(s["linkedAt"] for s in row["sessions"]))
        b.update_requirement("REQ-001", {"agent": "D"}, by="user")
        before = b.path.read_bytes()
        with self.assertRaises(Locked):
            update(agent="E", sessionId="bad")
        self.assertEqual(before, b.path.read_bytes())

    def test_handoff_without_id_and_unscanned_branch_alias_locks(self):
        b = self.beta
        b.create_requirement(dict(title="交接", agent="A", sessionTitle="开始", sessionId="one"))
        row = b.update_requirement("REQ-001", dict(agent="B", sessionTitle="另一会话"))["requirements"][0]
        self.assertEqual([(s["agent"], s["sessionId"]) for s in row["sessions"]], [("A", "one"), ("B", "")])
        b.annotate("branches", "origin/feat/work", {"note": "已锁定"}, by="user")
        with self.assertRaises(Locked):
            b.annotate("branches", "feat/work", {"note": "未经授权"})

    def test_new_batch_wins_same_second_at_capacity(self):
        with patch("scanner.now", return_value="2026-02-01T10:00:00+08:00"):
            self.beta.sync_sessions([dict(sessionId=str(i)) for i in range(40)])
            latest = self.beta.sync_sessions([dict(sessionId="new")])["recentSessions"]
            self.assertEqual(len(latest), 40)
            self.assertEqual(latest[0]["sessionId"], "new")

    def test_recent_sessions_sorted_capped_scrubbed_and_merged(self):
        batch = [dict(sessionId=str(n), agent="A", sessionTitle="session", branch="a", status="running",
                      updatedAt=f"2026-01-01T12:{n:02}:00Z") for n in range(45)]
        latest = self.beta.sync_sessions(batch)["recentSessions"]
        self.assertEqual([r["sessionId"] for r in latest], list(map(str, range(44, 4, -1))))
        self.beta.sync_sessions([dict(sessionId="18", status="done", updatedAt="2026-01-01T13:00:00Z")])
        latest = self.beta.sync_sessions([dict(sessionId="18", status="old", updatedAt="2026-01-01T12:00:00Z"),
                                          dict(agent="A", sessionTitle="token=EXAMPLE", updatedAt="2026-01-01T14:00:00Z"),
                                          dict(agent="A", sessionTitle="token=EXAMPLE", updatedAt="2026-01-01T14:00:00Z")])["recentSessions"]
        self.assertEqual((latest[1]["status"], latest[1]["agent"], latest[1]["branch"]), ("done", "A", "a"))
        self.assertEqual(len(latest), 40)
        self.assertNotIn("EXAMPLE", self.beta.path.read_text(encoding="utf-8"))
        self.assertNotIn("EXAMPLE", self.beta.requirements_doc.read_text(encoding="utf-8"))
        for invalid in ({}, [None], [dict(sessionId=1)], [dict(sessionId="x", updatedAt="bad")], [{}]):
            with self.assertRaises(ValueError):
                self.beta.sync_sessions(invalid)
        self.assertEqual(latest, self.beta.read()["recentSessions"])

    def test_reminders_and_report(self):
        with patch("scanner.now", return_value="2026-02-01T10:00:00+08:00"):
            for status in ("done", "doing", "testing", "paused", "todo"):
                self.alpha.create_requirement(dict(title="old-" + status, status=status, note="密钥：EXAMPLE"))
        with patch("scanner.now", return_value="2026-02-10T10:00:00+08:00"):
            self.alpha.create_requirement(dict(title="最近发布", status="done"))
            self.alpha.create_requirement(dict(title="刚开工", status="doing"))
            with patch("scanner.now", return_value="2026-02-06T10:00:00+08:00"):
                self.alpha.create_requirement(dict(title="项目自定义阈值", status="doing"))
            state = self.alpha.read()
            state["facts"]["azure"] = dict(previews=[dict(slot=k, powerState=v) for k, v in
                                                    [("A", "VM running"), ("B", "VM stopped"), ("D", "VM running")]])
            model = view(state)
            reminders = model["reminders"]
            self.assertEqual(reminders["runningPreviews"], ["A", "D"])
            self.assertEqual([(s["status"], s["daysStale"]) for s in reminders["staleRequirements"]],
                             [("doing", 9), ("testing", 9), ("doing", 4)])
            report = render_weekly_report(model)
            for expected in ("近期已上线", "已给测试", "开发中", "未开工", "最近发布", "old-testing"):
                self.assertIn(expected, report)
            for excluded in ("EXAMPLE", "old-done", "old-paused"):
                self.assertNotIn(excluded, report)
            self.assertIn("old-done", render_weekly_report(model, days=10))
            with self.assertRaises(ValueError):
                render_weekly_report(model, 0)


class GitTests(ProjectsFixture):
    def test_t3_matches_checkout_worktree_and_same_origin_only(self):
        repo = make_repo(self.root / "checkout")
        linked = self.root / "linked"
        git(repo, "worktree", "add", "--detach", str(linked))
        sibling = make_repo(self.root / "sibling")
        other = make_repo(self.root / "unrelated")
        projects = {"exact": repo, "worktree": linked, "sibling": sibling, "other": other,
                    "missing": self.root / "missing"}
        t3_database(self.root / "t3", projects, [dict(project_id=k, thread_id=k) for k in projects])

        def matches():
            return {row["sessionId"] for row in scanner.scan_t3_sessions(repo)}

        self.assertEqual(matches(), {"exact", "worktree"})
        git(repo, "remote", "add", "origin", f"https://user:{os.urandom(8).hex()}@example.invalid/Org/Project.GIT")
        git(sibling, "remote", "add", "origin", "git@example.invalid:org/project")
        git(other, "remote", "add", "origin", "ssh://git@example.invalid/org/other.git")
        self.assertEqual(matches(), {"exact", "worktree", "sibling"})
        git(sibling, "remote", "set-url", "origin", "ssh://git@example.invalid/org/project.git/")
        self.assertEqual(matches(), {"exact", "worktree", "sibling"})
        git(sibling, "remote", "set-url", "origin", "ssh://git@example.invalid/other/project.git")
        self.assertEqual(matches(), {"exact", "worktree"})

    def test_t3_refresh_merges_manual_sessions_and_keeps_device_identity_offline(self):
        repo = make_repo(self.root / "beta")
        t3_database(self.root / "t3", {"p": repo}, [dict(thread_id="t3", title="更新说明", branch="feat/demo")])
        self.beta.sync_sessions([dict(sessionId="manual"), dict(sessionId="t3", deviceId="remote", deviceName="Other")])
        for _ in range(2):
            board = Board(self.root, project="beta")
            rows = board.sync(fetch=False)["recentSessions"]
            self.assertEqual(len(rows), 3)
            current = load_config(self.root)["sync"]["deviceId"]
            self.assertTrue(current)
            self.assertEqual({r.get("deviceId") for r in rows if r["sessionId"] == "t3"}, {current, "remote"})
            self.assertEqual(next(r for r in rows if r.get("deviceId") == current)["deviceName"], socket.gethostname())

    def test_new_local_repository_then_first_commit_and_local_branches(self):
        repo = self.root / "New App"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        project = add_project(self.root, {"repoPath": str(repo)})
        self.assertEqual((project["qaBranch"], project["mainBranch"]), ("main", "main"))
        board = Board(self.root, project=project["id"])
        board.create_requirement(dict(title="首次发布"))
        model = board.sync(fetch=False)
        self.assertIn("尚无提交", model["warnings"][0])
        self.assertIsNone(model["prodRawCount"])
        git(repo, "commit", "--allow-empty", "-qm", "initial")
        first = board.sync(fetch=False)
        self.assertEqual(first["requirements"][0]["title"], "首次发布")
        self.assertEqual(first["prodRawCount"], 0)
        git(repo, "switch", "-qc", "develop")
        git(repo, "switch", "-qc", "feat/search")
        detected = scanner.detect_project(repo)
        self.assertEqual((detected["qaBranch"], detected["mainBranch"]), ("develop", "main"))
        git(repo, "branch", "-m", "main", "stable")
        with self.assertRaises(scanner.ScanError):
            board.sync(fetch=False)
        self.assertEqual(board.read()["versionToken"], first["versionToken"])

    def test_detect_qa_and_main_priority_and_linked_worktrees(self):
        repo = make_repo(self.root / "alpha")
        nested = repo / "sub"
        detected = scanner.detect_project(nested)
        self.assertEqual(detected["repoPath"], str(repo))
        self.assertEqual(detected["ownerAuthors"], ["Developer"])
        self.assertEqual((detected["id"], detected["name"]), ("alpha", "alpha"))
        self.assertEqual(detected["mainBranch"], "feat/demo")
        for ref in ("master", "main", "develop", "qa"):
            git(repo, "update-ref", "refs/remotes/origin/" + ref, "HEAD")
            found = scanner.detect_project(nested)
            self.assertEqual(found["qaBranch"], "origin/" + ref)
            self.assertEqual(found["mainBranch"], "origin/master" if ref == "master" else "origin/main")
        link = self.root / "linked"
        git(repo, "worktree", "add", "--detach", "-q", str(link))
        (link / "sub").mkdir()
        for path in (repo, nested, link, link / "sub"):
            candidate = str(path).upper() if os.name == "nt" else str(path)
            self.assertEqual(Board(self.root, repo_path=candidate).id, "alpha")
        with self.assertRaises(ValueError):
            Board(self.root, repo_path=str(link), project="beta")
        with self.assertRaises(ValueError):
            add_project(self.root, {"repoPath": str(link), "id": "linked"})
        with self.assertRaises(ValueError):
            scanner.detect_project(self.root / "does-not-exist")
        with self.assertRaises(ValueError):
            Board(self.root, repo_path=self.root / "beta")

    def test_pure_git_range_groups_pr_and_independent_commit(self):
        repo = make_repo(self.root / "alpha")
        git(repo, "switch", "-q", "integration")
        git(repo, "merge", "--no-ff", "feat/demo", "-m", "Merge pull request #42 from demo/feat/demo")
        with patch("scanner.scan_azure", side_effect=AssertionError("must skip Azure")):
            model = self.alpha.sync(fetch=False)
            self.assertEqual(model["warnings"], [])
            self.assertFalse(model["azureRequested"])
            self.assertEqual(model["prodRawCount"], 3)
            self.assertEqual(model["prod"]["sha"], git(repo, "rev-parse", "stable"))
            self.assertIn("pr42", [row["key"] for row in model["prodItems"]])
            self.assertIn("Merge pull request #42 from demo/feat/demo", self.alpha.memo.read_text(encoding="utf-8"))
            self.assertEqual({item["key"]: item["count"] for item in model["prodItems"]},
                             {"pr42": 2, "commit-" + git(repo, "rev-parse", "integration^1")[:12]: 1})
            self.assertNotIn("Preview", self.alpha.memo.read_text(encoding="utf-8"))
            self.alpha.config.update(mainBranch="integration", qaBranch="integration", azure={})
            model = self.alpha.sync(fetch=False)
            self.assertEqual((model["prodItems"], model["prodRawCount"], model["warnings"]), ([], 0, []))


class InterfaceTests(ProjectsFixture):
    def test_dynamic_data_root_and_first_write(self):
        profile = self.root / "new" / "Profile"
        with patch.dict(os.environ, RELEASE_BOARD_DATA_DIR=""):
            self.assertEqual(default_data_root(), ROOT)
            os.environ["RELEASE_BOARD_DATA_DIR"] = str(profile)
            self.assertEqual(default_data_root(), profile)
            self.assertEqual(load_config()["projects"], [])
            self.assertFalse(profile.exists())
            save_config(profile, dict(projects=[]))
            add_project(profile, dict(id="local", repoPath=""))
            self.assertEqual(Board().path, profile / "data" / "local" / "state.json")
            self.assertEqual(Board(self.root).id, "alpha")
            os.environ["RELEASE_BOARD_DATA_DIR"] = str(self.root)
            self.assertEqual(Board().id, "alpha")

    def test_port_override_is_loopback_only_and_not_persisted(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with patch.dict(os.environ, RELEASE_BOARD_PORT=str(port)):
            with create_server(root=self.root) as service:
                self.assertEqual(service.server_address, ("127.0.0.1", port))
            self.assertEqual(load_config(self.root)["port"], self.settings["port"])
            for value in ("0", "-1", "65536", "1.5", "bad"):
                os.environ["RELEASE_BOARD_PORT"] = value
                with self.assertRaisesRegex(ValueError, "RELEASE_BOARD_PORT"):
                    runtime_port(1234)
            with create_server(root=self.root, port=0) as service:
                self.assertGreater(service.server_port, 0)
            for value in ("", "1", "65535"):
                os.environ["RELEASE_BOARD_PORT"] = value
                self.assertEqual(runtime_port(1234), int(value or 1234))

    def test_cli_and_mcp_data_dir_override_and_environment(self):
        self.copy_app()
        profile = self.root / "user data" / "Release Board"
        repo = make_repo(self.root / "Demo Project")

        def invoke(script, *args, directory=self.root, frame=None):
            env = dict(os.environ, RELEASE_BOARD_DATA_DIR=str(directory))
            result = subprocess.run([sys.executable, self.root / script, *args], env=env,
                                    input=json.dumps(frame).encode() + b"\n" if frame else b"",
                                    check=True, capture_output=True, timeout=20)
            return json.loads(result.stdout)

        added = invoke("board_cli.py", "--data-dir", profile, "project-add", repo, "--json")
        self.assertEqual(added["id"], "demo-project")
        catalog = invoke("board_cli.py", "projects", "--json", directory=profile)
        self.assertEqual(catalog["defaultProjectId"], "demo-project")
        frame = dict(jsonrpc="2.0", id=1, method="tools/call",
                     params=dict(name="board_req_upsert", arguments=dict(title="Test")))
        row = invoke("mcp_server.py", "--data-dir", profile, frame=frame)["result"]["structuredContent"]
        self.assertEqual(row["projectId"], "demo-project")
        frame["params"] = dict(name="board_context", arguments={})
        context = invoke("mcp_server.py", directory=profile, frame=frame)["result"]["structuredContent"]
        self.assertEqual(context["requirements"][0]["title"], "Test")
        listed = invoke("board_cli.py", "req-list", "--data-dir", profile, "--json")
        self.assertEqual(listed[0]["id"], row["id"])
        self.assertEqual(load_config(self.root)["defaultProjectId"], "alpha")
        self.assertEqual(self.alpha.read()["requirements"], [])

    def test_first_add_rejects_invalid_config_and_orphaned_history(self):
        path = self.root / "config.json"
        repo = make_repo(self.root / "New Repo")
        path.write_bytes(b"{")
        with self.assertRaises(ValueError):
            add_project(self.root, dict(repoPath=str(repo)))
        self.assertEqual(path.read_bytes(), b"{")
        path.unlink()
        self.alpha.create_requirement(dict(title="保留"))
        saved = self.alpha.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "保留数据"):
            add_project(self.root, dict(repoPath=str(repo), id="alpha"))
        self.assertFalse(path.exists())
        self.assertEqual(saved, self.alpha.path.read_bytes())

    def test_cli_selectors_projects_and_sessions(self):
        self.copy_app()
        repo = make_repo(self.root / "New Repo")

        def cli(*args, stdin="", expected=0):
            p = subprocess.run([sys.executable, str(self.root / "board_cli.py"), *args, "--json"],
                               input=stdin.encode(), capture_output=True, timeout=25)
            self.assertEqual(p.returncode, expected, p.stderr)
            return json.loads(p.stderr if expected else p.stdout)

        self.assertEqual(cli("projects")["defaultProjectId"], "alpha")
        project = cli("project-add", str(repo / "sub"), "--id", "app", "--name", "项目",
                      "--qa-branch", "integration", "--main-branch", "stable")
        self.assertEqual(project["id"], "app")
        self.assertIsNone(project["obsidianRequirementsPath"])
        self.assertEqual(cli("--project", "app", "req-add", "开发需求")["id"], "REQ-001")
        self.assertEqual(cli("req-list"), [])
        self.assertEqual(cli("req-list", "--cwd", str(repo / "sub"))[0]["title"], "开发需求")
        self.assertIn("error", cli("req-list", "--cwd", str(repo), "--project", "beta", expected=1))
        self.assertIn("开发需求", cli("weekly-report", "--days", "5", "--project", "app"))
        data = cli("sessions-sync", "--project", "app", stdin='[{"sessionId":"one","agent":"测试"}]')
        self.assertEqual(data[0]["agent"], "测试")
        path = self.root / "import.json"
        write_json(path, [dict(sessionId="two", agent="B")])
        self.assertEqual(len(cli("sessions-sync", "--file", str(path), "--cwd", str(repo))), 2)
        self.assertEqual(cli("sync", "--project", "app", "--no-fetch")["prodRawCount"], 1)
        self.assertTrue(cli("project-remove", "app")["deleted"])
        self.assertIn("error", cli("status", "--project", "app", expected=1))
        self.assertTrue((self.root / "data/app/state.json").exists())
        self.assertIn("error", cli("project-add", str(repo), "--id", "app", expected=1))
        self.assertEqual(len(cli("projects")["projects"]), 2)

    def http_client(self):
        server = create_server(root=self.root, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def request(path, body=None, expected=200, **headers):
            client = HTTPConnection(*server.server_address, timeout=15)
            try:
                client.request("GET" if body is None else "POST", "/api/" + path,
                               body=None if body is None else json.dumps(body),
                               headers={"Content-Type": "application/json", **headers})
                response = client.getresponse()
                data = response.read()
                self.assertEqual(response.status, expected, data)
                self.assertIn("frame-ancestors 'none'", response.getheader("Content-Security-Policy"))
                return json.loads(data) if response.getheader("Content-Type").startswith("application/json") else data.decode()
            finally:
                client.close()

        return request

    def test_browser_login_rejects_untrusted_paths_and_never_exposes_pending_secret(self):
        import secrets
        request = self.http_client()
        original = (self.root / "config.json").read_bytes()
        start, poll, cancel = ("sync/browser-login/" + part for part in ("start", "poll", "cancel"))
        key = secrets.token_urlsafe(24)
        ticket = dict(ok=True, loginId=key, pollSecret=secrets.token_urlsafe(32), userCode="ABCD-2345",
                      expiresIn=300, authorizePath="/?authorize=" + key)
        body = dict(serverUrl="board.example.com")
        with patch("sync_engine.SyncClient.start_browser_login") as remote:
            request(start, body, 403, Origin="https://example.com")
            request(start, dict(body, importAll=1), 400)
            request(start, dict(body, serverUrl="http://board.example.com"), 400)
            remote.assert_not_called()
            for change in (dict(authorizePath="//example.com"), dict(authorizePath="/?authorize=wrong"),
                           dict(userCode="123"), dict(expiresIn=True), dict(pollSecret=None)):
                remote.return_value = dict(ticket, **change)
                request(start, body, 400)
            remote.return_value = ticket
            result = request(start, body)
        self.assertEqual(result["authorizeUrl"], "https://board.example.com" + ticket["authorizePath"])
        for visible in (result, request("state"), request("sync/config"), request("config")):
            self.assertNotIn(ticket["pollSecret"], str(visible))
        request(poll, dict(loginId=key, pollSecret="override"), 400)
        request(cancel, {}, 403, Origin="https://example.com")
        with patch("sync_engine.SyncClient.poll_browser_login", return_value=dict(ok=True, status="approved",
                                                                                username="Demo", token="invalid")):
            request(poll, dict(loginId=key), 400)
        self.assertEqual(request(poll, dict(loginId=key))["status"], "expired")
        self.assertEqual(original, (self.root / "config.json").read_bytes())

    def test_zero_project_startup_and_first_add(self):
        path = self.root / "config.json"
        path.unlink()
        expected = dict(port=18420, staleDays=7, defaultProjectId=None, projects=[])
        self.assertEqual(load_config(self.root), expected)
        request = self.http_client()
        health = request("health")
        self.assertTrue(health["ok"])
        self.assertEqual(health["versionToken"], "0")
        self.assertIsNone(health["defaultProjectId"])
        self.assertEqual(health["projectTokens"], {})
        self.assertEqual(request("projects"), dict(defaultProjectId=None, projects=[]))
        state = request("state")
        self.assertTrue(state["empty"])
        self.assertIsNone(state["projectId"])
        self.assertEqual(state["versionToken"], "0")
        for key in ("requirements", "recentSessions", "prodItems", "myUnmergedBranches", "teamUnmergedBranches"):
            self.assertEqual(state[key], [])
        request("state?project=missing", expected=400)
        self.assertIn("project-add", request("refresh", {}, 400)["error"])
        request("projects/add", {"repoPath": str(self.root / "missing")}, 400)
        self.assertFalse(path.exists())
        repo = make_repo(self.root / "Demo App")
        added = request("projects/add", {"repoPath": str(repo)})
        self.assertEqual(added["id"], "demo-app")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), dict(expected, defaultProjectId="demo-app",
                                                                        projects=[added]))
        self.assertEqual(request("projects")["defaultProjectId"], "demo-app")
        self.assertEqual(request("health")["projectTokens"], {"demo-app": "0"})
        self.assertEqual(request("state")["projectId"], "demo-app")
        self.assertEqual(request("requirements/create", dict(title="新需求"))["requirements"][0]["id"], "REQ-001")
        self.assertNotEqual(request("health")["versionToken"], "0")

    def test_empty_config_and_cli_mcp_guidance(self):
        self.copy_app()
        path = self.root / "config.json"
        write_json(path, dict(projects=[], port=18555, staleDays=10))
        initial = path.read_bytes()
        request = self.http_client()
        self.assertTrue(request("state")["empty"])
        self.assertIsNone(request("health")["defaultProjectId"])

        def cli(*args):
            return subprocess.run([sys.executable, str(self.root / "board_cli.py"), *args],
                                  capture_output=True, timeout=15)

        self.assertIn(b"project-add", cli("projects").stdout)
        result = cli("req-list", "--json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("project-add", json.loads(result.stderr)["error"])
        frame = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name="board_context", arguments={}))
        mcp = subprocess.run([sys.executable, str(self.root / "mcp_server.py")], check=True,
                             input=json.dumps(frame).encode() + b"\n", capture_output=True, timeout=15)
        response = json.loads(mcp.stdout)["result"]
        self.assertTrue(response["isError"])
        self.assertIn("project-add", response["content"][0]["text"])
        self.assertEqual(initial, path.read_bytes())
        repo = make_repo(self.root / "Demo App")
        self.assertEqual(cli("project-add", str(repo)).returncode, 0)
        self.assertEqual(request("health")["defaultProjectId"], "demo-app")
        self.assertEqual(load_config(self.root)["port"], 18555)
        self.assertEqual(request("state")["staleDays"], 10)

    def test_edit_project_preserves_id_private_settings_and_rejects_invalid_updates(self):
        request = self.http_client()
        repo = make_repo(self.root / "first checkout")
        request("projects/update", dict(id="alpha", repoPath=str(repo / "sub")))
        registered = request("projects")["projects"][0]
        self.assertEqual(registered["repoPath"], str(repo))
        self.assertEqual(registered["name"], "Alpha")
        self.assertEqual(registered["ownerAuthors"], ["Developer"])
        self.assertNotIn("obsidianMemoPath", registered)
        linked = self.root / "second checkout"
        git(repo, "worktree", "add", "--detach", str(linked))
        updated = request("projects", dict(id="alpha", repoPath=str(repo), name="Edited", qaBranch="integration",
                                           mainBranch="stable", ownerAuthors=["Dev", "Another"], syncEnabled=True))
        self.assertEqual(updated, request("projects")["projects"][0])
        self.assertEqual(request("state")["prodRawCount"], 1)
        self.assertEqual(Board(self.root).memo, self.alpha.memo)
        before = (self.root / "config.json").read_bytes()
        for item in (dict(id="beta", repoPath=str(linked)), dict(id="beta", repoPath=str(repo)),
                     dict(id="alpha", repoPath=""), dict(id="alpha", repoPath=str(self.root / "missing")),
                     dict(id="missing", name="test"), dict(id="alpha", name=""), dict(id="alpha", azure={}),
                     dict(id="alpha", ownerAuthors="invalid"), dict(id="alpha", syncEnabled="yes")):
            request("projects/update", item, 400)
        request("projects/update", dict(id="alpha", qaBranch="unknown"), 503)
        request("projects/update", dict(id="alpha", name="Cross"), 403, Origin="https://outside.invalid")
        self.assertEqual((self.root / "config.json").read_bytes(), before)
        self.assertEqual(len(request("projects")["projects"]), 2)

    def test_http_isolation_project_management_and_default_frontend(self):
        repo = make_repo(self.root / "Third Repo")
        request = self.http_client()
        self.assertEqual(request("state")["projectId"], "alpha")
        initial = request("health")
        self.assertEqual(initial["defaultProjectId"], "alpha")
        self.assertEqual(initial["versionToken"], initial["projectTokens"]["alpha"])
        self.assertEqual(request("projects")["defaultProjectId"], "alpha")
        candidate = dict(repoPath=str(repo / "sub"))
        detected = request("projects/detect", candidate)
        self.assertEqual(detected["id"], "third-repo")
        request("projects/add", dict(detected, obsidianMemoPath=str(self.alpha.memo)), 400)
        request("projects/add", detected, 403, Origin="http://outside.invalid")
        request("projects/add", detected, 403, **{"Sec-Fetch-Site": "cross-site"})
        request("projects/add", detected, 403, Host="localhost")
        added = request("projects/add", dict(detected, qaBranch="integration", mainBranch="stable"))
        self.assertEqual(added["id"], "third-repo")
        self.assertEqual(len(request("projects")["projects"]), 3)
        request("projects/add", detected, 400)
        request("requirements/create", dict(project="beta", title="beta-secret"))
        request("requirements/create", dict(project="missing", title="x"), 400)
        request("requirements/create", dict(project=None, title="x"), 400)
        request("requirements/create?project=alpha", dict(project="beta", title="x"), 400)
        request("state?project=alpha&project=beta", expected=400)
        request("state?project=", expected=400)
        request("state?project=missing", expected=400)
        request("sessions/sync", dict(project="beta", sessions=[dict(sessionId="beta-session")]))
        state = request("state?project=beta")
        self.assertEqual(state["recentSessions"][0]["sessionId"], "beta-session")
        self.assertEqual(state["requirements"][0]["userLockedFields"], ["title"])
        self.assertEqual(request("state")["requirements"], [])
        self.assertIn("beta-secret", request("export-requirements?project=beta"))
        self.assertIn("beta-secret", request("export-weekly?days=5&project=beta"))
        self.assertNotIn("beta-secret", request("export-weekly"))
        request("export-weekly?days=0", expected=400)
        self.assertIn("Beta", request("export-summary?project=beta"))
        self.assertIn("Alpha", request("export-summary"))
        model = request("refresh", dict(project="third-repo", fetch=False, azure=False))
        self.assertEqual(model["prodRawCount"], 1)
        request("branches/annotate", dict(project="third-repo", key="feat/demo", note="third-note"))
        self.assertIn("third-note", request("export-summary?project=third-repo"))
        health = request("health")
        self.assertEqual(health["versionToken"], initial["versionToken"])
        self.assertEqual(health["projectTokens"]["beta"], state["versionToken"])
        request("projects/delete", {"id": "alpha"}, 400)
        request("projects/delete", {"id": "third-repo"})
        self.assertNotIn("third-repo", request("health")["projectTokens"])
        request("state?project=third-repo", expected=400)
        self.assertEqual(request("requirements/create", {"title": "默认项目"}), request("state"))
        self.assertNotEqual(request("health")["versionToken"], initial["versionToken"])

    def mcp(self, framed):
        self.copy_app()
        repo = make_repo(self.root / "beta")
        self.alpha.create_requirement(dict(title="other-project-private"))
        self.beta.create_requirement(dict(title="本人编辑", note="token=EXAMPLE1"), by="user")
        self.beta.create_requirement(dict(title="only-done", status="done"))
        self.beta.annotate("branches", "feat/demo", {"note": "本人锁定"}, by="user")
        initial = self.alpha.path.read_bytes()

        def call(n, name, **args):
            return dict(id=n, method="tools/call", params=dict(name="board_" + name, arguments=args))

        requests = [
            dict(id=0, method="initialize", params=dict(protocolVersion="2025-03-26", capabilities={},
                                                        clientInfo=dict(name="test", version="1"))),
            dict(method="notifications/initialized"), dict(id="ping", method="ping"),
            dict(id=1, method="tools/list"), call(2, "context", repoPath=str(repo / "sub")),
            call(3, "sync", project="beta", fetch=False, includeAzure=False),
            call(4, "req_upsert", project="beta", title="新需求", agent="A", sessionId="abc", branch="feat/demo"),
            call(5, "req_upsert", project="beta", id="REQ-003", status="doing", agent="B", sessionId="def"),
            call(6, "branch_upsert", project="beta", branch="feat/demo", summary="分支说明", status="active"),
            call(7, "sessions_sync", project="beta", sessions=[dict(sessionId="def", sessionTitle="工作",
                                                                      status="password=EXAMPLE2")]),
            call(8, "req_upsert", project="beta", id="REQ-001", title="冲突", status="done"),
            call(9, "branch_upsert", project="beta", branch="origin/feat/demo", note="冲突"),
            call(10, "req_upsert", project="beta", id="REQ-001", note="冲突", force="false"),
            call(11, "req_upsert", project="beta", id="REQ-001", title="授权改名", force=True),
            call(12, "context", project="alpha", repoPath=str(repo)),
            call(13, "context", project="beta"),
            call(14, "req_upsert", project="beta", id="REQ-001", by="user", title="冒充"),
            dict(id=15, method="unsupported"), call(16, "unknown"),
            dict(method="tools/call", params=dict(name="board_req_upsert", arguments=dict(title="ignore"))),
        ]
        frames = []
        for request in requests:
            payload = json.dumps(dict(jsonrpc="2.0", **request), ensure_ascii=False).encode()
            frames.append((f"Content-Length: {len(payload)}\r\nContent-Type: application/json\r\n\r\n".encode()
                           + payload) if framed else payload + b"\n")
        p = subprocess.run([sys.executable, str(self.root / "mcp_server.py")], input=b"".join(frames),
                           capture_output=True, timeout=40)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, b"")
        self.assertNotIn(b"EXAMPLE", p.stdout)
        self.assertNotIn(b"other-project-private", p.stdout)
        self.assertNotIn(b"only-done", p.stdout)
        stream = io.BytesIO(p.stdout)
        responses = {}
        for request in requests:
            if "id" not in request:
                continue
            line = stream.readline()
            if framed:
                self.assertTrue(line.startswith(b"Content-Length: "), line)
                self.assertEqual(stream.readline(), b"\r\n")
                line = stream.read(int(line.split(b":")[1]))
            result = json.loads(line)
            self.assertEqual(result["jsonrpc"], "2.0")
            self.assertEqual(result["id"], request["id"])
            responses[result["id"]] = result
        self.assertEqual(stream.read(), b"")

        def content(n):
            response = responses[n]["result"]
            self.assertFalse(response["isError"], response)
            self.assertEqual(json.loads(response["content"][0]["text"]), response["structuredContent"])
            return response["structuredContent"]

        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(responses[0]["result"]["capabilities"], {"tools": {}})
        self.assertEqual(responses["ping"]["result"], {})
        self.assertEqual({t["name"] for t in responses[1]["result"]["tools"]},
                         {"board_context", "board_sync", "board_req_upsert", "board_branch_upsert", "board_sessions_sync"})
        self.assertEqual(content(2)["projectId"], "beta")
        self.assertEqual(content(3)["pendingProd"]["commitCount"], 1)
        self.assertEqual(content(4)["id"], "REQ-003")
        self.assertEqual([s["sessionId"] for s in content(5)["sessions"]], ["abc", "def"])
        self.assertEqual(content(6)["summary"], "分支说明")
        self.assertEqual(content(7)["recentSessions"][0]["sessionId"], "def")
        for n in (8, 9, 10, 12, 14):
            self.assertTrue(responses[n]["result"]["isError"])
        self.assertIn("title", content(11)["userLockedFields"])
        model = content(13)
        self.assertEqual([r["status"] for r in model["requirements"]], ["todo", "doing"])
        self.assertEqual(model["myUnmergedBranches"][0]["note"], "本人锁定")
        self.assertEqual(model["myUnmergedBranches"][0]["summary"], "分支说明")
        self.assertEqual(model["recentSessions"], content(7)["recentSessions"])
        self.assertEqual(model["reminders"]["runningPreviews"], [])
        self.assertEqual(responses[15]["error"]["code"], -32601)
        self.assertEqual(responses[16]["error"]["code"], -32602)
        self.assertEqual(initial, self.alpha.path.read_bytes())

    def test_mcp_ndjson(self):
        self.mcp(False)

    def test_mcp_content_length(self):
        self.mcp(True)

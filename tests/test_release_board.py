import io
import json
import os
import secrets
import sqlite3
import struct
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import board_cli
import scanner
from server import create_server
from state_store import Board, Busy, Locked, ROOT, atomic_write, exclusive, view


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.dict(os.environ, T3_USERDATA_DIR=str(self.root / "t3")))
        azure = dict(qa=dict(name="vm-demo-qa", resourceGroup="rg-demo-qa"),
                     prod=dict(name="vm-demo-prod", resourceGroup="rg-demo-prod"),
                     previewGroups=["rg-demo-east", "rg-demo-west"], previewPrefix="vm-demo-preview-")
        self.config = dict(id="demo-app", name="Demo App", repoPath=str(self.root), azure=azure,
                           qaBranch="origin/qa", mainBranch="origin/main", ownerAuthors=["alice"],
                           cutoffDate="2026-01-01", alwaysMineBranches=["work/standalone"],
                           temporaryBranchPrefixes=["work/"],
                           obsidianMemoPath=str(self.root / "memo.md"),
                           obsidianRequirementsPath=str(self.root / "requirements.md"))
        self.board = Board(self.root, self.config)


def t3_database(directory, projects, threads, runs=(), *, legacy=False):
    """Create a disposable T3 projection without touching an installed client."""
    directory.mkdir(exist_ok=True)
    path = directory / "statev2.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE projection_projects(project_id TEXT, workspace_root TEXT, deleted_at TEXT)")
        db.executemany("INSERT INTO projection_projects VALUES(?,?,NULL)", [(k, str(p)) for k, p in projects.items()])
        table = "projection_threads" if legacy else "orchestration_v2_projection_threads"
        db.execute(f"""CREATE TABLE {table}(thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT,
                     default_provider TEXT, branch TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT,
                     payload_json TEXT)""")
        for row in threads:
            values = dict(project_id="p", title="", default_provider=None, branch=None, archived_at=None,
                          deleted_at=None, updated_at="2026-01-01T00:00:00Z")
            values.update(row)
            values["payload_json"] = row.get("payload_json", json.dumps(row.get("payload", {})))
            db.execute(f"""INSERT INTO {table} VALUES(:thread_id,:project_id,:title,:default_provider,:branch,
                          :updated_at,:archived_at,:deleted_at,:payload_json)""", values)
        if not legacy:
            db.execute("""CREATE TABLE orchestration_v2_projection_runs(
                        thread_id TEXT, ordinal INTEGER, status TEXT, PRIMARY KEY(thread_id, ordinal))""")
            db.executemany("INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?)", runs)
    return path


class T3SessionTests(Fixture):
    def test_projection_filters_latest_run_status_and_providers(self):
        instance = "00000000-1111-2222-3333-444444444444"
        child = "thread:delegated-task:"
        threads = [
            dict(thread_id="a", default_provider="antigravity-" + instance, archived_at="yesterday"),
            dict(thread_id="b", payload={"modelSelection": {"instanceId": "codex-account"}}),
            dict(thread_id="c", archived_at="today", payload={"modelSelection": {"model": "claude-dev"}}),
            dict(thread_id="d", default_provider="cursor-alt", payload={"settledAt": "today"}),
            dict(thread_id="e", default_provider=instance, payload_json="{"),
            dict(thread_id=child + "active", default_provider="opencode-1"),
            dict(thread_id=child + "done"),
            dict(thread_id="sub", payload={"lineage": {"parentThreadId": "a"}}),
            dict(thread_id="starting", default_provider="pi-dev", payload={"lineage": {"kind": "delegated-task"}}),
            dict(thread_id="gone", deleted_at="today"),
            dict(thread_id="removed-project", project_id="removed"),
        ]
        path = t3_database(self.root / "t3", {"p": self.root, "removed": self.root}, threads, [
            ("a", 7, "in_progress"), ("a", 1, "failed"), ("b", 1, "failed"),
            (child + "active", 1, "running"), (child + "done", 2, "completed"),
            (child + "done", 1, "running"), ("starting", 1, "starting")])
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE projection_projects SET deleted_at='today' WHERE project_id='removed'")
        before = path.read_bytes()
        rows = scanner.scan_t3_sessions(self.root)
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn(instance, str(rows))
        self.assertNotIn("account", str(rows))
        self.assertEqual({r["sessionId"]: (r["agent"], r["status"]) for r in rows}, {
            "a": ("Antigravity", "进行中"), "b": ("Codex", "出错"), "c": ("Claude", "已归档"),
            "d": ("Cursor", "已完结"), "e": ("T3 Code", "待继续"),
            child + "active": ("OpenCode", "进行中"), "starting": ("Pi", "进行中")})

    def test_only_safe_metadata_and_chronological_limit(self):
        hidden = secrets.token_hex()
        payload = dict(title="  整理\n文档 ", branch="feat/search", messages=[dict(text=hidden)],
                       cwd=str(self.root), modelSelection=dict(instanceId=hidden, model="gpt-5-codex"))
        threads = [dict(thread_id="new", payload=payload, updated_at="2026-02-02T02:00:00Z"),
                   dict(thread_id="old", updated_at="2026-02-02T09:00:00+08:00"),
                   dict(thread_id="bad", updated_at="not a date", payload_json="[]")]
        threads.extend(dict(thread_id=str(i), title=title, branch="secret=" + hidden)
                       for i, title in enumerate([f"查看 {self.root}", "/tmp/" + hidden, "file:///tmp/" + hidden,
                                                  "Bearer " + hidden, "https://user:" + hidden + "@example.org"]))
        t3_database(self.root / "t3", {"p": self.root}, threads)
        rows = scanner.scan_t3_sessions(self.root)
        self.assertEqual(scanner.scan_t3_sessions(self.root, limit=2), rows[:2])
        self.assertEqual([r["sessionId"] for r in rows[:2]], ["new", "old"])
        self.assertEqual(set(rows[0]), {"sessionId", "sessionTitle", "agent", "status", "branch", "updatedAt"})
        self.assertEqual((rows[0]["sessionTitle"], rows[0]["branch"], rows[0]["agent"]),
                         ("整理 文档", "feat/search", "Codex"))
        self.assertEqual(rows[1]["sessionTitle"], "未命名会话")
        self.assertNotIn(hidden, str(rows))
        self.assertNotIn(self.root.name, str(rows))
        self.assertEqual(scanner.scan_t3_sessions(self.root, limit=0), [])

    def test_legacy_without_payload_or_runs_and_read_only_access(self):
        directory = self.root / "test # data"
        path = t3_database(directory, {"p": self.root}, [dict(thread_id=str(i)) for i in range(30)], legacy=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE projection_threads DROP COLUMN payload_json")
        connect = sqlite3.connect
        queries = []

        def readonly(database, **kwargs):
            self.assertTrue(kwargs["uri"])
            self.assertTrue(database.endswith("?mode=ro"))
            db = connect(database, **kwargs)
            db.set_trace_callback(queries.append)
            return db

        with patch("scanner.sqlite3.connect", side_effect=readonly):
            rows = scanner.scan_t3_sessions(self.root, userdata_dir=directory)
        self.assertEqual(len(rows), 25)
        self.assertIn("query_only", queries[0].lower())

    def test_absent_locked_or_invalid_projection_is_optional(self):
        directory = self.root / "t3"
        self.assertEqual(scanner.scan_t3_sessions(self.root), [])
        self.assertFalse(directory.exists())
        path = t3_database(directory, {"p": self.root}, [dict(thread_id="a")])
        for repo in ("", None, self.root / "missing"):
            self.assertEqual(scanner.scan_t3_sessions(repo), [])
        with closing(sqlite3.connect(path)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertEqual(scanner.scan_t3_sessions(self.root), [])
        path.write_bytes(b"not a database")
        with patch("scanner.scan", return_value=facts()):
            self.assertTrue(self.board.sync()["myUnmergedBranches"])
            self.assertEqual(self.board.read()["recentSessions"], [])

    def test_home_fallback_and_limit_after_filtering_many_children(self):
        root = self.root / "home"
        directory = root / ".t3" / "userdata"
        directory.mkdir(parents=True)
        rows = [dict(thread_id=f"thread:delegated-task:{n}", updated_at="2026-04-02") for n in range(35)]
        rows.extend([dict(thread_id="first", title="x" * 300, updated_at="2026-04-01"),
                     dict(thread_id="second", updated_at="2026-03-01")])
        checkout = str(self.root)
        t3_database(directory, {"p": checkout.upper() if os.name == "nt" else checkout}, rows)
        with patch("scanner.Path.home", return_value=root), patch.dict(os.environ, T3_USERDATA_DIR=""):
            sessions = scanner.scan_t3_sessions(checkout, limit=1)
        self.assertEqual([row["sessionId"] for row in sessions], ["first"])
        self.assertEqual(len(sessions[0]["sessionTitle"]), 200)


class HistoryTests(Fixture):
    def git(self, *args, data="", date="2026-12-12", author="alice"):
        env = dict(os.environ, GIT_AUTHOR_NAME=author, GIT_COMMITTER_NAME=author,
                   GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_EMAIL="test@example.invalid",
                   GIT_AUTHOR_DATE=date+"T12:00:00Z", GIT_COMMITTER_DATE=date+"T12:00:00Z")
        return subprocess.run(["git", "-C", str(self.root), *args], input=data.encode("utf-8"),
                              env=env, capture_output=True, check=True).stdout.decode().strip()

    def commit(self, message, *parents, **kwargs):
        flags = [v for p in parents for v in ("-p", p)]
        return self.git("commit-tree", self.tree, *flags, data=message, **kwargs)

    def test_dag_dedup_range_and_preview(self):
        self.git("init", "-q")
        self.tree = self.git("mktree")
        base = self.commit("base")
        first = self.commit("same title", base)
        ported = self.commit("old billing flow", base)
        shared = self.commit("new work", base)
        mine = self.commit("release feature", shared)
        team = self.commit("team work", base, author="bob")
        alone = self.commit("tools", base, author="bob")
        old = self.commit("old work", base, date="2025-10-01")
        stale = self.commit("other old work", base, date="2025-10-02")
        more = self.commit("partially applied", first)
        copied = self.commit("same title", base, date="2026-12-13")
        pr = self.commit("Merge pull request #900 from demo/one", base, copied)
        qa = self.commit("squashed billing\n\nPort the changes from " + ported[:9] + ".", pr)
        refs = {"remotes/origin/qa": qa, "remotes/origin/main": base, "heads/feat/picked": first,
                "heads/feat/billing": ported, "heads/work/ancestor": shared, "heads/work/alias": mine,
                "remotes/origin/feat/real": mine, "heads/feat/real": mine,
                "remotes/origin/team": team, "heads/work/standalone": alone,
                "heads/old": old, "heads/stale": stale, "heads/partial": more}
        self.git("update-ref", "--stdin", data="".join(f"update refs/{r} {v}\n" for r,v in refs.items()))
        self.config["azure"]["prodFallbackSha"] = base
        previous = {"azure": {"previews": [dict(name="vm-demo-preview-a",
                    sourceSha=shared, resourceGroup=self.config["azure"]["previewGroups"][0])]}}
        facts = scanner.scan(self.config, previous, {"old"}, fetch=False, include_azure=False)
        rows = {b["key"]: b for b in facts["myUnmergedBranches"]}
        self.assertEqual(set(rows), {"feat/real", "work/standalone", "old", "partial"})
        self.assertEqual(rows["feat/real"]["aheadCount"], 2)
        self.assertEqual(rows["feat/real"]["matchedPreviews"][0]["lag"], 1)
        self.assertTrue(rows["feat/real"]["matchedPreviews"][0]["cached"])
        self.assertEqual(len(rows["feat/real"]["refs"]), 3)
        self.assertEqual(facts["teamUnmergedBranches"][0]["key"], "origin/team")
        self.assertEqual(facts["prodRawCount"], 3)
        self.assertEqual(sorted(p["count"] for p in facts["prodItems"]), [1,2])
        self.assertEqual({c["sha"] for p in facts["prodItems"] for c in p["commits"]}, {qa,pr,copied})

    def test_fetch_failure_keeps_snapshot_and_flags_power_cache(self):
        cfg = self.config["azure"]
        group = cfg["previewGroups"][0]
        old = {"previews": [dict(name=cfg["previewPrefix"]+"a", resourceGroup=group,
                                 powerState="VM running", sourceSha="a"*40, slot="A")]}
        def query(rg, name, timeout, **kwargs):
            if kwargs.get("mode") == "power":
                raise scanner.ScanError("timeout")
            if rg == group:
                return [dict(name=cfg["previewPrefix"]+"a", sourceSha="b"*40,
                             resourceGroup=rg, powerState=None, cached=False)]
            return []
        with patch("scanner.query_vms", side_effect=query):
            azure, warnings = scanner.scan_azure(cfg, old, True)
        vm = azure["previews"][0]
        self.assertEqual(vm["sourceSha"],"b"*40)
        self.assertTrue(vm["powerCached"])
        self.assertEqual(vm["powerState"],"VM running")
        self.assertTrue(warnings)
        with (patch("scanner.git", side_effect=scanner.ScanError("失败")),
              patch("scanner.tip", return_value={"sha":"c"*40,"date":"2026-12-12"}),
              patch("scanner.scan_branches",return_value=([],[],{},{})),
              patch("scanner.prod_items",return_value=([],0))):
            result = scanner.scan(self.config,{},set(),include_azure=False)
        self.assertFalse(result["fetched"])
        self.assertIn("使用本地引用",result["warnings"][0])

    def test_requirement_progress_with_real_git_and_deleted_source_ref(self):
        self.git("init", "-q")
        self.tree = self.git("mktree")
        base = self.commit("base")
        feature = self.commit("feature work", base)
        abandoned = self.commit("never merged", base)
        merge = self.commit("Merge pull request #501 from owner/feat/work", base, feature)
        other = self.commit("unrelated change", merge)
        refs = {"remotes/origin/qa":base, "remotes/origin/main":base, "heads/feat/work":feature,
                "heads/feat/abandoned":abandoned}
        self.git("update-ref", "--stdin", data="".join(f"update refs/{r} {v}\n" for r,v in refs.items()))
        self.board.create_requirement(dict(title="真实提交", status="doing", branch="feat/work"))
        self.board.create_requirement(dict(title="仅删分支", status="doing", branch="feat/abandoned"))

        def sync(prod):
            azure = dict(qa={}, previews=[], prod=dict(sourceSha=prod, cached=False))
            with patch("scanner.scan_azure",return_value=(azure,[])):
                return self.board.sync(fetch=False)["requirements"][-2:]

        self.assertEqual(sync(base)[0]["branchStatus"]["stage"], "unmerged")
        self.git("update-ref", "refs/remotes/origin/qa", other)
        self.git("update-ref", "-d", "refs/heads/feat/work")
        self.git("update-ref", "-d", "refs/heads/feat/abandoned")
        released, missing = sync(base)
        self.assertEqual(released["branchStatus"]["stage"], "in_qa")
        self.assertEqual(released["branchStatus"]["suggestedStatus"], "testing")
        self.assertEqual(missing["branchStatus"]["stage"], "unknown")
        self.assertIsNone(missing["branchStatus"]["suggestedStatus"])
        self.board.update_requirement(released["id"], {"status":"testing"}, by="user")
        shipped = sync(merge)[0]
        self.assertEqual(shipped["status"], "testing")
        self.assertEqual(shipped["branchStatus"]["stage"], "in_prod")
        self.assertEqual(shipped["branchStatus"]["suggestedStatus"], "done")
        self.assertEqual(self.board.read()["facts"]["prodRawCount"], 1)

    def test_partial_azure_and_cache(self):
        az = self.config["azure"]
        good, bad = az["previewGroups"]
        old = dict(previews=[dict(name=az["previewPrefix"]+"e", slot="E", sourceSha="e"*40,
                                  resourceGroup=bad, powerState="VM stopped")])
        def query(rg, name, timeout, **kwargs):
            if rg == bad:
                raise scanner.ScanError("权限不足")
            return [dict(name=name or az["previewPrefix"]+"blue-01", resourceGroup=rg, cached=False,
                         sourceSha="d"*40, powerState="VM running")]
        with patch("scanner.query_vms", side_effect=query):
            azure, warnings = scanner.scan_azure(az, old, True)
        self.assertEqual(len(warnings),1)
        self.assertEqual([v["slot"] for v in azure["previews"]], ["BLUE-01","E"])
        self.assertTrue(azure["previews"][1]["cached"])
        self.assertFalse(azure["previews"][0]["cached"])

    def test_deleted_branch_replayed_into_qa_and_prior_pr_survive_release(self):
        self.git("init", "-q")
        self.tree = self.git("mktree")
        base = self.commit("base")
        feature = self.commit("完整移植的功能", base)
        prior = self.commit("earlier work", base)
        pr = self.commit("Merge pull request #902 from demo/feat/earlier", base, prior)
        replay = self.commit("完整移植的功能", pr)
        self.git("update-ref","refs/remotes/origin/qa",pr)
        self.git("update-ref","refs/remotes/origin/main",base)
        self.git("update-ref","refs/heads/feat/rewrite",feature)
        self.board.create_requirement(dict(title="跟踪已删除分支", branch="feat/earlier", status="doing"))
        self.board.create_requirement(dict(title="移植到测试", branch="feat/rewrite", status="doing"))
        def progress(prod):
            azure = dict(qa={}, previews=[], prod=dict(sourceSha=prod, cached=False))
            with patch("scanner.scan_azure", return_value=(azure, [])):
                rows = self.board.sync(fetch=False)["requirements"]
                return [r["branchStatus"]["stage"] for r in rows[-2:]]
        self.assertEqual(progress(base), ["in_qa","unmerged"])
        self.git("update-ref","refs/remotes/origin/qa",replay)
        self.git("update-ref","-d","refs/heads/feat/rewrite")
        self.assertEqual(progress(base), ["in_qa","in_qa"])
        self.assertEqual(progress(pr), ["in_prod","in_qa"])
        self.assertEqual(progress(replay), ["in_prod","in_prod"])


def facts():
    branch = dict(key="feat/demo", sha="a"*40, date="2026-12-15", refs=["feat/demo","origin/feat/demo"],
                  aheadCount=1, matchedPreviews=[], latestSubject="first", author="alice", commits=[])
    item = dict(key="pr42", sha="b"*40, prs=[], title="搜索筛选", owner="team", count=1, commits=[])
    return dict(myUnmergedBranches=[branch], teamUnmergedBranches=[], prodItems=[item],
                prodRawCount=1, azure={"previews":[]}, warnings=[])


class StoreTests(Fixture):
    def setUp(self):
        super().setUp()
        with patch("scanner.scan", return_value=facts()):
            self.start = self.board.sync()

    def test_ai_and_force_preserve_user_locks(self):
        self.board.annotate("branches","origin/feat/demo",{"note":"手改","status":"hold"},by="user")
        with self.assertRaises(Locked):
            self.board.annotate("branches","feat/demo",{"note":"AI","status":"active","summary":"变化"})
        self.assertEqual(view(self.board.read())["myUnmergedBranches"][0]["summary"],"")
        self.board.annotate("branches","feat/demo",{"summary":"补摘要"})
        args = ["upsert-branch","feat/demo","--note","替换","--status","active"]
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(board_cli.main(args,self.board),1)
            self.assertEqual(board_cli.main(args+["--force"],self.board),0)
        entry = self.board.read()["annotations"]["branches"]["feat/demo"]
        self.assertEqual(sorted(entry["userLockedFields"]), ["note","status"])
        self.assertEqual(entry["note"], "替换")
        self.assertEqual(entry["summary"], "补摘要")
        self.board.annotate("prodItems","pr42",{"checked":True,"note":""},by="user")
        with self.assertRaises(Locked):
            self.board.annotate("prodItems","pr42",{"checked":False})

    def test_regrouped_release_keeps_note_only_on_matching_lead_commit(self):
        original = self.start["prodItems"][0]
        self.board.annotate("prodItems", original["key"], {"checked": True, "note": "注意索引"}, by="user")
        before = self.board.read()["annotations"]["prodItems"][original["key"]]
        current = facts()
        lead = current["prodItems"][0]
        lead["key"] = "commit-" + lead["sha"][:12]
        current["prodItems"].append(dict(lead, key="commit-" + "a"*12, sha="a"*40))
        with patch("scanner.scan", return_value=current):
            saved, other = self.board.sync()["prodItems"]
        self.assertEqual(saved["note"], "注意索引")
        self.assertFalse(saved["checked"])
        self.assertEqual(saved["userLockedFields"], ["note"])
        self.assertEqual(other["note"], "")
        self.assertEqual(self.board.read()["annotations"]["prodItems"][original["key"]], before)
        with self.assertRaises(Locked):
            self.board.annotate("prodItems", saved["key"], {"note": "覆盖"})
        self.board.annotate("prodItems", saved["key"], {"note": "改为检查排序"}, by="user")
        with patch("scanner.scan", return_value=facts()):
            self.board.sync()
        with patch("scanner.scan", return_value=current):
            self.assertEqual(self.board.sync()["prodItems"][0]["note"], "改为检查排序")

    def test_atomic_render_failures_and_version(self):
        before = self.board.path.read_bytes()
        with patch("state_store.os.replace",side_effect=OSError("blocked")):
            with self.assertRaises(OSError):
                atomic_write(self.board.path, "invalid")
        self.assertEqual(self.board.path.read_bytes(),before)
        self.assertFalse(list(self.root.glob("*.tmp")))
        self.board.annotate("prodItems", "pr42", {"note": "上线前检查搜索索引"})
        model = self.board.annotate("branches","feat/demo",{"summary":"中文说明","note":"token=EXAMPLE"})
        self.assertGreater(int(model["versionToken"]),int(self.start["versionToken"]))
        memo = self.board.memo.read_text(encoding="utf8")
        self.assertIn("中文说明",memo)
        self.assertIn("上线前检查搜索索引",memo)
        self.assertNotIn("EXAMPLE",memo)
        self.assertEqual(self.board.read()["versionToken"], model["versionToken"])

    def test_lifecycle_and_concurrent_edit(self):
        def scan(*args,**kwargs):
            self.board.annotate("branches","feat/demo",{"note":"刷新期间编辑"},by="user")
            return facts()
        with patch("scanner.scan", side_effect=scan):
            self.assertEqual(self.board.sync()["myUnmergedBranches"][0]["note"],"刷新期间编辑")
        with exclusive(self.board.sync_lock):
            with self.assertRaises(Busy):
                self.board.sync()
        with patch("scanner.scan",side_effect=scanner.ScanError("失败")):
            with self.assertRaises(scanner.ScanError):
                self.board.sync()
        self.assertEqual(len(view(self.board.read())["myUnmergedBranches"]),1)
        with patch("scanner.scan",return_value=dict(facts(),myUnmergedBranches=[])):
            self.board.sync()
        self.assertTrue(self.board.read()["annotations"]["branches"]["feat/demo"]["mergedIntoQa"])
        with patch("scanner.scan",return_value=facts()):
            restored = self.board.sync()["myUnmergedBranches"][0]
        self.assertFalse(restored["mergedIntoQa"])
        self.assertEqual(restored["note"],"刷新期间编辑")

    def test_remote_local_name_roundtrip_keeps_locks(self):
        remote = "origin/feat/search"
        local = remote.removeprefix("origin/")
        self.board.annotate("branches", remote, {"note": "保留手改"}, by="user")
        for key in (local, remote):
            snapshot = facts()
            snapshot["myUnmergedBranches"][0].update(key=key, refs=[key])
            with patch("scanner.scan", return_value=snapshot):
                updated = self.board.sync()
            self.assertEqual(updated["myUnmergedBranches"][0]["note"], "保留手改")
            with self.assertRaises(Locked):
                self.board.annotate("branches", local, {"note": "AI"})

    def http_client(self):
        server = create_server(self.board,0)
        self.assertEqual(server.server_address[0],"127.0.0.1")
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

        def request(path, body=None, status=200, **headers):
            conn = HTTPConnection(*server.server_address,timeout=4)
            try:
                conn.request("GET" if body is None else "POST",path,
                             json.dumps(body) if body is not None else None,
                             {"Content-Type":"application/json", **headers})
                res = conn.getresponse()
                data = res.read()
                self.assertEqual(res.status,status,data)
                return json.loads(data) if "application/json" in res.getheader("Content-Type") else data
            finally:
                conn.close()

        return request

    def test_http_and_cli_shared_model(self):
        request = self.http_client()
        version = request("/api/health")["versionToken"]
        self.assertIn("Release Board",request("/").decode())
        self.assertEqual(request("/api/state")["versionToken"],version)
        request("/api/branches/annotate",dict(key="feat/demo",note="手工标注",status="active"))
        request("/api/prod/annotate",dict(key="pr42",note="已核对",checked=True))
        self.assertTrue(request("/api/state")["prodItems"][0]["checked"])
        self.assertIn("手工标注",request("/api/export-summary").decode())
        request("/api/branches/annotate",dict(key="feat/demo",by="ai"),400)
        request("/api/prod/annotate",dict(key="pr42",checked="false"),400)
        request("/api/branches/annotate",dict(key="feat/demo",note="注入"),403,Origin="http://other.invalid")
        request("/api/state",status=403,Host="other.invalid")
        self.board.annotate("branches","feat/demo",{"summary":"AI 更新"})
        self.assertNotEqual(version,request("/api/health")["versionToken"])
        with patch("scanner.scan",return_value=facts()):
            refreshed = request("/api/refresh",dict(fetch=False,azure=False))
        self.assertEqual(refreshed["myUnmergedBranches"][0]["summary"],"AI 更新")
        self.assertEqual(refreshed["prodItems"][0]["note"],"已核对")
        with exclusive(self.board.sync_lock):
            request("/api/refresh",{},409)

    def test_icon_directory(self):
        data = (ROOT/"assets/app.ico").read_bytes()
        self.assertEqual(struct.unpack_from("<HHH",data),(0,1,4))
        for index,size in enumerate((16,32,48,256)):
            w,h,_,_,_,bits,length,offset = struct.unpack_from("<4BHHII",data,6+16*index)
            self.assertEqual((w or 256,h or 256,bits),(size,size,32))
            self.assertLessEqual(offset+length,len(data))
            self.assertEqual(struct.unpack_from(">II",data,offset+16),(size,size))

    def cli(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(board_cli.main([*args, "--json"], self.board), expected, err.getvalue())
        return json.loads((err if expected else out).getvalue())

    def test_requirement_cli_crud_and_lifecycle(self):
        req = self.cli("req-add", "  准备测试  ", "--requester","bob", "--desc","一\n二",
                       "--session-id","session://example", "--session-title","验收", "--agent","Codex",
                       "--priority","low", "--branch","origin/feat/demo", "--note","待办")
        self.assertEqual(req["id"], "REQ-001")
        self.assertEqual(req["title"], "准备测试")
        self.assertEqual(req["description"], "一\n二")
        self.assertEqual(req["sessionTitle"], "验收")
        self.assertEqual(req["sessionId"], "session://example")
        self.assertEqual(req["branch"], "feat/demo")
        self.assertEqual(req["priority"], "low")
        self.assertEqual(req["userLockedFields"], [])
        self.assertEqual(req["createdAt"], req["updatedAt"])
        self.assertTrue(all(req[k] is None for k in ("startedAt", "testingAt", "doneAt")))
        self.assertEqual(self.cli("req-list", "--status","todo"), [req])
        for day, (status, field) in enumerate([("doing","startedAt"), ("testing","testingAt"),
                                               ("done","doneAt"), ("paused",None), ("doing",None)], 1):
            time = f"2026-12-{day:02d}T13:01:00+08:00"
            with patch("scanner.now", return_value=time):
                edited = self.cli("req-update", req["id"], "--status",status, "--title","开始验收")
            self.assertEqual(edited["updatedAt"], time)
            if field:
                self.assertEqual(edited[field], time)
        self.assertEqual(edited["startedAt"][8:10], "01")
        self.assertEqual(edited["testingAt"][8:10], "02")
        self.assertEqual(edited["doneAt"][8:10], "03")
        self.assertEqual(edited["title"], "开始验收")
        self.assertEqual(self.cli("req-delete", req["id"]), {"deleted":True, "id":req["id"]})
        self.assertNotIn(req["id"], [r["id"] for r in self.cli("req-list")])
        self.assertIn("error", self.cli("req-delete", req["id"], expected=1))

    def test_empty_requirements_and_edits_survive_sync(self):
        self.assertEqual(self.start["requirements"], [])
        self.assertEqual(self.board.read()["annotations"], {"branches": {}, "prodItems": {}})
        for status in ("doing", "testing"):
            self.board.create_requirement({"title": "首次验收", "status": status})
        rows = self.board.read()["requirements"]
        self.assertEqual([r["id"] for r in rows], ["REQ-001", "REQ-002"])
        self.assertTrue(rows[0]["startedAt"] and rows[1]["testingAt"])
        self.assertIsNone(rows[1]["startedAt"])
        for row in rows:
            self.board.delete_requirement(row["id"])
        with patch("scanner.scan", return_value=facts()):
            self.assertEqual(self.board.sync()["requirements"], [])
        self.assertEqual(self.board.read()["nextReqSeq"], 3)
        self.assertEqual(self.cli("req-add","新单")["id"], "REQ-003")

        def scan(*args, **kwargs):
            self.board.update_requirement("REQ-003", {"note":"扫描时填写"}, by="user")
            return facts()
        with patch("scanner.scan", side_effect=scan):
            self.assertEqual(self.board.sync()["requirements"][0]["note"], "扫描时填写")
        self.assertNotIn("REQ-001", self.board.requirements_doc.read_text(encoding="utf-8"))

    def test_requirement_http_locks_and_exports(self):
        request = self.http_client()
        api = "/api/requirements/"
        model = request(api+"create", dict(title="手写需求", priority="high", note="请核对"))
        req = model["requirements"][-1]
        self.assertEqual(req["updatedBy"], "user")
        self.assertEqual(req["userLockedFields"], ["note","priority","title"])
        self.cli("req-update", req["id"], "--branch","feat/demo", "--status","doing")
        changed = request(api+"update", dict(id=req["id"], sessionTitle="会话名称", status="testing"))
        req = changed["requirements"][-1]
        self.assertEqual(req["userLockedFields"], ["note","priority","sessionTitle","status","title"])
        self.assertEqual(changed["myUnmergedBranches"][0]["linkedRequirements"][0]["id"], req["id"])
        args = ("req-update", req["id"], "--note","修改", "--agent","Claude")
        self.assertIn("锁定", self.cli(*args,expected=1)["error"])
        self.assertEqual(self.board.read()["requirements"][-1]["agent"], "")
        updated = self.cli(*args,"--force")
        self.assertEqual(updated["userLockedFields"], req["userLockedFields"])
        self.assertEqual(updated["updatedBy"], "ai")
        self.assertEqual(updated["note"], "修改")
        self.assertIn("agent", self.cli("req-update", req["id"], "--agent","Codex","--by","user")["userLockedFields"])
        text = request("/api/export-requirements").decode()
        self.assertIn("已给测试", text)
        self.assertIn("手写需求", text)
        self.assertNotIn("###", text)
        request(api+"update",dict(id=req["id"],force=True),400)
        request(api+"create",dict(title="伪造",by="ai"),400)
        request(api+"delete",dict(id=req["id"],extra=True),400)
        request(api+"delete",dict(id=req["id"]),403,Origin="https://other.invalid")
        request("/api/export-requirements",status=403,Host="other.invalid")
        request("/api/export-requirements",status=403,**{"Sec-Fetch-Site":"cross-site"})
        result = request(api+"delete",dict(id=req["id"]))
        self.assertEqual(result["myUnmergedBranches"][0]["linkedRequirements"], [])
        self.assertEqual(result, request("/api/state"))
        request(api+"update",dict(id=req["id"],note="过期"),400)

    def test_requirement_validation(self):
        before = self.board.path.read_bytes()
        for fields in ({}, {"title":""}, {"title":" \n"}, {"title":"一\n二"}, {"title":1},
                       {"title":"长"*201}, {"title":"测试","description":"长"*4001},
                       {"title":"测试","status":"future"}, {"title":"测试","priority":True},
                       {"title":"测试","branch":"a b"}, {"title":"测试","createdAt":"伪造"},
                       {"title":"测试","userLockedFields":[]}):
            with self.subTest(fields=list(fields)), self.assertRaises(ValueError):
                self.board.create_requirement(fields)
        self.assertEqual(before,self.board.path.read_bytes())
        self.board.create_requirement({"title":"好"*200, "description":"文"*4000})

    def test_requirement_branch_view_only_and_legacy_merge(self):
        self.board.create_requirement(dict(title="搜索筛选", status="doing", branch="origin/feat/demo"))
        state = self.board.read()
        branch = state["facts"]["myUnmergedBranches"][0]
        branch["matchedPreviews"] = [dict(slot="A",lag=0),dict(slot="D",lag=2)]
        initial = json.dumps(state)
        result = view(state)
        req = result["requirements"][-1]
        self.assertEqual(req["branchStatus"]["stage"], "unmerged")
        self.assertEqual(req["branchStatus"]["previewSlots"], ["A","D"])
        self.assertEqual(req["branchStatus"]["sha"], branch["sha"])
        self.assertEqual(result["myUnmergedBranches"][0]["linkedRequirements"],
                         [dict(id=req["id"],title="搜索筛选",status="doing")])
        self.assertEqual(initial, json.dumps(state))
        state["facts"]["teamUnmergedBranches"] = [state["facts"]["myUnmergedBranches"].pop()]
        self.assertEqual(view(state)["requirements"][-1]["branchStatus"]["stage"], "unmerged")
        state["facts"]["teamUnmergedBranches"] = []
        state["annotations"]["branches"]["origin/feat/demo"] = dict(mergedIntoQa=True)
        def progress():
            return view(state)["requirements"][-1]["branchStatus"]
        self.assertEqual(progress()["stage"], "in_qa")
        self.assertEqual(progress()["suggestedStatus"], "testing")
        state["requirements"][-1]["status"] = "testing"
        self.assertIsNone(progress()["suggestedStatus"])
        state["facts"].update(prodItems=[], prodRawCount=None)
        self.assertNotEqual(progress()["stage"], "in_prod")
        state["facts"].update(prodRawCount=0, prod=dict(fallback=True))
        self.assertNotEqual(progress()["stage"], "in_prod")
        state["facts"]["prod"]["fallback"] = False
        state["facts"]["azure"]["prod"] = dict(cached=True)
        self.assertNotEqual(progress()["stage"], "in_prod")
        state["facts"]["azure"]["prod"]["cached"] = False
        self.assertEqual(progress()["stage"], "in_prod")
        self.assertEqual(progress()["suggestedStatus"], "done")
        for status in ("todo","paused","done"):
            state["requirements"][-1]["status"] = status
            self.assertIsNone(progress()["suggestedStatus"])

    def test_device_credentials_are_redacted_in_exports(self):
        value = "rbdev_" + secrets.token_urlsafe(32)
        self.board.create_requirement(dict(title="记录", note="粘贴的内容 " + value))
        self.assertIn(value, self.board.read()["requirements"][0]["note"])
        self.assertNotIn(value, self.board.requirements_doc.read_text(encoding="utf-8"))
        self.assertNotIn(value, self.http_client()("/api/export-requirements").decode())

    def test_requirement_markdown_scrubbing_and_atomic_failure(self):
        target = self.board.requirements_doc
        req = self.board.create_requirement(dict(title="文档验收", requester="bob", agent="Claude",
            sessionTitle="联调", sessionId="https://test.invalid/?token=EXAMPLE1",
            description="第一行\n第二行", note="密钥：EXAMPLE2", branch="feat/demo"))["requirements"][-1]
        text = target.read_text(encoding="utf-8")
        headings = ["开发中","未开工","已给测试","已上线历史","暂缓/取消"]
        positions = [text.index("## "+title) for title in headings]
        self.assertEqual(positions,sorted(positions))
        for label in ("文档验收","bob","Claude","联调","feat/demo","第一行","第二行","建单","已隐藏敏感内容"):
            self.assertIn(label, text)
        self.assertNotIn("EXAMPLE", text)
        self.board.update_requirement(req["id"], {"note":'{"api_key": "EXAMPLE3"}'})
        self.assertNotIn("EXAMPLE", target.read_text(encoding="utf-8"))
        text = target.read_text(encoding="utf-8")
        self.assertNotIn("EXAMPLE",self.http_client()("/api/export-requirements").decode())

        replace = os.replace
        def fail_doc(src, dst):
            self.assertEqual(Path(src).parent, Path(dst).parent)
            if dst == target:
                raise OSError("只读")
            replace(src, dst)
        with patch("state_store.os.replace", side_effect=fail_doc), self.assertRaisesRegex(OSError,"已保存"):
            self.board.update_requirement(req["id"], {"note":"重新生成"})
        self.assertEqual(target.read_text(encoding="utf-8"), text)
        self.assertFalse(list(self.root.glob(".release-*.tmp")))
        with patch("scanner.scan", return_value=facts()):
            self.board.sync()
        self.assertIn("重新生成", target.read_text(encoding="utf-8"))
        self.assertFalse(list(self.root.glob(".release-*.tmp")))


if __name__ == "__main__":
    unittest.main()

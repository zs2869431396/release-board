"""Exercise the v3 UI against two live desktop daemons and a temporary cloud."""
import argparse
import hashlib
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

import ai_connect
import scanner
import server
import sync_server
from state_store import ROOT, Board, add_project, write_json
from sync_engine import login, sync_project
from tests.edge import edge
from tests.edge_sync import controls, serving, session_projection
from tests.test_v2 import git, make_repo


@contextmanager
def other_computer(home):
    # Run the second desktop with its own T3 environment, as on separate machines.
    env = dict(os.environ, RELEASE_BOARD_DATA_DIR=str(home), T3_USERDATA_DIR=str(home / "t3"),
               RELEASE_BOARD_AI_HOME=str(home / "clients"))
    code = """import server, threading
with server.create_server(port=0) as service:
    thread = threading.Thread(target=service.serve_forever, args=(.02,))
    thread.start()
    try:
        input()
    finally:
        service.shutdown()
        thread.join()
"""
    with subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=env, stdin=subprocess.PIPE) as child:
        try:
            yield
        finally:
            child.communicate(b"\n", timeout=15)
            assert child.returncode == 0


def exercise(root, screenshots):
    cloud = sync_server.create_server("127.0.0.1", 0, data_dir=root / "cloud", cookie_secure=False)
    with serving(cloud) as remote, edge(root / "edge") as page:
        credentials = dict(username="Demo", password=secrets.token_urlsafe(), serverUrl=remote)
        desktop, home = root / "desktop", root / "home"
        desktop.mkdir()
        home.mkdir()
        desk_repo = make_repo(desktop / "Docs")
        other = make_repo(home / "Docs")
        for repo, branch in ((desk_repo, "feat/search"), (other, "fix/mobile-nav")):
            git(repo, "branch", "main", "stable")
            git(repo, "branch", "qa", "integration")
            git(repo, "branch", "-m", branch)
        assert login(home, dict(credentials, deviceName="家里电脑"), setup=True)["ok"]
        add_project(home, dict(name="文档协作", repoPath=str(other), syncEnabled=True))
        session_projection(home / "t3", other, True)
        with patch.dict(os.environ, T3_USERDATA_DIR=str(home / "t3")):
            board = Board(home)
            board.refresh(fetch=False, include_azure=False)
        for title, status in [("改进全文搜索", "doing"), ("支持多级目录", "testing"), ("导出文档", "todo"),
                              ("移动端菜单", "done"), ("同步标签", "doing"), ("导入 Markdown", "todo")]:
            board.create_requirement(dict(title=title, status=status))
        assert sync_project(board)["ok"]
        db_path = session_projection(root / "t3", desk_repo, False)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("ALTER TABLE projection_projects ADD COLUMN name TEXT")
            db.execute("UPDATE projection_projects SET name='文档协作'")
            db.execute("UPDATE orchestration_v2_projection_threads SET title=?, branch=? WHERE thread_id='5'",
                       ("整理标签面板的空状态", "design/tags"))
            for key, name in [("studio", "设计工作台"), ("library", "组件库"), ("notes", "团队笔记")]:
                repo = make_repo(root / key)
                db.execute("INSERT INTO projection_projects VALUES(?,?,NULL,?)", (key, str(repo), name))
        for client, path in ai_connect.config_paths().items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('[profile]\nname="demo"\n' if client == "codex" else "{}", encoding="utf-8")
        assert login(desktop, dict(credentials, deviceName="主开发机"))["imported"] == 1
        assert Board(desktop).config["repoPath"] == str(desk_repo)
        Board(desktop).annotate("branches", "feat/search", dict(status="active", summary="优化文档搜索建议的排序",
                                                               note="验证精确匹配与最近使用的权重"))
        app = server.create_server(root=desktop, port=0)
        with serving(app) as local, other_computer(home):
            ui = controls(page, screenshots)
            ui.desktop(1280, 880)
            page.open(local + "?desktopPreview=1")
            ui.until("one('#liveStatus')?.innerText.includes('实时同步中') && one('#onlinePill').innerText.includes('2 台')")
            ui.until("visible('#recent') && !one('#refresh').disabled && !visible('#toast') && visible('#aiHint')")
            assert ui.js("['家里电脑','主开发机'].every(name=>one('#recent').innerText.includes(name))")
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute("UPDATE orchestration_v2_projection_threads SET title=?,updated_at=? WHERE thread_id='0'",
                           ("优化搜索建议的相关性排序", scanner.now()))
            started = time.monotonic()
            ui.until("one('#recent').innerText.includes('相关性排序')")
            elapsed = time.monotonic() - started
            assert elapsed < 6
            ui.layout("01-workbench")
            ui.click("#aiHint")
            ui.click('[data-client="t3"]')
            ui.until("one('[data-client=t3]').innerText.includes('已接入') && !one('#syncForm').inert")
            assert ai_connect.config_paths()["t3"].with_name("settings.json.bak").read_bytes() == b"{}"
            ui.click("#devicesPanel summary")
            ui.until("one('#devices').querySelectorAll('strong.online').length===2")
            ui.layout("02-sync-ai")
            ui.click("#closeSync")
            releases = cloud.store.root / "releases"
            releases.mkdir()
            content = b"isolated Edge fixture, never executed"
            (releases / "Setup.exe").write_bytes(content)
            write_json(releases / "latest.json", dict(version="3.1.0", file="Setup.exe",
                                                       sha256=hashlib.sha256(content).hexdigest(), notes="示例更新"))
            page.open(local + "?desktopPreview=1")
            ui.until("visible('#updatePill') && one('#updatePill').innerText.includes('v3.1.0') && !visible('#toast')"
                     " && !one('#refresh').disabled && one('#liveStatus').innerText.includes('实时同步中')")
            assert ui.js("one('#recent').innerText.includes('核对手机端目录导航')")
            ui.layout("03-update")
            ui.click("#addProject")
            ui.until("one('#discoveredProjects').children.length===3")
            assert ui.js("one('#projectForm [name=syncEnabled]').checked")
            ui.layout("04-discovery")
            ui.click("#discoveredProjects button")
            ui.until("one('#projectForm [name=name]').value==='设计工作台' && !one('#saveProject').disabled")
            ui.js("one('#projectForm [name=name]').focus();one('#projectForm [name=name]').value='正在编辑'")
            Board(home).update_requirement("REQ-001", dict(note="Other computer"))
            assert sync_project(Board(home))["ok"]
            ui.until("document.activeElement.value==='正在编辑'")
            deadline = time.monotonic() + 5
            while Board(desktop).read()["requirements"][0]["note"] != "Other computer":
                assert time.monotonic() < deadline
                time.sleep(.05)
            assert ui.js("visible('#projectDialog') && document.activeElement.value==='正在编辑'")
            ui.click("#cancelProject")
            page.open("about:blank")
            print(f"Two-device Edge SSE, AI, self-hosted release and quick add passed. SQLite to UI {elapsed:.2f}s.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    screenshots = parser.parse_args().screenshots
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-") as folder,
          patch.dict(os.environ, ADMIN_USERNAME="", ADMIN_PASSWORD="", SYNC_TOKEN="", EXTERNAL_AUTH_BASE_URL="",
                     RELEASE_BOARD_APP_EXE="", RELEASE_BOARD_UPDATE_KEY="")):
        exercise(Path(folder), screenshots)


if __name__ == "__main__":
    main()

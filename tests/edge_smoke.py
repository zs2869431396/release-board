"""Isolated Microsoft Edge smoke test: python -m tests.edge_smoke [--screenshots DIR]."""
import argparse
import json
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from server import create_server
from state_store import ROOT, Board, load_config, remove_project, write_json
from tests.edge import edge
from tests.test_release_board import facts
from tests.test_v2 import make_repo


def sample_board(root):
    project = dict(id="demo-app", name="Demo App", repoPath=str(root / "demo-app"),
                   qaBranch="origin/qa", mainBranch="origin/main", azure={"sample": True})
    write_json(root / "config.json", dict(defaultProjectId="demo-app", projects=[project], staleDays=7))
    board = Board(root)
    now = datetime.now().astimezone().replace(microsecond=0)

    def ago(days):
        return (now - timedelta(days=days)).isoformat()

    snapshot = facts()
    branch = snapshot["myUnmergedBranches"][0]
    changes = [
        ("search", "按标签搜索", "多个标签可以组合筛选，清空条件后恢复完整列表。"),
        ("billing", "账单按月份筛选", "核对跨年查询时的起止时间。"),
        ("navigation", "改进键盘导航", "检查弹窗关闭后的焦点位置。"),
        ("account", "首次登录引导", "等待测试账号，验证首次登录后的引导。"),
        ("export", "长文档分段导出", "确认图表跨页时的排版。"),
        ("history", "按项目查找历史记录", "等同事确认筛选条件。"),
    ]
    slots = [dict(slot=s, name="Preview " + s, powerState="VM running" if s in "AB" else "VM deallocated",
                  branch="feat/" + name, lag=0, integrated=False) for s, (name, _, _) in zip("ABCDEF", changes)]
    snapshot.update(syncedAt=ago(0), qa=dict(sha="a" * 40),
                    azure=dict(qa=dict(sourceSha="a" * 40), prod=dict(sourceSha="b" * 40), previews=slots))
    snapshot["myUnmergedBranches"] = [
        dict(branch, key=slots[i]["branch"], refs=[slots[i]["branch"]], date=ago(i), isRemote=i != 3,
             isLocal=True, matchedPreviews=[slots[i]] if i < 2 else [], status="active" if i < 4 else "hold",
             summary=title, note=note) for i, (_, title, note) in enumerate(changes)]
    releases = ["搜索结果排序", "登录页表单验证", "导入表格时校验日期", "更新帮助文档", "优化列表滚动"]
    snapshot["prodItems"] = [dict(snapshot["prodItems"][0], key=f"item-{i}", title=title,
                                  note="上线前检查索引" if i == 0 else "", owner="me" if i < 3 else "team",
                                  date=ago(i + 1))
                             for i, title in enumerate(releases)]
    snapshot["prodRawCount"] = len(releases)
    with patch("scanner.scan", return_value=snapshot):
        board.sync(fetch=False, include_azure=False)
    with patch("scanner.now", return_value=ago(3)):
        board.create_requirement(dict(title=changes[0][1], requester="客户", priority="high", status="doing",
                                      description="搜索结果需要支持多个标签。",
                                      note="桌面端已完成，等联调结果。", agent="Claude",
                                      sessionTitle="整理标签规则", sessionId="planning-01"))
    rows = [("doing", "账单按月份筛选", "同事", 1), ("doing", "首次登录引导", "自己", 9),
            ("todo", "导出文档时保留图表格式", "客户", 0), ("todo", "按项目查找历史记录", "同事", 2),
            ("testing", "搜索结果排序", "老板", 8), ("testing", "优化项目侧栏宽度", "客户", 2),
            ("done", "补全账单明细", "客户", 3), ("done", "增加语言选择", "同事", 4)]
    for status, title, requester, days in rows:
        with patch("scanner.now", return_value=ago(days)):
            board.create_requirement(dict(title=title, requester=requester, status=status))
    board.sync_sessions([dict(agent="Codex", sessionTitle="搜索联调", sessionId="search-02",
                              branch="feat/search", updatedAt=ago(0)),
                         dict(agent="Antigravity", sessionTitle="发布页验收", sessionId="review-03",
                              branch="feat/billing", updatedAt=ago(1))])
    return board


@contextmanager
def instance(root):
    root.mkdir()
    with create_server(root=root, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/"
        finally:
            server.shutdown()
            thread.join()


def exercise(page, root, screenshots):
    def run(method, *args):
        page.evaluate(f"smoke.{method}({','.join(json.dumps(str(arg)) for arg in args)})")

    def capture(name):
        if screenshots:
            page.screenshot(screenshots / f"final-{name}.png")

    helper = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
    page.call("Page.enable")
    page.call("Page.addScriptToEvaluateOnNewDocument", source=helper)
    first = root / "first"
    with instance(first) as url:
        page.open(url)
        run("welcome")
        assert not (first / "config.json").exists()
        capture("empty-onboarding")
        run("first", make_repo(first / "Demo Project"))
        assert load_config(first)["defaultProjectId"] == "demo-project"
        assert Board(first).read()["requirements"] == []
        page.open("about:blank")
        print("Empty startup and first project OK", flush=True)

    demo = root / "populated"
    with instance(demo) as url:
        board = sample_board(demo)
        repo = make_repo(demo / "Demo Project")
        page.open(url)
        run("overview")
        capture("v2-overview")
        run("drawer")
        capture("v2-req-drawer")
        run("handoff", board.config["repoPath"], repo)
        other = Board(demo, project="demo-project")
        assert other.config["ownerAuthors"] == ["Developer", "其他署名"]
        page.open("about:blank")
        page.open(url)
        run("afterReload")
        other.sync_sessions([dict(agent="Codex", sessionId="doc-id", sessionTitle="文档整理", branch="feat/demo")])
        other.create_requirement(dict(title="外部新需求"))
        run("concurrentEdit")
        assert other.read()["requirements"][0]["note"] == "文档中心的备注"
        assert other.read()["requirements"][0]["branch"] == "feat/demo"
        assert board.read()["requirements"][0]["sessionId"] == "review-03"
        assert board.read()["requirements"][0]["note"] != "文档中心的备注"
        run("remove")
        assert other.path.is_file()
        run("reservedId", repo)
        assert other.read()["requirements"][0]["sessionId"] == "doc-id"
        settings = load_config(demo)
        settings["projects"].append(dict(other.config, id="external", name="外部项目"))
        write_json(demo / "config.json", settings)
        run("external")
        remove_project(demo, "external")
        run("finish")
        page.open("about:blank")
        print("Populated board, sessions and project isolation OK", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshots", type=Path)
    screenshots = parser.parse_args().screenshots
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-") as directory:
        root = Path(directory)
        with edge(root / "profile") as page:
            print(page.call("Browser.getVersion")["product"], "1140 x 840", flush=True)
            exercise(page, root, screenshots)


if __name__ == "__main__":
    main()

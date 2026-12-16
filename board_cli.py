"""Release Board maintenance CLI. Defaults to AI edits with user locks enforced."""
import argparse
import json
import sys
from pathlib import Path

from scanner import ScanError
from state_store import (Board, Busy, Locked, NO_PROJECTS, PRIORITY, REQ_FIELDS, REQ_STATUS, STATUS, SYNC_DEFAULTS,
                         add_project, default_data_root, find_requirement, load_config, project_list, remove_project,
                         render, render_weekly_report, safe, view)


def parser():
    app = argparse.ArgumentParser(description="Release Board · 发布看板")
    commands = app.add_subparsers(dest="action", required=True)
    sync = commands.add_parser("sync", help="更新 Git 与 Azure 快照")
    sync.add_argument("--no-fetch", action="store_true", help="只读取已有 Git 引用")
    sync.add_argument("--no-azure", action="store_true", help="使用 Azure 缓存")
    cloud = commands.add_parser("sync-cloud", help="与自托管服务同步已启用的项目")
    cloud.add_argument("--all", action="store_true", help="同步全部已启用的项目")
    commands.add_parser("sync-remote-projects", help="查看远端项目")
    commands.add_parser("status", help="只读查看上次快照")
    branch = commands.add_parser("upsert-branch", help="编辑分支标注")
    branch.add_argument("key", metavar="branch")
    branch.add_argument("--summary")
    branch.add_argument("--status", choices=STATUS)
    prod = commands.add_parser("note-prod", help="编辑待上正式条目")
    prod.add_argument("key", metavar="item_key")
    prod.add_argument("--checked", choices=["true", "false"])
    add = commands.add_parser("req-add", help="记一条需求")
    add.add_argument("title")
    update = commands.add_parser("req-update", help="更新需求进度、会话或分支")
    update.add_argument("req_id")
    update.add_argument("--title")
    for command in (add, update):
        command.add_argument("--requester")
        command.add_argument("--desc", dest="description")
        command.add_argument("--status", choices=REQ_STATUS)
        command.add_argument("--priority", choices=PRIORITY)
        command.add_argument("--agent")
        command.add_argument("--session-title", dest="sessionTitle")
        command.add_argument("--session-id", dest="sessionId")
        command.add_argument("--branch")
    listing = commands.add_parser("req-list", help="查看需求及分支进度")
    listing.add_argument("--status", choices=REQ_STATUS)
    delete = commands.add_parser("req-delete", help="删除指定需求")
    delete.add_argument("req_id")
    for command in (branch, prod, add, update):
        command.add_argument("--note")
        command.add_argument("--by", choices=["ai", "user"], default="ai")
    for command in (branch, prod, update):
        command.add_argument("--force", action="store_true", help="明确覆盖已锁字段，保留原锁")
    sessions = commands.add_parser("sessions-sync", help="合并最近会话 JSON 数组，默认从标准输入读取")
    sessions.add_argument("--file", type=Path)
    sessions.add_argument("--device-name")
    sessions.add_argument("--environment-id")
    weekly = commands.add_parser("weekly-report", help="导出近期进度周报")
    weekly.add_argument("--days", type=int, default=7)
    for command in (app, *commands.choices.values()):
        command.add_argument("--project", default=argparse.SUPPRESS, help="项目 ID，省略时使用默认项目")
        command.add_argument("--cwd", default=argparse.SUPPRESS, help="按仓库目录或工作树匹配项目")
    commands.add_parser("projects", help="查看已配置的项目")
    register = commands.add_parser("project-add", help="从本机 Git 仓库添加项目")
    register.add_argument("repoPath")
    register.add_argument("--id")
    register.add_argument("--name")
    register.add_argument("--qa-branch", dest="qaBranch")
    register.add_argument("--main-branch", dest="mainBranch")
    register.add_argument("--sync-enabled", action="store_true", default=argparse.SUPPRESS)
    commands.add_parser("project-remove", help="移除项目配置并保留历史").add_argument("id")
    for command in (app, *commands.choices.values()):
        command.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS, help="指定看板配置与项目数据目录")
    for command in commands.choices.values():
        command.add_argument("--json", action="store_true")
    return app


def main(argv=None, board=None):
    args = parser().parse_args(argv)
    try:
        directory = vars(args).pop("data_dir", None)
        root = board.root if board else (directory.expanduser().resolve() if directory else default_data_root())
        project, cwd = getattr(args, "project", None), getattr(args, "cwd", None)
        if args.action in ("sync-cloud", "sync-remote-projects"):
            from sync_engine import list_remote_projects, sync_all, sync_project

            settings = board.settings if board else load_config(root)
            if args.action == "sync-remote-projects":
                result = list_remote_projects(settings.get("sync", SYNC_DEFAULTS))
            elif args.all:
                if project is not None or cwd is not None:
                    raise ValueError("--all 不能与单个项目选择一起使用。")
                result = sync_all(root, settings)
            else:
                store = board if board and project is None and cwd is None else Board(
                    root, settings, project=project, repo_path=cwd)
                result = sync_project(store)
            print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
            return 0 if result["ok"] else 1
        if args.action in ("projects", "project-add", "project-remove"):
            if project is not None or cwd is not None:
                raise ValueError("项目管理命令不接受 --project 或 --cwd。")
        elif board and project is None and cwd is None:
            store = board
        else:
            store = Board(root, board.settings if board else None, project=project, repo_path=cwd)
        if args.action == "projects":
            result = project_list(board.settings if board else load_config(root))
        elif args.action == "project-add":
            result = add_project(root, {k: v for k, v in vars(args).items()
                                        if k not in ("action", "json") and v is not None})
        elif args.action == "project-remove":
            result = remove_project(root, args.id)
        elif args.action == "sessions-sync":
            data = args.file.read_text(encoding="utf-8-sig") if args.file else sys.stdin.read().lstrip("\ufeff")
            result = store.sync_sessions(json.loads(data), device_name=args.device_name,
                                         environment_id=args.environment_id)["recentSessions"]
        elif args.action == "weekly-report":
            result = render_weekly_report(view(store.read()), args.days)
        elif args.action == "sync":
            result = store.sync(fetch=not args.no_fetch, include_azure=not args.no_azure)
        elif args.action == "status":
            result = view(store.read())
        elif args.action == "req-list":
            result = [r for r in view(store.read())["requirements"]
                      if not args.status or r["status"] == args.status]
        elif args.action == "req-delete":
            store.delete_requirement(args.req_id)
            result = {"id": args.req_id, "deleted": True}
        elif args.action in ("req-add", "req-update"):
            fields = {k: v for k, v in vars(args).items() if k in REQ_FIELDS and v is not None}
            if args.action == "req-add":
                result = store.create_requirement(fields, by=args.by)["requirements"][-1]
            else:
                updated = store.update_requirement(args.req_id, fields, by=args.by, force=args.force)
                result = find_requirement(updated, args.req_id)
        else:
            group = "branches" if args.action == "upsert-branch" else "prodItems"
            changes = {k: v for k, v in vars(args).items()
                       if k in ("summary", "note", "status", "checked") and v is not None}
            if "checked" in changes:
                changes["checked"] = changes["checked"] == "true"
            result = store.annotate(group, args.key, changes, by=args.by, force=args.force)
    except (OSError, ValueError, Busy, Locked, ScanError) as exc:
        msg = safe(str(exc))
        print(json.dumps({"error": msg}, ensure_ascii=False) if args.json else msg, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif args.action == "projects":
        if not result["projects"]:
            print(NO_PROJECTS)
        for entry in result["projects"]:
            marker = "（默认）" if entry["id"] == result["defaultProjectId"] else ""
            print(f"{entry['id']}{marker} · {safe(entry['name'])} · {safe(entry['repoPath'])}")
    elif args.action == "project-add":
        print("已添加项目 " + result["id"])
    elif args.action == "project-remove":
        print("已移除项目配置，历史已保留 · " + result["id"])
    elif args.action == "sessions-sync":
        print(f"最近会话共 {len(result)} 条")
    elif args.action == "weekly-report":
        print(result, end="")
    elif args.action == "req-delete":
        print("已删除 " + result["id"])
    elif args.action.startswith("req-"):
        for req in result if args.action == "req-list" else [result]:
            progress = (req["branchStatus"] or {}).get("label", "")
            parts = [req["id"], REQ_STATUS[req["status"]], PRIORITY[req["priority"]], req["title"],
                     req["requester"], req["agent"], req["sessionTitle"], req["branch"], progress, req["note"]]
            print(" · ".join(safe(value) for value in parts if value))
        if not result:
            print("暂无符合条件的需求")
    elif args.action == "status":
        print(render(result, markdown=True).strip())
        print("正式条目 key · " + "、".join(p["key"] for p in result["prodItems"]))
    elif args.action == "sync":
        mine = result["myUnmergedBranches"]
        active = sum(b["status"] != "archived" for b in mine)
        count = result.get("prodRawCount")
        pending = f"待上正式 {len(result['prodItems'])} 项（{count} 条提交）" if count is not None else "待上正式差异未知"
        previews = f" · Preview {len(result['azure']['previews'])} 台" if result.get("azureEnabled") and "azure" in result else ""
        print(f"我的分支 {active} 条待处理 / 共 {len(mine)} 条 · 团队 {len(result['teamUnmergedBranches'])} 条"
              f" · {pending}{previews}")
        for warning in result.get("warnings", []):
            print("提醒 · " + safe(warning))
        print("待补摘要 · " + ("、".join(map(safe, result["needsSummary"])) or "无"))
    else:
        print(f"已保存 {args.key} · {args.by}")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())

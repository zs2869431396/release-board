"""Shared, atomic state for the local server and maintenance CLI."""
import json
import os
import re
import socket
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

import scanner
from scanner import safe

APP_VERSION = "3.0.1"
ROOT = Path(__file__).resolve().parent


def default_data_root() -> Path:
    """Resolve the current process setting without creating files on startup."""
    directory = os.environ.get("RELEASE_BOARD_DATA_DIR", "").strip()
    return Path(directory).expanduser().resolve() if directory else ROOT


DATA_ROOT = default_data_root()
NO_PROJECTS = '尚未配置项目。请在 Release Board 中添加本地 Git 仓库，或运行 python board_cli.py project-add "仓库路径"。'
STATUS = {"active": "主力待合", "hold": "待定观察", "archived": "已废弃/归档"}
POWER = {"VM running": "开机", "VM deallocated": "已关机", "VM stopped": "已关机"}
LISTS = ("myUnmergedBranches", "teamUnmergedBranches")
REQ_STATUS = {"todo": "未开工", "doing": "开发中", "testing": "已给测试",
              "done": "已上线", "paused": "暂缓/取消"}
PRIORITY = {"high": "紧急", "normal": "普通", "low": "低"}
REQ_FIELDS = {"title": 200, "requester": 100, "description": 4000, "status": 16, "priority": 16,
              "agent": 100, "sessionTitle": 200, "sessionId": 1024, "branch": 512, "note": 4000}
MILESTONES = {"doing": "startedAt", "testing": "testingAt", "done": "doneAt"}
SESSION_FIELDS = ("agent", "sessionTitle", "sessionId")
DOC_FIELDS = ("obsidianMemoPath", "obsidianRequirementsPath")
SYNC_DEFAULTS = dict(enabled=False, serverUrl="", username="", token="", deviceId="", deviceName="", timeoutSeconds=10)
SHARED_SESSION_LIMIT = 60


class Busy(Exception):
    pass


class Locked(Exception):
    pass


@contextmanager
def exclusive(path, *, wait=True):
    """A one-byte OS lock also covers edits from a separate Python process."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            # LK_LOCK sleeps a full second per collision, even for tiny SSE transactions.
            deadline = time.monotonic() + 10
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if not wait or time.monotonic() >= deadline:
                        raise Busy("已有同步或保存任务正在进行。") from exc
                    time.sleep(.01)
        else:
            import fcntl
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                raise Busy("已有同步或保存任务正在进行。") from exc
        # Closing the file releases its lock, including on exceptional exits.
        yield


def atomic_write(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".release-", suffix=".tmp",
                                     mode="w", encoding="utf-8", newline="\n", delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            name.unlink(missing_ok=True)
            raise
    try:
        for attempt in range(5):
            try:
                os.replace(name, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(.05)
    finally:
        name.unlink(missing_ok=True)


def write_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def normalize_server_url(value):
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\ud800-\udfff]", value):
        raise ValueError("服务器地址无效。")
    value = value.strip()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    try:
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or "?" in value or "#" in value or url.port == 0 or re.search(r"[\s\\]", value)
                or url.netloc.endswith(":") or "%" in url.netloc):
            raise ValueError
    except ValueError:
        raise ValueError("请输入不含凭据、查询参数和片段的服务器地址。") from None
    if url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("请使用 HTTPS 服务器地址。")
    return url._replace(netloc=url.netloc.lower(), path=url.path.rstrip("/")).geturl()


def default_server_url():
    """Personal builds may supply a public endpoint next to the application, never in user data."""
    try:
        defaults = json.loads((ROOT / "defaults.json").read_text(encoding="utf-8-sig"))
        return normalize_server_url(defaults.get("defaultServerUrl", "")) if isinstance(defaults, dict) else ""
    except (OSError, ValueError, RecursionError):
        return ""


def normalize_sync(options):
    if not isinstance(options, dict) or options.keys() - SYNC_DEFAULTS.keys():
        raise ValueError("同步配置字段无效。")
    sync = {**SYNC_DEFAULTS, **options}
    if type(sync["enabled"]) is not bool or type(sync["timeoutSeconds"]) is not int or sync["timeoutSeconds"] < 1:
        raise ValueError("enabled 必须为布尔值，timeoutSeconds 必须为正整数。")
    for key in ("username", "token", "deviceId", "deviceName"):
        value = sync[key]
        if not isinstance(value, str) or re.search(r"[\x00-\x1f\ud800-\udfff]", value):
            raise ValueError("同步设置需要有效文本。")
        sync[key] = value.strip()
    sync["serverUrl"] = normalize_server_url(sync["serverUrl"])
    return sync


def public_sync(settings, project=None, state=None):
    sync = {**SYNC_DEFAULTS, **settings.get("sync", {})}
    token = sync.pop("token")
    return dict(sync, deviceName=sync["deviceName"] or socket.gethostname(), defaultServerUrl=default_server_url(),
                authenticated=bool(sync["enabled"] and token and sync["username"]),
                expired=bool(sync["username"] and not token),
                projectSyncEnabled=bool(project and project["syncEnabled"]),
                lastSyncedAt=(state or {}).get("lastSyncedAt"), lastSyncError=(state or {}).get("lastSyncError"))


def save_config(root, settings):
    normalized = normalize_config(settings)
    if "sync" in settings:
        if not normalized["sync"]["deviceId"]:
            normalized["sync"]["deviceId"] = str(uuid.uuid4())
    else:
        # Keep the original first-run file format until sync settings are saved.
        normalized.pop("sync")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    write_json(root / "config.json", normalized)
    return normalized


def validate_project_id(key):
    if not isinstance(key, str) or not re.fullmatch("[a-z0-9-]+", key) or PureWindowsPath(key).is_reserved():
        raise ValueError("项目 ID 无效。")
    return key


def validate_fingerprint(value):
    if not isinstance(value, str) or (value and not re.fullmatch("[0-9a-fA-F]{64}", value)):
        raise ValueError("仓库指纹无效。")
    return value.lower()


def normalize_config(config):
    if not isinstance(config, dict):
        raise ValueError("项目配置必须是 JSON 对象。")
    if "projects" not in config and "repoPath" in config:
        # Accept a single repository in memory without importing unrelated snapshots.
        project = {k: v for k, v in config.items() if k not in ("port", "staleDays", "defaultProjectId", "sync")}
        name = Path(str(project["repoPath"])).name
        project.setdefault("id", scanner.project_id(name))
        project.setdefault("name", name or project["id"])
        project.setdefault("qaBranch", "origin/qa")
        project.setdefault("mainBranch", "origin/main")
        config = dict(port=config.get("port", 18420), defaultProjectId=project["id"],
                      staleDays=config.get("staleDays", 7), projects=[project], sync=config.get("sync", {}))
    settings = {"port": 18420, "staleDays": 7, "defaultProjectId": None, **config}
    settings["sync"] = normalize_sync(config.get("sync", {}))
    if type(settings["port"]) is not int or not 1 <= settings["port"] <= 65535:
        raise ValueError("port 必须是 1 到 65535 之间的整数。")
    if not isinstance(settings.get("projects"), list) or not all(isinstance(p, dict) for p in settings["projects"]):
        raise ValueError("projects 必须为项目数组。")
    if type(settings["staleDays"]) is not int or not 0 <= settings["staleDays"] <= 999999999:
        raise ValueError("staleDays 必须为非负整数。")
    ids, paths, docs = set(), set(), set()
    settings["projects"] = [{"syncEnabled": False, **p} for p in settings["projects"]]
    for item in settings["projects"]:
        key = validate_project_id(item.get("id"))
        if key in ids:
            raise ValueError("项目 ID 无效或已被使用。")
        ids.add(key)
        if "repoFingerprint" in item:
            item["repoFingerprint"] = validate_fingerprint(item["repoFingerprint"])
        if type(item["syncEnabled"]) is not bool:
            raise ValueError("syncEnabled 必须为布尔值。")
        for field in ("name", "repoPath", "qaBranch", "mainBranch"):
            value = item.get(field)
            if field == "repoPath" and value == "":
                continue
            if not isinstance(value, str) or not value.strip() or re.search(r"[\x00-\x1f\ud800-\udfff]", value):
                raise ValueError(f"项目 {field} 无效。")
            if field.endswith("Branch") and (value.startswith("-") or re.search(r"[\s~^:?*\[\\]|\.\.", value)):
                raise ValueError("分支名无效。")
        for field in ("ownerAuthors", "alwaysMineBranches", "temporaryBranchPrefixes"):
            values = item.get(field, [])
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise ValueError(f"{field} 必须是文本列表。")
        if item.get("cutoffDate") is not None and not isinstance(item["cutoffDate"], str):
            raise ValueError("cutoffDate 必须为日期文本。")
        if item.get("azure") is not None and not isinstance(item["azure"], dict):
            raise ValueError("azure 必须为对象或 null。")
        if item["repoPath"]:
            path = Path(item["repoPath"]).resolve()
            if path in paths:
                raise ValueError("仓库已经配置。")
            paths.add(path)
        for field in DOC_FIELDS:
            if item.get(field) is None:
                continue
            if not isinstance(item[field], str):
                raise ValueError("Obsidian 路径必须为文本或 null。")
            doc = Path(item[field]).resolve()
            if doc.suffix.lower() != ".md" or doc in docs:
                raise ValueError("每份 Obsidian 输出必须使用独立的 Markdown 路径。")
            docs.add(doc)
    if not ids:
        settings["defaultProjectId"] = None
    elif settings["defaultProjectId"] not in ids:
        raise ValueError("默认项目未配置。")
    return settings


def load_config(root=None):
    root = default_data_root() if root is None else Path(root)
    try:
        config = json.loads((root / "config.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return dict(port=18420, staleDays=7, defaultProjectId=None, projects=[])
    return normalize_config(config)


def matching_projects(settings, path, *, by_origin=False):
    root, common = scanner.repository(path)
    matches = []
    for item in settings["projects"]:
        if not item["repoPath"]:
            continue
        configured = Path(item["repoPath"]).resolve()
        if configured == root:
            matches.append(item)
            continue
        try:
            _, other = scanner.repository(configured)
        except ValueError:
            # Offline checkouts must not prevent resolution of unrelated projects.
            continue
        if common == other:
            matches.append(item)
    if not matches and by_origin and (fingerprint := scanner.repo_fingerprint(root)):
        matches = [item for item in settings["projects"]
                   if (item.get("repoFingerprint") or scanner.repo_fingerprint(item["repoPath"])) == fingerprint]
    return matches


def resolve_project(settings, project=None, repo_path=None):
    if not settings["projects"]:
        raise ValueError(NO_PROJECTS)
    if repo_path is not None:
        matches = matching_projects(settings, repo_path, by_origin=True)
        if len(matches) != 1 or (project is not None and matches[0]["id"] != project):
            raise ValueError("仓库未匹配到唯一项目，或与指定项目不一致。")
        return matches[0]
    key = settings["defaultProjectId"] if project is None else project
    for item in settings["projects"]:
        if item["id"] == key:
            return item
    raise ValueError("找不到指定项目。")


def public_project(item):
    # Azure resource details and Obsidian destinations stay in the local config.
    fields = ("id", "name", "repoPath", "qaBranch", "mainBranch", "syncEnabled")
    return dict({k: item[k] for k in fields}, ownerAuthors=item.get("ownerAuthors", []),
                repoFingerprint=item.get("repoFingerprint", ""))


def project_list(settings):
    if not settings["projects"]:
        return dict(defaultProjectId=None, projects=[])
    return dict(defaultProjectId=settings["defaultProjectId"], staleDays=settings["staleDays"],
                projects=[public_project(p) for p in settings["projects"]])


def add_project(root, options):
    if not isinstance(options, dict) or "repoPath" not in options:
        raise ValueError("请提供仓库路径。")
    if options["repoPath"] == "":
        key = validate_project_id(options.get("id"))
        item = dict(id=key, name=key, repoPath="", repoFingerprint="", qaBranch="origin/qa", mainBranch="origin/main")
    else:
        item = scanner.detect_project(options["repoPath"])
    item["syncEnabled"] = False
    if options.keys() - item.keys() or any(options.get(k) for k in (*DOC_FIELDS, "azure")):
        raise ValueError("请在本地配置文件中设置 Obsidian 路径和 Azure 信息。")
    if "repoFingerprint" in options and item["repoPath"] and options["repoFingerprint"] != item["repoFingerprint"]:
        raise ValueError("仓库指纹与本机不符。")
    item.update({k: v for k, v in options.items() if k != "repoPath"})
    root = Path(root)
    with exclusive(root / ".config.lock"):
        settings = load_config(root)
        if item["repoPath"] and matching_projects(settings, item["repoPath"]):
            raise ValueError("该仓库或其工作树已配置项目。")
        if not settings["projects"]:
            settings["defaultProjectId"] = item["id"]
        settings["projects"].append(item)
        normalize_config(settings)
        if (root / "data" / item["id"] / "state.json").exists():
            raise ValueError("此 ID 已有保留数据，请选用其他 ID。")
        save_config(root, settings)
    return item


def update_project(root, options, *, expected=None):
    """Validate and scan the proposed checkout before committing a change to an existing ID."""
    key = validate_project_id(options.get("id"))
    changes = {k: v for k, v in options.items() if k != "id"}
    if not changes or changes.keys() - {"name", "repoPath", "qaBranch", "mainBranch", "ownerAuthors", "syncEnabled"}:
        raise ValueError("项目设置字段无效。")
    root = Path(root)
    before = load_config(root)
    settings = normalize_config(before)
    item = resolve_project(settings, key)
    if expected is not None and item != expected:
        raise Busy("项目设置已更改。")
    if "repoPath" in changes:
        detected = scanner.detect_project(changes["repoPath"])
        if expected and expected.get("repoFingerprint") and expected["repoFingerprint"] != detected["repoFingerprint"]:
            raise Busy("仓库已更改。")
        changes["repoPath"] = detected["repoPath"]
        changes["repoFingerprint"] = detected["repoFingerprint"]
        if item["repoPath"] != changes["repoPath"]:
            if any(p["id"] != key for p in matching_projects(settings, changes["repoPath"])):
                raise ValueError("该仓库或其工作树已配置项目。")
            for field in ("qaBranch", "mainBranch", "ownerAuthors"):
                changes.setdefault(field, detected[field])
    item.update(changes)
    board = Board(root, settings, project=key)
    with exclusive(board.sync_lock, wait=False):
        result = board._scan(fetch=False, include_azure=False) if item["repoPath"] else None
        with exclusive(root / ".config.lock"):
            if load_config(root) != before:
                raise Busy("项目设置已更改，请重新打开编辑窗口。")
            board.settings = save_config(root, board.settings)
            board.config = resolve_project(board.settings, key)
        if result:
            board._save_scan(*result)
    return board


def auto_bind_projects(root):
    """Return freshly scanned boards. Callers publish them through the usual opt-in path."""
    settings = load_config(root)
    pending = [p for p in settings["projects"] if not p["repoPath"]]
    if not pending:
        return []
    candidates = scanner.discover_t3_projects()

    def normalized(name):
        return re.sub(r"[-_\s]", "", name.casefold())

    bound = []
    # Reserve exact origins before considering legacy names. Never guess between clones.
    for project in sorted(pending, key=lambda p: not p.get("repoFingerprint")):
        fingerprint = project.get("repoFingerprint")
        if fingerprint:
            matches = [c for c in candidates if c["repoFingerprint"] == fingerprint]
        else:
            name = normalized(project["name"])
            if not name:
                continue
            matches = [c for c in candidates if normalized(c["name"]) == name]
            if not matches:
                matches = [c for c in candidates if (other := normalized(c["name"]))
                           and (other.startswith(name) or name.startswith(other))]
        if len(matches) != 1:
            continue
        try:
            board = update_project(root, dict(id=project["id"], repoPath=matches[0]["repoPath"]),
                                   expected=project)
            bound.append(board)
        except (ValueError, Busy, scanner.ScanError, OSError):
            continue
    return bound


def remove_project(root, project):
    root = Path(root)
    with exclusive(root / ".config.lock"):
        settings = load_config(root)
        item = resolve_project(settings, project)
        if item["id"] == settings["defaultProjectId"]:
            raise ValueError("请先在配置中更换默认项目。")
        # Unregister only. An old client must never write to another repo under this ID.
        settings["projects"].remove(item)
        save_config(root, settings)
    return dict(id=project, deleted=True)


def default_entry(group):
    values = ({"summary": "", "status": "hold", "note": ""} if group == "branches"
              else {"checked": False, "note": ""})
    return dict(values, updatedAt=None, updatedBy=None, userLockedFields=[])


def all_branches(facts):
    return [b for name in LISTS for b in facts.get(name, [])]


def retain_release_notes(previous, current, notes):
    """Keep a note on the same lead commit if a release group is split or renamed."""
    by_sha = {row["sha"]: notes[row["key"]] for row in previous.get("prodItems", [])
              if row.get("sha") and row["key"] in notes}
    for row in current.get("prodItems", []):
        entry = by_sha.get(row.get("sha"))
        if row["key"] in notes or not entry or not entry.get("note"):
            continue
        # Keep the old entry intact. A new group needs its own release confirmation.
        locks = ["note"] if "note" in entry.get("userLockedFields", []) else []
        notes[row["key"]] = dict(entry, checked=False, userLockedFields=locks)


def branch_key(facts, key, annotations=()):
    branches = all_branches(facts)
    if any(b["key"] == key for b in branches):
        return key
    for branch in branches:
        if key in branch.get("refs", []):
            return branch["key"]
    for candidate in (b["key"] for b in branches):
        if scanner.local_name(candidate) == scanner.local_name(key):
            return candidate
    return next((ref for ref in annotations if scanner.local_name(ref) == scanner.local_name(key)), key)


def apply_edit(entry, changes, by, force=False):
    if by not in ("ai", "user"):
        raise ValueError("编辑来源无效。")
    locked = set(entry["userLockedFields"])
    conflict = locked & changes.keys()
    if type(force) is not bool:
        raise ValueError("force 必须为布尔值。")
    if by == "ai" and not force and conflict:
        raise Locked("用户已锁定 " + "、".join(sorted(conflict)) + "，未写入任何字段。")
    if by == "user":
        locked.update(changes)
    # A later edit to another field must not advance this field's clock.
    clocks = entry.setdefault("fieldUpdatedAt", {})
    authors = entry.setdefault("fieldUpdatedBy", {})
    if entry.get("updatedAt") and not clocks:
        for key in (REQ_FIELDS.keys() if "id" in entry else {"summary", "status", "note", "checked"}) & entry.keys():
            clocks[key] = entry["updatedAt"]
            authors[key] = "user" if key in locked else entry.get("updatedBy")
    now = scanner.now()
    for key in changes:
        clocks[key] = now
        authors[key] = "user" if force and key in locked else by
    entry.update(changes, updatedBy=by, updatedAt=now, userLockedFields=sorted(locked))


def session_key(row):
    if row.get("deviceId"):
        return "device", row["deviceId"], row.get("sessionId") or row.get("sessionTitle")
    return (row["sessionId"],) if row.get("sessionId") else (row.get("agent"), row.get("sessionTitle"))


def link_session(entry, device=None):
    history = entry.setdefault("sessions", [])
    if not any(entry.get(k) for k in SESSION_FIELDS):
        return
    session = {k: entry.get(k, "") for k in (*SESSION_FIELDS, "branch")}
    if device:
        session.update(device)
    session["updatedAt"] = entry.get("updatedAt") or entry.get("createdAt") or scanner.now()
    for previous in history:
        if session_key(previous) == session_key(session):
            previous.update(session)
            return
    history.append(dict(session, linkedAt=session["updatedAt"]))


def timestamp(value):
    try:
        return datetime.fromisoformat(value).astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def merge_sessions(previous, sessions, *, device=None, limit=40):
    if not isinstance(sessions, list):
        raise ValueError("sessions 必须为会话数组。")
    fields = (*SESSION_FIELDS, "branch", "status", "deviceName", "deviceId", "environmentId")
    existing = {session_key(row): row for row in previous}
    updates = {}
    now = scanner.now()
    for row in sessions:
        if not isinstance(row, dict) or row.keys() - {*fields, "updatedAt"}:
            raise ValueError("会话字段无效。")
        values = dict(device or {})
        for key in fields:
            if key not in row:
                continue
            value = row[key]
            if (not isinstance(value, str) or len(value) > (100 if key == "status" else REQ_FIELDS.get(key, 256))
                    or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value)):
                raise ValueError("会话文本无效或过长。")
            values[key] = safe(value)
        session = {**dict.fromkeys((*SESSION_FIELDS, "branch", "status"), ""), **values}
        if not session["sessionId"] and not session["sessionTitle"]:
            raise ValueError("请提供会话 ID 或标题。")
        updated = row.get("updatedAt", now)
        when = timestamp(updated)
        if when is None:
            raise ValueError("会话 updatedAt 需要 ISO 8601 时间。")
        key = session_key(session)
        old = updates.get(key, existing.get(key))
        if old is None or when >= timestamp(old["updatedAt"]):
            updates[key] = dict(old or session, **values, updatedAt=when.isoformat())
    # New imports win ties with previous batches. Preserve the supplied order within a batch.
    merged = [*updates.values(), *(row for key, row in existing.items() if key not in updates)]
    return sorted(merged, key=lambda s: timestamp(s["updatedAt"]), reverse=True)[:limit]


def merge_scanned_sessions(state, scanned, device):
    # Running children disappear from the next scan when they finish. Remember only
    # live IDs from the automatic source so manual imports and other devices survive.
    live = set(state.get("liveT3Sessions", []))
    local, other = [], []
    for row in state["recentSessions"]:
        if row.get("deviceId") and row["deviceId"] != device["deviceId"]:
            other.append(row)
        elif row.get("status") != "进行中" or row.get("sessionId") not in live:
            local.append({**device, **row})
    state["liveT3Sessions"] = [r["sessionId"] for r in scanned if r["status"] == "进行中"]
    local = merge_sessions(local, scanned, device=device, limit=40)
    state["recentSessions"] = sorted(local + other, key=lambda r: timestamp(r["updatedAt"]),
                                     reverse=True)[:SHARED_SESSION_LIMIT]


def edit_requirement(state, entry, changes, by, force=False, device=None):
    if not changes or changes.keys() - REQ_FIELDS.keys():
        raise ValueError("请指定可编辑的需求字段。")
    fields = {}
    for key, value in changes.items():
        if (not isinstance(value, str) or len(value) > REQ_FIELDS[key]
                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value)):
            raise ValueError(f"{key} 需要有效文本，最多 {REQ_FIELDS[key]} 个字符。")
        if key in ("description", "note"):
            value = value.replace("\r\n", "\n").replace("\r", "\n")
        else:
            value = value.strip()
            if len(value.splitlines()) > 1:
                raise ValueError("只有需求说明和进度备注支持多行。")
        if key == "branch" and value:
            if any(c.isspace() for c in value):
                raise ValueError("分支名不能含空格。")
            value = branch_key(state["facts"], value)
        fields[key] = value
    if not fields.get("title", entry["title"]):
        raise ValueError("请填写需求标题。")
    if fields.get("status", entry["status"]) not in REQ_STATUS:
        raise ValueError("未知需求状态。")
    if fields.get("priority", entry["priority"]) not in PRIORITY:
        raise ValueError("未知需求优先级。")
    old_status = entry["status"]
    # An ID-less handoff must not relabel the previous agent's session. An
    # explicit ID, including for a rename, always takes priority over the pair.
    if entry["sessionId"] and "sessionId" not in fields and "agent" in fields:
        changed_agent = entry["agent"] and fields["agent"] != entry["agent"]
        changed_pair = "sessionTitle" in fields and fields["sessionTitle"] != entry["sessionTitle"]
        if changed_agent or changed_pair:
            fields["sessionId"] = ""
    apply_edit(entry, fields, by, force)
    if fields.keys() & {*SESSION_FIELDS, "branch"}:
        link_session(entry, device)
    milestone = MILESTONES.get(entry["status"])
    if old_status != entry["status"] and milestone and not entry[milestone]:
        entry[milestone] = entry["updatedAt"]


def append_requirement(state, changes, by, device=None):
    entry = dict.fromkeys(REQ_FIELDS, "")
    entry.update(id=f"REQ-{state['nextReqSeq']:03d}", status="todo", priority="normal",
                 startedAt=None, testingAt=None, doneAt=None, userLockedFields=[], sessions=[])
    edit_requirement(state, entry, changes, by, device=device)
    entry["createdAt"] = entry["updatedAt"]
    state["requirements"].append(entry)
    state["nextReqSeq"] += 1


def init_requirements(state):
    # An existing sequence survives deleting the last row. Never reuse a deleted ID.
    rows = state.setdefault("requirements", [])
    ids = {row["id"] for row in rows} | state.setdefault("deletedRequirements", {}).keys()
    floor = max((int(key[4:]) for key in ids if re.fullmatch(r"REQ-\d+", key)), default=0) + 1
    state["nextReqSeq"] = max(state.get("nextReqSeq", 1), floor)
    for row in rows:
        if "sessions" not in row:
            link_session(row)


def delete_requirement(state, req_id):
    state["requirements"].remove(find_requirement(state, req_id))
    state.setdefault("deletedRequirements", {})[req_id] = scanner.now()


def merged_status(req, facts, notes):
    """Derive progress from the snapshot. Never advance the user's status on sync."""
    key = req["branch"]
    bare = scanner.local_name(key)
    alternate = bare if key != bare else "origin/" + key
    merged = facts.get("mergedBranches", {})
    note = notes.get(key, notes.get(alternate, {}))
    oid = merged.get(key) or merged.get(alternate)
    known = bool(oid or note.get("mergedIntoQa"))
    # An old snapshot may only have an annotation. Look for the branch in PR
    # subjects and for exact titles, never a substring of an unrelated feature.
    titles = {req["title"], note.get("summary"), note.get("latestSubject")} - {"", None}
    pending = False
    for item in facts.get("prodItems", []):
        for commit in (item, *item.get("commits", [])):
            title = commit.get("subject") or commit.get("title", "")
            if oid:
                pending = oid == commit.get("sha")
            else:
                pending = (scanner.merge_source(title) == bare or commit.get("branch") in (key, alternate)
                           or known and title in titles)
            if pending:
                break
        if pending:
            break
    if not known and not pending:
        return dict(stage="unknown", label="分支进度待确认", suggestedStatus=None)
    verified = ("prodItems" in facts and facts.get("prodRawCount", 0) is not None
                and not facts.get("prod", {}).get("fallback")
                and not facts.get("azure", {}).get("prod", {}).get("cached"))
    if not pending and verified and (oid or not facts.get("prodItems")):
        return dict(stage="in_prod", label="代码已上正式",
                    suggestedStatus="done" if req["status"] in ("doing", "testing") else None)
    label = "代码已进测试（待发正式）" if pending and verified else "代码已进测试（上线待确认）"
    return dict(stage="in_qa", label=label, suggestedStatus="testing" if req["status"] == "doing" else None)


def empty_state():
    return {"versionToken": "0", "facts": {}, "annotations": {"branches": {}, "prodItems": {}}}


def view(state):
    facts = state["facts"]
    result = dict(facts, versionToken=state["versionToken"], recentSessions=state.get("recentSessions", []))
    result["entries"] = state["annotations"]["branches"]
    result["deviceSnapshots"] = state.get("deviceSnapshots", {})
    result["crossDeviceBranches"] = [
        dict(row, deviceId=key, deviceName=device["deviceName"], syncedAt=device["syncedAt"])
        for key, device in sorted(result["deviceSnapshots"].items()) for row in device["branches"]
    ]
    for field in ("projectId", "projectName", "staleDays", "azureEnabled"):
        if field in state:
            result[field] = state[field]
    for name in (*LISTS, "prodItems"):
        group = "prodItems" if name == "prodItems" else "branches"
        notes = state["annotations"][group]
        result[name] = [{**default_entry(group), **row, **notes.get(row["key"], {})}
                        for row in facts.get(name, [])]
    for name in LISTS:
        result[name].sort(key=lambda b: list(STATUS).index(b["status"]))
    result["needsSummary"] = [b["key"] for b in all_branches(result) if not b["summary"].strip()]
    result["requirements"] = []
    running = [p["slot"] for p in facts.get("azure", {}).get("previews", []) if p.get("powerState") == "VM running"]
    stale = []
    result["reminders"] = dict(runningPreviews=running, staleRequirements=stale)
    now = timestamp(scanner.now())
    branches = {b["key"]: b for b in all_branches(result)}
    for branch in branches.values():
        branch["linkedRequirements"] = []
    for row in state.get("requirements", []):
        req = dict(row, branchStatus=None)
        result["requirements"].append(req)
        updated = timestamp(req.get("updatedAt"))
        if (req["status"] in ("doing", "testing") and updated and now - updated >
                timedelta(days=state.get("staleDays", 7))):
            stale.append(dict(id=req["id"], title=safe(req["title"]), status=req["status"],
                              daysStale=(now - updated).days))
        if not row["branch"]:
            continue
        key = branch_key(result, row["branch"])
        branch = branches.get(key)
        if branch:
            branch["linkedRequirements"].append({k: row[k] for k in ("id", "title", "status")})
            slots = [p["slot"] for p in branch["matchedPreviews"]]
            label = "开发中 · 预览机 " + "、".join(slots) if slots else "分支开发中"
            req["branchStatus"] = dict(stage="unmerged", label=label, previewSlots=slots,
                                       sha=branch["sha"], suggestedStatus=None)
        else:
            req["branchStatus"] = merged_status(row, facts, state["annotations"]["branches"])
    return result


class Board:
    def __init__(self, root=None, config=None, *, project=None, repo_path=None):
        self.root = default_data_root() if root is None else Path(root).resolve()
        self.settings = load_config(self.root) if config is None else normalize_config(config)
        self.config = resolve_project(self.settings, project, repo_path)
        self.id = self.config["id"]
        directory = self.root / "data" / self.id
        if directory.resolve() != directory:
            raise ValueError("项目数据目录不能重定向到其他位置。")
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "state.json"
        self.state_lock = directory / ".state.lock"
        self.sync_lock = directory / ".sync.lock"
        self.memo, self.requirements_doc = (Path(self.config[k]) if self.config.get(k) else None for k in DOC_FIELDS)

    @property
    def sync_enabled(self):
        return self.settings["sync"]["enabled"] and self.config["syncEnabled"]

    def device(self):
        if self.settings["sync"]["deviceId"]:
            sync = self.settings["sync"]
            return dict(deviceId=sync["deviceId"], deviceName=sync["deviceName"] or socket.gethostname())
        return {}

    def _scan_device(self):
        # Give offline scans the same stable identity they will use after login.
        options = self.settings["sync"]
        if not options["deviceId"]:
            with exclusive(self.root / ".config.lock"):
                if (self.root / "config.json").is_file():
                    current = load_config(self.root)
                    if not current["sync"]["deviceId"]:
                        current = save_config(self.root, current)
                    options["deviceId"] = current["sync"]["deviceId"]
                else:
                    options["deviceId"] = str(uuid.uuid4())
        return self.device()

    def model(self, state=None):
        state = self.read() if state is None else state
        model = dict(view(state), mode="local", sync=public_sync(self.settings, self.config, state))
        model["repoAvailable"] = bool(self.config["repoPath"] and Path(self.config["repoPath"]).is_dir())
        model["crossDeviceBranches"] = [row for row in model["crossDeviceBranches"]
                                        if row["deviceId"] != model["sync"]["deviceId"]]
        return model

    def _initialize(self, state):
        if state.get("projectId", self.id) != self.id:
            raise ValueError("项目快照与所选项目不一致。")
        state.update(projectId=self.id, projectName=self.config["name"], staleDays=self.settings["staleDays"],
                     azureEnabled=bool(self.config.get("azure")))
        state.setdefault("recentSessions", [])
        init_requirements(state)

    def read(self):
        try:
            state = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            state = empty_state()
        self._initialize(state)
        return state

    def _save(self, state, *, synced=False):
        state["versionToken"] = str(max(time.time_ns(), int(state["versionToken"]) + 1))
        if synced:
            state["syncedVersionToken"] = state["versionToken"]
        model = self.model(state)
        documents = [(path, renderer(model, markdown=True)) for path, renderer in
                     ((self.memo, render), (self.requirements_doc, render_requirements)) if path]
        write_json(self.path, state)
        failed = []
        for path, text in documents:
            try:
                atomic_write(path, text)
            except OSError:
                failed.append(path.name)
        if failed:
            raise OSError("看板已保存，" + "、".join(failed) + " 写入失败。请检查文件权限并重试同步。")
        return model

    def save_synced_state(self, state, server_time, *, remote_version=None, synced=True):
        """Commit under the caller's state lock, using this checkout's display and export settings."""
        self._initialize(state)
        state.update(lastSyncedAt=server_time, lastSyncError=None, remoteVersionToken=remote_version)
        self._save(state, synced=synced)

    def record_sync_error(self, message):
        with exclusive(self.state_lock):
            state = self.read()
            if state.get("lastSyncError") != message:
                state["lastSyncError"] = message
                state["versionToken"] = str(max(time.time_ns(), int(state["versionToken"]) + 1))
                write_json(self.path, state)

    def refresh(self, *, fetch=True, include_azure=True):
        if not self.config["repoPath"]:
            return self.model()
        with exclusive(self.sync_lock, wait=False):
            return self._save_scan(*self._scan(fetch, include_azure))

    # The CLI and MCP expose the same local refresh as "sync".
    sync = refresh

    def _scan(self, fetch, include_azure):
        old = self.read()
        tracked = set(old["annotations"]["branches"])
        tracked.update(r["branch"] for r in old["requirements"] if r["branch"])
        with ThreadPoolExecutor(max_workers=1) as pool:
            sessions = pool.submit(scanner.scan_t3_sessions, self.config["repoPath"])
            facts = scanner.scan(self.config, old["facts"], tracked,
                                 fetch=fetch, include_azure=include_azure)
            scanned = sessions.result()
        return facts, scanned

    def _save_scan(self, facts, scanned):
        device = self._scan_device() if scanned else self.device()
        # Do not hold the writer lock over Git/Azure, or overwrite user edits
        # made while the scan was running.
        with exclusive(self.state_lock):
            state = self.read()
            notes = state["annotations"]["branches"]
            previous = {b["key"] for b in all_branches(state["facts"])}
            current = {b["key"] for b in all_branches(facts)}
            for branch in all_branches(facts):
                key = branch["key"]
                bare = scanner.local_name(key)
                aliases = set(branch["refs"]) | {"origin/" + bare, bare}
                for alias in sorted(aliases - current):
                    if alias in notes and key not in notes:
                        notes[key] = notes.pop(alias)
                if key in notes:
                    notes[key]["mergedIntoQa"] = False
            merged = facts.get("mergedBranches", previous)
            for key in (notes.keys() & (previous | set(merged))) - current:
                notes[key]["mergedIntoQa"] = key in merged
            retain_release_notes(state["facts"], facts, state["annotations"]["prodItems"])
            state["facts"] = facts
            if scanned or (device and state.get("liveT3Sessions")):
                merge_scanned_sessions(state, scanned, device)
            return self._save(state)

    def refresh_sessions(self):
        """Merge the local projection without fetching refs, scanning Git history or querying Azure."""
        if not self.config["repoPath"]:
            return self.model()
        with exclusive(self.sync_lock, wait=False):
            scanned = scanner.scan_t3_sessions(self.config["repoPath"])
            device = self._scan_device() if scanned else self.device()
            with exclusive(self.state_lock):
                state = self.read()
                if not scanned and not (device and state.get("liveT3Sessions")):
                    return self.model(state)
                previous = (state["recentSessions"], state.get("liveT3Sessions", []))
                merge_scanned_sessions(state, scanned, device)
                if previous == (state["recentSessions"], state["liveT3Sessions"]):
                    return self.model(state)
                state["sessionsScannedAt"] = scanner.now()
                return self._save(state)

    def sync_sessions(self, sessions, *, device_name=None, environment_id=None):
        with exclusive(self.state_lock):
            state = self.read()
            device = self.device()
            if device_name:
                device["deviceName"] = safe(device_name)
            if environment_id:
                device["environmentId"] = safe(environment_id)
            limit = SHARED_SESSION_LIMIT if self.sync_enabled or state.get("deviceSnapshots") else 40
            state["recentSessions"] = merge_sessions(state["recentSessions"], sessions, device=device, limit=limit)
            return self._save(state)

    def create_requirement(self, changes, *, by="ai"):
        with exclusive(self.state_lock):
            state = self.read()
            append_requirement(state, changes, by, self.device())
            return self._save(state)

    def update_requirement(self, req_id, changes, *, by="ai", force=False):
        with exclusive(self.state_lock):
            state = self.read()
            entry = find_requirement(state, req_id)
            edit_requirement(state, entry, changes, by, force, self.device())
            return self._save(state)

    def delete_requirement(self, req_id):
        with exclusive(self.state_lock):
            state = self.read()
            delete_requirement(state, req_id)
            return self._save(state)

    def annotate(self, group, key, changes, *, by="ai", force=False, existing=False):
        with exclusive(self.state_lock):
            state = self.read()
            annotate_entry(state, group, key, changes, by=by, force=force, existing=existing)
            return self._save(state)


def annotate_entry(state, group, key, changes, *, by="user", force=False, existing=False):
    if group not in ("branches", "prodItems") or by not in ("ai", "user"):
        raise ValueError("标注类型或编辑来源无效。")
    if not isinstance(key, str) or not key.strip() or len(key) > 512 or any(c.isspace() for c in key):
        raise ValueError("条目标识无效。")
    allowed = {"summary", "status", "note"} if group == "branches" else {"checked", "note"}
    if not changes or changes.keys() - allowed:
        raise ValueError("请指定可编辑的字段。")
    for field, value in changes.items():
        if field == "checked":
            if type(value) is not bool:
                raise ValueError("checked 必须为布尔值。")
        elif not isinstance(value, str) or len(value) > 2000 or "\x00" in value:
            raise ValueError("文本无效或超过 2000 个字符。")
        elif field == "status" and value not in STATUS:
            raise ValueError("未知分支状态。")
    facts = state["facts"]
    if group == "branches":
        key = branch_key(facts, key, state["annotations"]["branches"])
        rows = all_branches(facts)
    else:
        rows = facts.get("prodItems", [])
    if (existing or group == "prodItems") and not any(row["key"] == key for row in rows):
        raise ValueError("条目已不在当前清单中，请刷新。")
    entry = state["annotations"][group].setdefault(key, default_entry(group))
    apply_edit(entry, changes, by, force)


def find_requirement(state, req_id):
    for entry in state["requirements"]:
        if entry["id"] == req_id:
            return entry
    raise ValueError("找不到这条需求，请刷新清单。")


def render_weekly_report(model, days=7):
    if type(days) is not int or days < 1:
        raise ValueError("统计天数必须为正整数。")
    now = timestamp(scanner.now())
    lines = [safe(model.get("projectName") or "项目") + f" · 近 {days} 天进度周报"]
    for status in ("done", "testing", "doing", "todo"):
        group = [r for r in model["requirements"] if r["status"] == status]
        if status == "done":
            group = [r for r in group if (done := timestamp(r.get("doneAt"))) and 0 <= (now - done).days < days]
        label = "近期已上线" if status == "done" else REQ_STATUS[status]
        lines += ["", f"{label}（{len(group)}）"]
        for req in sorted(group, key=lambda r: r.get("doneAt" if status == "done" else "updatedAt") or "",
                          reverse=True):
            parts = (safe(req["id"]), safe(req["title"]), safe(req.get("note")))
            lines.append("- " + " · ".join(filter(None, parts)))
        if not group:
            lines.append("暂无")
    return "\n".join(lines) + "\n"


def render_requirements(model, *, markdown=False):
    def stamp(row, field):
        return safe(row[field]).replace("T", " ")[:16] or "—"

    def text(value):
        # Protect the whole field first, including secrets split over lines.
        clean = safe(value)
        if not markdown or clean == "（已隐藏敏感内容）":
            return clean
        return "  \n  ".join(safe(line) for line in value.splitlines() if line.strip())

    lines = ["# 个人需求文档" if markdown else "个人需求进度"]
    if markdown:
        lines += ["", "> 由发布看板自动生成。请在需求清单或命令行更新。"]
    for status in ("doing", "todo", "testing", "done", "paused"):
        group = [r for r in model["requirements"] if r["status"] == status]
        if not group and not markdown:
            continue
        heading = "已上线历史" if status == "done" else REQ_STATUS[status]
        lines += ["", ("## " if markdown else "") + f"{heading}（{len(group)}）"]
        if not group:
            lines.append("暂无")
        for req in sorted(group, key=lambda r: r["doneAt" if status == "done" else "updatedAt"] or "",
                          reverse=True):
            title = safe(req["id"]) + " · " + safe(req["title"])
            requester = safe(req["requester"])
            progress = safe(req["branchStatus"]["label"]) if req.get("branchStatus") else ""
            if not markdown:
                parts = [title, requester + "提" if requester else "", progress.removeprefix("开发中 · "),
                         safe(req["note"])]
                lines.append("- " + " · ".join(filter(None, parts)))
                continue
            session = " · ".join(filter(None, (safe(req[k]) for k in ("agent", "sessionTitle", "sessionId"))))
            branch = " · ".join(filter(None, (safe(req["branch"]), progress)))
            dates = " · ".join(label + " " + stamp(req, key) for key, label in (
                ("createdAt", "建单"), ("startedAt", "开工"), ("testingAt", "送测"),
                ("doneAt", "上线"), ("updatedAt", "更新")))
            lines += ["", "### " + title, "", f"- 提出人　{requester or '—'} · {PRIORITY[req['priority']]}",
                      "- 智能体与会话　" + (session or "—"), "- 关联分支　" + (branch or "—"),
                      "- " + dates, "- 需求说明与验收点　" + (text(req["description"]) or "—"),
                      "- 进度备注　" + (text(req["note"]) or "—")]
    if len(lines) == 1:
        lines.append("暂无需求")
    return "\n".join(lines) + "\n"


def render(model, *, markdown=False):
    def heading(text, level=2):
        return ("#" * level + " " if markdown else "") + text

    def code(value):
        text = safe(value).replace("`", "｀")
        return f"`{text}`" if markdown else text

    def version(item):
        return code((item.get("sha") or item.get("sourceSha") or "未知")[:9])

    def env(name):
        vm = azure.get(name, {})
        return version(vm) + ("（缓存）" if vm.get("cached") else "")

    azure = model.get("azure", {})
    prod = model.get("prod", {})
    items = model["prodItems"]
    mine = model["myUnmergedBranches"]
    pending = [b for b in mine if b["status"] != "archived"]
    count = model.get("prodRawCount")
    name = safe(model["projectName"])
    qa = safe(model.get("qa", {}).get("ref", "origin/qa"))
    main = safe(model.get("main", {}).get("ref", "origin/main"))
    has_azure = model.get("azureEnabled", True)
    environments = f"正式环境 {env('prod')} · 稳定 QA {env('qa')} · " if has_azure else ""
    lines = [heading(name + (" 分支与发布状态备忘录" if markdown else " 发布摘要"), 1),
             "", "核对时间 " + model.get("syncedAt", "尚未同步").replace("T", " ")[:19],
             f"- {environments}{qa} {version(model.get('qa', {}))} · {main} {version(model.get('main', {}))}",
             f"- 待合 QA {len(pending)} 条 · " + (f"待上正式 {len(items)} 项，共 {count} 条提交"
                                                if count is not None else "待上正式差异未知")]
    if markdown:
        lines += ["", "> 看板自动生成。请在桌面或 CLI 修改备注。"
                  + ("合并与部署前需复核远端引用及目标机标签。" if has_azure else "")]
    if prod.get("fallback"):
        lines.append("- 正式环境使用估算基准 " + version(prod))
    for warning in model.get("warnings", []):
        lines.append("- 提醒 · " + safe(warning))

    def branch_line(b):
        previews = "、".join("Preview " + p["slot"] + (f" 差 {p['lag']} 条" if p["lag"] else " 已同步")
                             for p in b["matchedPreviews"])
        info = [f"{code(b['key'])} {version(b)} (+{b['aheadCount']})",
                safe(b["summary"] or b["latestSubject"]), previews, safe(b["note"])]
        return " · ".join(part for part in info if part)

    lines += ["", heading("我的待合 QA 分支")]
    for b in mine if markdown else pending:
        lines.append(f"- 【{STATUS[b['status']]}】" + branch_line(b))
    if not pending:
        lines.append("- 暂无待处理分支")
    lines += ["", heading(f"待上正式 · {qa} 相对 " + ("Prod" if has_azure else main))]
    for owner, title in (("me", "我主导合入 QA"), ("team", "团队同期合入 QA")):
        group = [p for p in items if p["owner"] == owner]
        if group:
            lines += ["", heading(title, 3)]
        for p in group:
            refs = "、".join("#" + n for n in p["prs"]) or version(p)
            note = " · " + safe(p["note"]) if p["note"] else ""
            check = "[x]" if p["checked"] else "[ ]"
            lines.append(f"- {check} {safe(p['title'])}（{refs}，{p['count']} 条）{note}")
    if not items:
        lines.append("- 版本一致" if count == 0 else "- 差异未知")
    if has_azure:
        lines += ["", heading("Preview 靶机")]
        if not azure.get("previews"):
            lines.append("- 暂无预览机记录")
    for vm in azure.get("previews", []) if has_azure else []:
        slot = safe(vm["slot"])
        power = POWER.get(vm.get("powerState"), safe(vm.get("powerState")) or "电源未知")
        status = "（缓存）" if vm.get("cached") or vm.get("powerCached") else ""
        parts = [f"- Preview {slot} · {power}{status}", version(vm)]
        if vm.get("branch"):
            parts.append(code(vm["branch"]))
            parts.append("已移植至 QA" if vm["integrated"] else
                         (f"差 {vm['lag']} 条" if vm["lag"] else "已同步"))
        if markdown:
            parts.append("租用人 " + (safe(vm.get("leaseOwner")) or "—"))
        lines.append(" · ".join(parts))
    lines += ["", heading("团队未合 QA 分支")]
    lines.extend(f"- {safe(b['author'])} · {branch_line(b)}" for b in model["teamUnmergedBranches"])
    if not model["teamUnmergedBranches"]:
        lines.append("- 暂无")
    return "\n".join(lines) + "\n"

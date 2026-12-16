"""Opt-in board replication. Only the allowlisted wire model crosses the network."""
import base64
import json
import re
import socket
import threading
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

import scanner
from state_store import (Board, Busy, LISTS, MILESTONES, PRIORITY, REQ_FIELDS, REQ_STATUS, SESSION_FIELDS,
                         STATUS, SYNC_DEFAULTS, branch_key, default_entry, empty_state, exclusive,
                         init_requirements, load_config, normalize_sync, public_sync,
                         resolve_project, safe, save_config, validate_project_id)

MAX_BYTES = 8 * 1024 * 1024
PROJECT_FIELDS = ("projectId", "projectName", "qaBranch", "mainBranch", "updatedAt")
ENTRY_FIELDS = ("summary", "status", "note")
ROW_META = ("updatedAt", "updatedBy", "userLockedFields", "lockedFields", "fieldUpdatedAt", "fieldUpdatedBy")
SESSION_KEYS = (*SESSION_FIELDS, "branch", "status", "linkedAt", "updatedAt", "deviceId", "deviceName", "environmentId")
BRANCH_FIELDS = ("key", "name", "sha", "date", "aheadCount", "isLocal", "isRemote", "latestSubject", "owner")
RELEASE_FIELDS = ("key", "title", "sha", "count", "date", "owner")
ENV_FIELDS = ("sourceSha", "slot", "powerState", "branch", "state", "cached", "observedAt")
PRIVATE_FIELDS = {"repoPath", "obsidianMemoPath", "obsidianRequirementsPath", "azure", "token", "password", "secret"}
PAIRING_PREFIX = "rb-sync://"
PAIRING_ERROR = "连接码格式无效，请重新从已配置的电脑复制。"


def _pairing_settings(server_url, token):
    sync = normalize_sync(dict(serverUrl=server_url, token=token))
    url, token = sync["serverUrl"], sync["token"]
    if not url or "?" in url or "#" in url or len(token) < 16:
        raise ValueError(PAIRING_ERROR)
    return dict(serverUrl=url, token=token)


def encode_pairing_code(server_url, token):
    options = _pairing_settings(server_url, token)
    payload = dict(v=1, u=options["serverUrl"], t=options["token"])
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return PAIRING_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_pairing_code(code):
    try:
        if not isinstance(code, str) or not code.startswith(PAIRING_PREFIX):
            raise ValueError
        text = code[len(PAIRING_PREFIX):]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
            raise ValueError
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        payload = json.loads(raw.decode("utf-8"))
        if (not isinstance(payload, dict) or type(payload.get("v")) is not int or payload["v"] != 1):
            raise ValueError
        return _pairing_settings(payload.get("u"), payload.get("t"))
    except (ValueError, RecursionError):
        raise ValueError(PAIRING_ERROR) from None


def select(row, fields):
    return {key: row[key] for key in fields if key in row}


def scrub(value, token=""):
    """Check the complete string before preserving line breaks in longer notes."""
    if isinstance(value, dict):
        return {scrub(k, token): scrub(v, token) for k, v in value.items() if k not in PRIVATE_FIELDS}
    if isinstance(value, list):
        return [scrub(v, token) for v in value]
    if not isinstance(value, str):
        return value
    if token and token in value:
        return "（已隐藏敏感内容）"
    text = safe(value)
    if "\n" in value and text != "（已隐藏敏感内容）":
        return "\n".join(safe(line) for line in value.split("\n"))
    return text


def _snapshot(facts, device_id, name):
    branches = [dict(select(row, BRANCH_FIELDS), owner=owner) for group, owner in zip(LISTS, ("me", "team"))
                for row in facts.get(group, [])]
    environments = facts.get("azure", {})
    env = {key: select(environments[key], ENV_FIELDS) for key in ("qa", "prod") if environments.get(key)}
    if environments.get("previews"):
        env["previews"] = [select(p, ENV_FIELDS) for p in environments["previews"]]
    return dict(deviceId=device_id, deviceName=name, syncedAt=facts.get("syncedAt") or scanner.now(),
                qaHead=facts.get("qa", {}).get("sha"), mainHead=facts.get("main", {}).get("sha"),
                branches=branches, pendingProd=[select(p, RELEASE_FIELDS) for p in facts.get("prodItems", [])],
                environments=env)


def _sessions(rows, device):
    result = []
    for row in rows:
        item = select(row, SESSION_KEYS)
        if device and (not item.get("deviceId") or item["deviceId"] == device["deviceId"]):
            item = {**device, **item, "deviceId": device["deviceId"],
                    "deviceName": item.get("deviceName") or device["deviceName"]}
        result.append(item)
    return result


def scrub_project_payload(state, project=None, sync=None, *, device_id=None, device_name=None, environment_id=None):
    """Project a local snapshot (or received JSON) onto the portable data model."""
    project, sync = project or {}, sync or {}
    device_id = device_id or sync.get("deviceId")
    device = {}
    if device_id:
        device = dict(deviceId=device_id, deviceName=device_name or sync.get("deviceName") or socket.gethostname())
        if environment_id:
            device["environmentId"] = environment_id
    payload = select(state, PROJECT_FIELDS)
    if project:
        payload.update(projectId=project["id"], projectName=project["name"],
                       qaBranch=project["qaBranch"], mainBranch=project["mainBranch"])
    payload["nextReqSeq"] = state.get("nextReqSeq", 1)
    payload["deletedRequirements"] = state.get("deletedRequirements", {})
    payload["recentSessions"] = _sessions(state.get("recentSessions", []), device)
    payload["requirements"] = []
    for row in state.get("requirements", []):
        item = select(row, ("id", "createdAt", *REQ_FIELDS, *MILESTONES.values(), *ROW_META))
        item["sessionHistory"] = _sessions(row.get("sessions", row.get("sessionHistory", [])), device)
        payload["requirements"].append(item)
    entries = state.get("entries", state.get("annotations", {}).get("branches", {}))
    payload["entries"] = {k: select(v, (*ENTRY_FIELDS, *ROW_META)) for k, v in entries.items()}
    snapshots = {}
    for key, snap in state.get("deviceSnapshots", {}).items():
        snapshots[key] = dict(deviceId=key, deviceName=snap.get("deviceName") or key, syncedAt=snap["syncedAt"],
                              qaHead=snap.get("qaHead"), mainHead=snap.get("mainHead"),
                              branches=[select(b, BRANCH_FIELDS) for b in snap.get("branches", [])],
                              pendingProd=[select(p, RELEASE_FIELDS) for p in snap.get("pendingProd", [])],
                              environments=snap.get("environments", {}))
    if device_id and project.get("repoPath", True) and "facts" in state:
        if state["facts"] or device_id not in snapshots:
            snapshots[device_id] = _snapshot(state["facts"], device_id, device["deviceName"])
    payload["deviceSnapshots"] = snapshots
    return scrub(payload, sync.get("token", ""))


def _time(value):
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(value)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _stable(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _newest(rows, field):
    return max(rows, key=lambda row: (_time(row.get(field)), _stable(row)))


def _merge_sessions(rows, history=False):
    unique = {}
    for row in rows:
        key = row.get("deviceId", ""), row.get("sessionId") or row.get("sessionTitle", "")
        unique.setdefault(key, []).append(row)
    result = []
    for group in unique.values():
        latest = max(group, key=lambda r: (_time(r.get("updatedAt") or r.get("linkedAt")), _stable(r)))
        item = dict(latest)
        if history:
            dates = [r["linkedAt"] for r in group if r.get("linkedAt")]
            if dates:
                item["linkedAt"] = min(dates, key=lambda t: (_time(t), t))
        result.append(item)

    def order(row):
        when = row.get("linkedAt") if history else row.get("updatedAt")
        return _time(when or row.get("updatedAt") or row.get("linkedAt")), _stable(row)

    result.sort(key=order, reverse=not history)
    return result if history else result[:80]


def _locks(row):
    return set(row.get("userLockedFields", [])) | set(row.get("lockedFields", []))


def _merge_fields(rows, fields):
    """Legacy rows have one clock. New edits carry a clock and author per field."""
    locks = set().union(*map(_locks, rows))
    latest = max(rows, key=lambda r: (_time(r.get("updatedAt")), r.get("updatedAt") or "", r.get("updatedBy") or ""))
    result = dict(updatedAt=latest.get("updatedAt"), updatedBy=latest.get("updatedBy"),
                  userLockedFields=sorted(locks), fieldUpdatedAt={}, fieldUpdatedBy={})
    for key in fields:
        candidates = []
        for row in rows:
            if key not in row:
                continue
            clocks = row.get("fieldUpdatedAt", {})
            at = clocks.get(key, row.get("createdAt") if clocks else row.get("updatedAt"))
            by = row.get("fieldUpdatedBy", {}).get(key, None if clocks else row.get("updatedBy"))
            protected = 2 if key in locks and by == "user" else int(key in _locks(row))
            # A newer automatic edit cannot supersede a field explicitly set by a person.
            candidates.append(((protected, _time(at), _stable([row[key], by, at])), row[key], at, by))
        if candidates:
            _, result[key], at, by = max(candidates, key=lambda c: c[0])
            result["fieldUpdatedAt"][key] = at
            result["fieldUpdatedBy"][key] = by
    return result


def normalized_branch(key):
    return scanner.local_name(key.removeprefix("refs/heads/").removeprefix("refs/remotes/"))


def merge_project_state(local_state, remote_state):
    """Pure, order-independent merge of two wire states. No wall clock or I/O."""
    states = (local_state, remote_state)
    result = {}
    for field in PROJECT_FIELDS:
        values = [s for s in states if s.get(field)]
        if values:
            result[field] = max(values, key=lambda s: (_time(s.get("updatedAt")), s[field]))[field]
    deleted, requirements, entries, snapshots = {}, {}, {}, {}
    for state in states:
        for key, at in state.get("deletedRequirements", {}).items():
            deleted[key] = max(at, deleted.get(key, at), key=lambda t: (_time(t), t))
        for row in state.get("requirements", []):
            requirements.setdefault(row["id"], []).append(row)
        for key, entry in state.get("entries", state.get("annotations", {}).get("branches", {})).items():
            entries.setdefault(normalized_branch(key), []).append(entry)
        for key, device in state.get("deviceSnapshots", {}).items():
            snapshots.setdefault(key, []).append(device)
    result["deletedRequirements"] = dict(sorted(deleted.items()))
    result["requirements"] = []
    for key, rows in sorted(requirements.items()):
        if key in deleted:
            # A stale replica can edit an old copy after deletion. Only a fresh creation revives it.
            rows = [r for r in rows if _time(r.get("updatedAt")) > _time(deleted[key])
                    and _time(r.get("createdAt") or r.get("updatedAt")) > _time(deleted[key])]
        if not rows:
            continue
        item = dict(_merge_fields(rows, REQ_FIELDS), id=key)
        for field in ("createdAt", *MILESTONES.values()):
            dates = [r[field] for r in rows if r.get(field)]
            item[field] = min(dates, key=lambda t: (_time(t), t), default=None)
        item["sessionHistory"] = _merge_sessions(
            (s for r in rows for s in r.get("sessionHistory", r.get("sessions", []))), history=True)
        result["requirements"].append(item)
    floor = max((int(k[4:]) for k in requirements.keys() | deleted.keys() if re.fullmatch(r"REQ-\d+", k)),
                default=0) + 1
    result["nextReqSeq"] = max(floor, *(s.get("nextReqSeq", 1) for s in states))
    result["entries"] = {}
    for key, rows in sorted(entries.items()):
        entry = _merge_fields(rows, ENTRY_FIELDS)
        entry["lockedFields"] = entry["userLockedFields"]
        result["entries"][key] = entry
    result["recentSessions"] = _merge_sessions(r for s in states for r in s.get("recentSessions", []))
    result["deviceSnapshots"] = {k: _newest(rows, "syncedAt") for k, rows in sorted(snapshots.items())}
    return result


def _check_row(row, fields):
    if (any(not isinstance(row.get(key, ""), str) for key in fields) or _locks(row) - set(fields)
            or row.get("updatedBy") not in (None, "user", "ai")):
        raise ValueError("同步条目字段无效。")
    _time(row.get("updatedAt"))
    for field, value in row.get("fieldUpdatedAt", {}).items():
        if field not in fields or row.get("fieldUpdatedBy", {}).get(field) not in (None, "user", "ai"):
            raise ValueError("同步字段来源无效。")
        _time(value)


def validate_payload(shared, project_id):
    """Reject unusable records before they can replace a good snapshot on either side."""
    if (shared.get("projectId", project_id) != validate_project_id(project_id)
            or type(shared["nextReqSeq"]) is not int or shared["nextReqSeq"] < 1):
        raise ValueError("项目快照无效。")
    for key, when in shared["deletedRequirements"].items():
        if not key or not when:
            raise ValueError("删除记录无效。")
        _time(when)
    for row in shared["requirements"]:
        _check_row(row, REQ_FIELDS)
        if (not isinstance(row["id"], str) or not row["id"] or not row.get("title")
                or row.get("status", "todo") not in REQ_STATUS or row.get("priority", "normal") not in PRIORITY):
            raise ValueError("需求无效。")
        for field in ("createdAt", *MILESTONES.values()):
            _time(row.get(field))
    for key, entry in shared["entries"].items():
        _check_row(entry, ENTRY_FIELDS)
        if not key or entry.get("status", "hold") not in STATUS:
            raise ValueError("分支标注无效。")
    for rows in [shared["recentSessions"], *(r["sessionHistory"] for r in shared["requirements"])]:
        for row in rows:
            if any(not isinstance(v, str) for v in row.values()):
                raise ValueError("会话记录无效。")
            _time(row.get("linkedAt"))
            _time(row.get("updatedAt"))
    for row in shared["recentSessions"]:
        if not row.get("updatedAt") or not (row.get("sessionId") or row.get("sessionTitle")):
            raise ValueError("近期会话无效。")
    for device in shared["deviceSnapshots"].values():
        if not device["syncedAt"] or not isinstance(device["deviceName"], str):
            raise ValueError("设备快照无效。")
        _time(device["syncedAt"])


def _restore_local(row, old, fields, token):
    # Redaction, whitespace normalization and Markdown escaping are export-only.
    for field in fields:
        if field in old and row.get(field) == scrub(old[field], token):
            row[field] = old[field]


def board_state(shared, state=None, *, token=""):
    """Overlay portable data while retaining Git facts, local aliases and release notes."""
    if state is None:
        state = empty_state()
    validate_payload(shared, shared["projectId"])
    state.update(select(shared, ("projectId", "projectName", "versionToken", "nextReqSeq", "deletedRequirements",
                                 "deviceSnapshots", "recentSessions")))
    previous = {row["id"]: row for row in state.get("requirements", [])}
    state["requirements"] = []
    for item in shared["requirements"]:
        row = dict.fromkeys(REQ_FIELDS, "")
        row.update(status="todo", priority="normal", **dict.fromkeys(MILESTONES.values()))
        row.update(item)
        row["sessions"] = row.pop("sessionHistory")
        _restore_local(row, previous.get(row["id"], {}), REQ_FIELDS, token)
        state["requirements"].append(row)
    init_requirements(state)
    notes = state["annotations"]["branches"]
    for key, entry in shared["entries"].items():
        alias = branch_key(state["facts"], key, notes)
        old = notes.get(alias, {})
        row = {**default_entry("branches"), **old, **entry}
        row.pop("lockedFields", None)
        _restore_local(row, old, ENTRY_FIELDS, token)
        notes[alias] = row
    return state


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        # Never forward a bearer token (or a project body) to a redirect target.
        return None


class SyncClient:
    def __init__(self, sync, *, timeout=None):
        self.options = normalize_sync(sync)
        self.timeout = min(self.options["timeoutSeconds"], timeout) if timeout else self.options["timeoutSeconds"]

    def _request(self, route, payload=None):
        token, base = self.options["token"], self.options["serverUrl"]
        if not token or not base:
            return dict(ok=False, error="请配置同步地址和令牌。")
        try:
            data = _stable(payload).encode("utf-8") if payload is not None else None
            req = Request(base + "/api/sync/" + route, data=data,
                          headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            with build_opener(_NoRedirect()).open(req, timeout=self.timeout) as res:
                raw = res.read(MAX_BYTES + 1)
            if len(raw) <= MAX_BYTES:
                result = json.loads(raw)
                if isinstance(result, dict) and result.get("ok") is True:
                    return result
        except HTTPError as exc:
            exc.close()
            return dict(ok=False, error=f"同步请求失败 (HTTP {exc.code})。")
        except (OSError, HTTPException, OverflowError):
            return dict(ok=False, error="无法连接同步服务器，请检查网络、证书和超时设置。")
        except (ValueError, RecursionError):
            pass
        return dict(ok=False, error="同步服务器返回了无效数据。")

    def list_remote_projects(self):
        reply = self._request("projects")
        if reply["ok"] and not isinstance(reply.get("projects"), list):
            return dict(ok=False, error="远端项目列表无效。")
        return reply

    def test_connection(self):
        reply = self.list_remote_projects()
        return dict(ok=True, projectCount=len(reply["projects"])) if reply["ok"] else reply

    def sync_project(self, project_id, payload):
        return self._request("project/" + validate_project_id(project_id), payload)

    def get_project(self, project_id):
        return self._request("project/" + validate_project_id(project_id))


def list_remote_projects(sync):
    return SyncClient(sync).list_remote_projects()


def test_connection(sync):
    return SyncClient(sync).test_connection()


def sync_config(root, settings=None, project=None):
    settings = load_config(root) if settings is None else settings
    projects = []
    active = resolve_project(settings, project) if settings["projects"] else None
    summary = public_sync(settings)
    for item in settings["projects"]:
        local = Board(root, settings, project=item["id"])
        status = public_sync(settings, item, local.read())
        projects.append(dict(select(item, ("id", "name", "syncEnabled")),
                             **select(status, ("lastSyncedAt", "lastSyncError"))))
        if item == active:
            summary = status
    return dict(ok=True, sync=summary, projects=projects)


def updated_options(settings, patch):
    current = settings.get("sync", SYNC_DEFAULTS)
    if not isinstance(patch, dict):
        raise ValueError("请提供同步设置。")
    changes = {k: v for k, v in patch.items()
               if k not in ("hasToken", "tokenPreview", "projectSyncEnabled", "lastSyncedAt", "lastSyncError")}
    if isinstance(changes.get("token"), str) and not changes["token"].strip():
        del changes["token"]
    if changes.get("deviceId") == "":
        changes.pop("deviceId", None)
    return normalize_sync({**current, **changes})


def save_sync_config(root, body, project=None):
    root = Path(root)
    with exclusive(root / ".config.lock"):
        settings = load_config(root)
        patch = dict(body)
        projects = patch.pop("projects", [])
        if isinstance(patch.get("projectSyncEnabled"), dict):
            if projects:
                raise ValueError("请只提供一组项目开关。")
            projects = patch.pop("projectSyncEnabled")
        if isinstance(projects, dict):
            projects = [dict(id=k, syncEnabled=v) for k, v in projects.items()]
        if not isinstance(projects, list):
            raise ValueError("请提供项目同步开关。")
        if project is not None:
            resolve_project(settings, project)
        for field in ("syncEnabled", "projectSyncEnabled"):
            if field in patch:
                projects.append(dict(id=project or settings["defaultProjectId"], syncEnabled=patch.pop(field)))
        for item in projects:
            if not isinstance(item, dict) or not item.get("id") or type(item.get("syncEnabled")) is not bool:
                raise ValueError("项目同步开关无效。")
            resolve_project(settings, item["id"])["syncEnabled"] = item["syncEnabled"]
        if "sync" in patch and len(patch) > 1:
            raise ValueError("同步设置含有未知字段。")
        settings["sync"] = updated_options(settings, patch.get("sync", patch))
        settings = save_config(root, settings)
    return sync_config(root, settings, project)


def _enabled_settings(root, fallback=None):
    # Reload after waiting for another sync. Never push through a stale opt-in.
    settings = load_config(root) if (root / "config.json").is_file() else fallback
    if not settings or not settings.get("sync", {}).get("enabled"):
        raise ValueError("尚未启用云同步。")
    if not settings["sync"]["deviceId"]:
        settings = save_config(root, settings)
    return settings


def _sync_error(board, message):
    try:
        board.record_sync_error(message)
    except (Busy, ValueError, OSError, TypeError, KeyError):
        pass
    return dict(ok=False, error=message, projectId=board.id)


def sync_project(board, *, timeout=None):
    if not board.sync_enabled:
        return dict(ok=False, projectId=board.id, error="该项目未启用云同步。")
    try:
        with exclusive(board.path.parent / ".cloud.lock", wait=False):
            with exclusive(board.root / ".config.lock"):
                settings = _enabled_settings(board.root, board.settings)
                local = Board(board.root, settings, project=board.id)
                if not local.sync_enabled:
                    return dict(ok=False, error="该项目未启用云同步。")
                options = settings["sync"]
                board.settings["sync"] = options
            payload = scrub_project_payload(local.read(), local.config, options)
            # Only this device can publish its scan. Other devices' snapshots are read-only caches.
            device_id = options["deviceId"]
            payload["deviceId"] = scrub(device_id, options["token"])
            payload["deviceSnapshots"] = (select(payload["deviceSnapshots"], (payload["deviceId"],))
                                          if local.config["repoPath"] else {})
            response = SyncClient(options, timeout=timeout).sync_project(local.id, payload)
            if not response["ok"]:
                return _sync_error(local, response["error"])
            remote = scrub_project_payload(response["merged"], sync={"token": options["token"]})
            validate_payload(remote, local.id)
            _time(response["serverTime"])
            # Re-read after HTTP. Local saves, scans and opt-outs are never blocked by the network.
            with exclusive(board.root / ".config.lock"):
                current = load_config(board.root) if (board.root / "config.json").is_file() else settings
                if current.get("sync") != options or not resolve_project(current, board.id)["syncEnabled"]:
                    return dict(ok=False, error="同步配置已更改，已跳过合并。")
                with exclusive(local.state_lock):
                    state = local.read()
                    latest = scrub_project_payload(state, local.config, options)
                    merged = merge_project_state(latest, remote)
                    board_state(merged, state, token=options["token"])
                    local.save_synced_state(state, response["serverTime"])
            return dict(ok=True, projectId=local.id, lastSyncedAt=state["lastSyncedAt"],
                        requirementCount=len(state["requirements"]))
    except Busy:
        return dict(ok=False, error="该项目正在同步。")
    except (ValueError, OSError, TypeError, AttributeError, KeyError, RecursionError, OverflowError):
        return _sync_error(board, "云同步未完成，请检查同步设置、快照格式和文件权限。")


def sync_all(root, settings):
    if not settings.get("sync", {}).get("enabled"):
        return dict(ok=False, error="尚未启用云同步。")
    results = [sync_project(Board(root, settings, project=p["id"]))
               for p in settings["projects"] if p["syncEnabled"]]
    return dict(ok=all(r["ok"] for r in results), results=results)


def quick_connect(root, code, *, device_name="", import_all=True):
    """Use the authenticated project listing as the connection test, before any write."""
    try:
        pairing = decode_pairing_code(code)
    except ValueError:
        return dict(ok=False, error=PAIRING_ERROR)
    if type(import_all) is not bool or not isinstance(device_name, str):
        return dict(ok=False, error="设备名称或导入选项无效。")
    root = Path(root)
    try:
        settings = load_config(root)
        options = updated_options(settings, dict(pairing, enabled=True,
                                                 deviceName=device_name.strip() or socket.gethostname()))
        reply = SyncClient(options).list_remote_projects()
        if not reply["ok"]:
            return reply
        ids = [validate_project_id(item["id"]) for item in reply["projects"]]
        with exclusive(root / ".config.lock"):
            current = load_config(root)
            if current.get("sync") != settings.get("sync"):
                return dict(ok=False, error="同步配置已更改，请重试。")
            current["sync"] = options
            saved = save_config(root, current)
        imported = 0
        if import_all:
            existing = {p["id"] for p in saved["projects"]}
            for key in ids:
                if key in existing or (root / "data" / key / "state.json").exists():
                    continue
                result = import_remote_project(root, key, expected_sync=saved["sync"])
                if not result["ok"]:
                    return dict(ok=False, error="已连接，但有项目未能导入。请重试。")
                existing.add(key)
                imported += 1
        return dict(ok=True, projectCount=len(ids), importedCount=imported,
                    deviceName=options["deviceName"], serverUrl=options["serverUrl"])
    except (Busy, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return dict(ok=False, error="连接或导入未完成，请检查同步配置、远端项目和本机写入权限。")


def import_remote_project(root, project_id, *, expected_sync=None):
    root = Path(root)
    validate_project_id(project_id)
    with exclusive(root / ".config.lock"):
        settings = _enabled_settings(root)
        if expected_sync is not None and settings["sync"] != expected_sync:
            raise ValueError("同步配置已更改。")
        if any(p["id"] == project_id for p in settings["projects"]):
            raise ValueError("本机已有该项目。")
    response = SyncClient(settings["sync"]).get_project(project_id)
    if not response["ok"]:
        return response
    try:
        remote = scrub_project_payload(response["merged"], sync={"token": settings["sync"]["token"]})
        validate_payload(remote, project_id)
        shared = merge_project_state({}, remote)
        state = board_state(shared)
        item = dict(id=project_id, name=remote["projectName"], qaBranch=remote["qaBranch"],
                    mainBranch=remote["mainBranch"], repoPath="", syncEnabled=True)
        _time(response["serverTime"])
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
        return dict(ok=False, error="远端项目快照无效。")
    with exclusive(root / ".config.lock"):
        current = load_config(root)
        if settings["sync"] != current.get("sync"):
            raise ValueError("同步配置已更改。")
        if not current["projects"]:
            current["defaultProjectId"] = project_id
        current["projects"].append(item)
        board = Board(root, current, project=project_id)
        with exclusive(board.state_lock):
            if board.path.exists():
                raise ValueError("此 ID 已有保留数据。")
            board.save_synced_state(state, response["serverTime"])
            save_config(root, current)
    return dict(ok=True, project=item, projectId=project_id)


class BackgroundSync:
    """Coalesce overlapping requests into one trailing push per local project."""
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = {}

    def submit(self, board):
        if not board.sync_enabled:
            return
        with self.lock:
            if board.id in self.pending:
                self.pending[board.id] = board
                return
            self.pending[board.id] = None
            threading.Thread(target=self._run, args=(board,), daemon=True).start()

    def _run(self, board):
        while board:
            sync_project(board)
            with self.lock:
                key = board.id
                board = self.pending.pop(key)
                if board:
                    self.pending[key] = None

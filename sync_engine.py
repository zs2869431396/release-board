"""Opt-in board replication. Only the allowlisted wire model crosses the network."""
import json
import re
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import scanner
from state_store import (Board, Busy, LISTS, MILESTONES, PRIORITY, REQ_FIELDS, REQ_STATUS, SESSION_FIELDS,
                         SHARED_SESSION_LIMIT, STATUS, SYNC_DEFAULTS, branch_key, default_entry, empty_state, exclusive,
                         default_server_url, init_requirements, load_config, normalize_server_url, normalize_sync, public_sync,
                         resolve_project, safe, save_config, validate_project_id, validate_fingerprint, auto_bind_projects)

MAX_BYTES = 8 * 1024 * 1024
PROJECT_FIELDS = ("projectId", "projectName", "qaBranch", "mainBranch", "repoFingerprint", "updatedAt")
ENTRY_FIELDS = ("summary", "status", "note")
ROW_META = ("updatedAt", "updatedBy", "userLockedFields", "lockedFields", "fieldUpdatedAt", "fieldUpdatedBy")
SESSION_KEYS = (*SESSION_FIELDS, "branch", "status", "linkedAt", "updatedAt", "deviceId", "deviceName", "environmentId")
BRANCH_FIELDS = ("key", "name", "sha", "date", "aheadCount", "isLocal", "isRemote", "latestSubject", "owner")
RELEASE_FIELDS = ("key", "title", "sha", "count", "date", "owner")
ENV_FIELDS = ("sourceSha", "slot", "powerState", "branch", "state", "cached", "observedAt")
PRIVATE_FIELDS = {"repoPath", "obsidianMemoPath", "obsidianRequirementsPath", "azure", "token", "password", "secret"}
EXPIRED = "登录已失效，请重新登录"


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
        result.append({k: scanner.safe_session_text(v) if isinstance(v, str) else v for k, v in item.items()})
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
        payload["repoFingerprint"] = project.get("repoFingerprint", "")
    if "repoFingerprint" in payload:
        payload["repoFingerprint"] = validate_fingerprint(payload["repoFingerprint"])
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
        # A session-only refresh also retires completed threads on other devices.
        if state.get("sessionsScannedAt"):
            snapshot = snapshots[device_id]
            if not state["facts"] or _time(state["sessionsScannedAt"]) > _time(snapshot["syncedAt"]):
                snapshot["syncedAt"] = state["sessionsScannedAt"]
    # Mark only IDs already present in the portable list. This lets a later scan
    # retire live tasks without treating manually entered statuses as disposable.
    for row in payload["recentSessions"]:
        key, sid = row.get("deviceId"), row.get("sessionId")
        if not sid or key not in snapshots or row.get("status") != "进行中":
            continue
        source = state if key == device_id and "facts" in state else state.get("deviceSnapshots", {}).get(key, {})
        if sid in source.get("liveT3Sessions", []):
            snapshots[key].setdefault("liveT3Sessions", []).append(sid)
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
    return result if history else result[:SHARED_SESSION_LIMIT]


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


def _current_sessions(state, snapshots):
    for row in state.get("recentSessions", []):
        device = row.get("deviceId")
        source = state.get("deviceSnapshots", {}).get(device)
        # A finished delegated run has no replacement row. A newer scan from the
        # same machine supersedes the old activity even if the thread time did not change.
        if (source and row.get("sessionId") in source.get("liveT3Sessions", [])
                and source["syncedAt"] != snapshots.get(device, {}).get("syncedAt")):
            continue
        yield row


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
    result["deviceSnapshots"] = {k: _newest(rows, "syncedAt") for k, rows in sorted(snapshots.items())}
    result["recentSessions"] = _merge_sessions(r for s in states for r in _current_sessions(s, result["deviceSnapshots"]))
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
    validate_fingerprint(shared.get("repoFingerprint", ""))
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


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        # Never forward a bearer token (or a project body) to a redirect target.
        return None


class SyncClient:
    def __init__(self, sync, *, timeout=None):
        self.options = normalize_sync(sync)
        self.timeout = min(self.options["timeoutSeconds"], timeout) if timeout else self.options["timeoutSeconds"]

    def _request(self, route, payload=None, *, public=False):
        token, base = self.options["token"], self.options["serverUrl"]
        if not base:
            return dict(ok=False, error="请填写服务器地址。")
        headers = {"Content-Type": "application/json"}
        if not public:
            if not token:
                return dict(ok=False, status=401, error=EXPIRED if self.options["username"] else "请先登录。")
            headers["Authorization"] = "Bearer " + token
            if self.options["username"]:
                headers["X-Board-Device-Name"] = quote(self.options["deviceName"] or socket.gethostname(), safe="")
        try:
            data = _stable(payload).encode("utf-8") if payload is not None else None
            req = Request(base + "/api/" + route, data=data, headers=headers)
            with build_opener(NoRedirect()).open(req, timeout=self.timeout) as res:
                raw = res.read(MAX_BYTES + 1)
            if len(raw) <= MAX_BYTES:
                result = json.loads(raw)
                if isinstance(result, dict):
                    if route == "auth/status":
                        if result.get("mode") == "cloud" and type(result.get("setupRequired")) is bool:
                            url = result.get("loginUrl")
                            if url is not None and (not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https")):
                                url = None
                            return dict(ok=True, setupRequired=result["setupRequired"],
                                        externalAuth=result.get("externalAuth") is True, loginUrl=url)
                    elif result.get("ok") is True:
                        return result
        except HTTPError as exc:
            # Only recognize specific messages. Remote error bodies can contain submitted credentials.
            expected = {
                (400, "auth/password"): "密码由主站账号统一管理，请前往主站修改。",
                (409, "auth/setup"): "当前服务器已接入主站账号，请直接登录。"
            }.get((exc.code, route))
            try:
                if expected and json.loads(exc.read(2048)).get("error") == expected:
                    return dict(ok=False, error=expected, status=exc.code)
            except (ValueError, OSError, AttributeError, RecursionError, HTTPException):
                pass
            finally:
                exc.close()
            message = {
                400: ("请检查当前密码和新密码。" if route == "auth/password" else
                      "请检查账号、密码和设备信息。" if public else "请检查同步项目和设备信息。"),
                401: "账号或密码不正确。" if public else EXPIRED,
                403: "当前账号无权访问此看板。" if public else "当前设备无权执行此操作。",
                409: "此服务器已有账号，请直接登录。" if route == "auth/setup" else "服务器繁忙，请重试。",
                429: "登录尝试过多，请稍后再试。"
            }.get(exc.code, f"同步请求失败 (HTTP {exc.code})。")
            return dict(ok=False, error=message, status=exc.code)
        except (OSError, HTTPException, OverflowError):
            return dict(ok=False, error="无法连接同步服务器，请检查网络、证书和超时设置。")
        except (ValueError, RecursionError):
            pass
        return dict(ok=False, error="同步服务器返回了无效数据。")

    def status(self):
        return self._request("auth/status", public=True)

    def login(self, name, password, *, setup=False):
        body = dict(username=name, password=password, issueToken=True,
                    deviceId=self.options["deviceId"], deviceName=self.options["deviceName"])
        return self._request("auth/setup" if setup else "auth/login", body, public=True)

    def start_browser_login(self):
        return self._request("auth/browser/start", select(self.options, ("deviceId", "deviceName")), public=True)

    def poll_browser_login(self, pending):
        return self._request("auth/browser/poll", select(pending, ("loginId", "pollSecret")), public=True)

    def account(self, action, body=None):
        response = self._request("auth/" + action, body)
        if not response["ok"]:
            return response
        if action == "devices":
            devices = response.get("devices")
            if not isinstance(devices, list) or not all(isinstance(row, dict) for row in devices):
                return dict(ok=False, error="远端设备列表无效。")
            fields = ("id", "deviceId", "deviceName", "createdAt", "lastSeenAt", "current", "online")
            return dict(ok=True, devices=[select(row, fields) for row in devices])
        return dict(ok=True)

    def list_remote_projects(self):
        reply = self._request("sync/projects")
        if reply["ok"] and not isinstance(reply.get("projects"), list):
            return dict(ok=False, error="远端项目列表无效。")
        return reply

    def heartbeat(self):
        return self._request("sync/heartbeat", {})

    def test_connection(self):
        reply = self.list_remote_projects()
        return dict(ok=True, projectCount=len(reply["projects"])) if reply["ok"] else reply

    def sync_project(self, project_id, payload):
        return self._request("sync/project/" + validate_project_id(project_id), payload)

    def get_project(self, project_id):
        return self._request("sync/project/" + validate_project_id(project_id))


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
    if patch.keys() - {"deviceName", "enabled", "timeoutSeconds"}:
        raise ValueError("请通过账号登录来更改服务器或账号。")
    options = normalize_sync({**current, **patch})
    if len(options["deviceName"]) > 128:
        raise ValueError("设备名称最多 128 个字符。")
    return options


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


def sync_project(board, *, timeout=None, pull_only=False):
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
            # Older installations have no fingerprint. Probe the checkout outside
            # the config lock, then persist only after rechecking the same binding.
            fingerprint = local.config.get("repoFingerprint") or scanner.repo_fingerprint(local.config["repoPath"])
            before = local.read()
            # Clean replicas can consume an SSE notification with a GET. Echoing a
            # POST for every remote version would keep two idle desktops syncing.
            if (pull_only and before.get("syncedVersionToken") == before["versionToken"]
                    and fingerprint == local.config.get("repoFingerprint", "")):
                response = SyncClient(options, timeout=timeout).get_project(local.id)
            else:
                payload = scrub_project_payload(before, dict(local.config, repoFingerprint=fingerprint), options)
                device_id = scrub(options["deviceId"], options["token"])
                payload["deviceId"] = device_id
                own = select(payload["deviceSnapshots"], (device_id,)) if local.config["repoPath"] else {}
                payload["recentSessions"] = list(_current_sessions(payload, own))
                payload["deviceSnapshots"] = own
                response = SyncClient(options, timeout=timeout).sync_project(local.id, payload)
            if not response["ok"]:
                if response.get("status") == 401 and not expire_session(board.root, options):
                    return dict(ok=False, projectId=board.id, error="登录状态已更改，请重试。")
                return _sync_error(local, response["error"])
            remote = scrub_project_payload(response["merged"], sync={"token": options["token"]})
            validate_payload(remote, local.id)
            _time(response["serverTime"])
            # Re-read after HTTP. Local saves, scans and opt-outs are never blocked by the network.
            with exclusive(board.root / ".config.lock"):
                current = load_config(board.root) if (board.root / "config.json").is_file() else settings
                if current.get("sync") != options or resolve_project(current, board.id) != local.config:
                    return dict(ok=False, error="同步配置已更改，已跳过合并。")
                project = resolve_project(current, board.id)
                if not project.get("repoPath"):
                    fingerprint = remote.get("repoFingerprint") or fingerprint
                if fingerprint and fingerprint != project.get("repoFingerprint"):
                    project["repoFingerprint"] = fingerprint
                    save_config(board.root, current)
                with exclusive(local.state_lock):
                    state = local.read()
                    if (pull_only and state["versionToken"] == state.get("syncedVersionToken")
                            and state.get("remoteVersionToken")
                            and state["remoteVersionToken"] == response["merged"].get("versionToken")):
                        return dict(ok=True, projectId=local.id, unchanged=True)
                    latest = scrub_project_payload(state, local.config, options)
                    merged = merge_project_state(latest, remote)
                    board_state(merged, state, token=options["token"])
                    local.save_synced_state(state, response["serverTime"],
                                            remote_version=response["merged"].get("versionToken"),
                                            synced=before["versionToken"] == state["versionToken"])
            return dict(ok=True, projectId=local.id, lastSyncedAt=state["lastSyncedAt"],
                        requirementCount=len(state["requirements"]))
    except Busy:
        return dict(ok=False, error="该项目正在同步。")
    except (ValueError, OSError, TypeError, AttributeError, KeyError, RecursionError, OverflowError):
        return _sync_error(board, "云同步未完成，请检查同步设置、快照格式和文件权限。")


def sync_all(root, settings):
    if not settings.get("sync", {}).get("enabled"):
        return dict(ok=False, error="尚未启用云同步。")
    results = []
    for project in settings["projects"]:
        if project["syncEnabled"]:
            result = sync_project(Board(root, settings, project=project["id"]))
            results.append(result)
            if result.get("error") == EXPIRED:
                break
    return dict(ok=all(r["ok"] for r in results), results=results)


def server_status(server_url):
    try:
        base = normalize_server_url(server_url)
    except ValueError as exc:
        return dict(ok=False, setupRequired=False, serverUrl="", error=str(exc))
    result = SyncClient(dict(serverUrl=base), timeout=5).status()
    return dict(result, serverUrl=base, setupRequired=result.get("setupRequired", False))


def expire_session(root, options):
    # An in-flight request using an old device key must not invalidate a subsequent login.
    with exclusive(root / ".config.lock"):
        settings = load_config(root)
        if settings.get("sync") != options:
            return False
        if options["username"]:
            settings["sync"].update(enabled=False, token="")
            save_config(root, settings)
        return True


def logout(root):
    root = Path(root)
    with exclusive(root / ".account.lock", wait=False):
        with exclusive(root / ".config.lock"):
            settings = load_config(root)
            previous = settings.get("sync", SYNC_DEFAULTS)
            settings["sync"] = dict(previous, username="", token="", enabled=False)
            saved = save_config(root, settings)
        # Local sign-out is complete even when the server is down.
        if previous["token"]:
            SyncClient(previous, timeout=3).account("logout", {})
    return dict(ok=True, sync=public_sync(saved))


def login_options(body, previous):
    if type(body.get("importAll", True)) is not bool or not isinstance(body.get("deviceName", ""), str):
        raise ValueError("请检查登录选项和设备名称。")
    return normalize_sync(dict(enabled=True, serverUrl=body.get("serverUrl", default_server_url()),
                               deviceId=previous["deviceId"] or str(uuid.uuid4()),
                               deviceName=body.get("deviceName", "").strip() or previous["deviceName"]
                               or socket.gethostname(), timeoutSeconds=previous["timeoutSeconds"]))


def login(root, body, *, setup=False):
    root = Path(root)
    name, password = body.get("username"), body.get("password")
    if body.keys() - {"serverUrl", "username", "password", "deviceName", "importAll"}:
        raise ValueError("请检查登录选项和设备名称。")
    if not isinstance(name, str) or not name.strip() or not isinstance(password, str) or not password:
        raise ValueError("请输入账号和密码。")
    if setup and not re.fullmatch(r"[A-Za-z0-9_.-]{2,40}", name.strip()):
        raise ValueError("账号名需为 2–40 个英文字母、数字、点、短横线或下划线。")
    if setup and not 6 <= len(password) <= 128:
        raise ValueError("密码长度需为 6–128 个字符。")
    with exclusive(root / ".account.lock", wait=False):
        previous = load_config(root).get("sync", SYNC_DEFAULTS)
        options = login_options(body, previous)
        response = SyncClient(options).login(name.strip(), password, setup=setup)
        if not response["ok"]:
            return response
        if response.get("authenticated") is not True or not isinstance(response.get("username"), str) or (
                response["username"].casefold() != name.strip().casefold()):
            return dict(ok=False, error="服务器未返回有效的设备登录信息。")
        return finish_login(root, previous, options, response, body.get("importAll", True), setup=setup)


def valid_device_token(token):
    return isinstance(token, str) and re.fullmatch(r"rbdev_[A-Za-z0-9_-]{16,256}", token) is not None


def finish_login(root, previous, options, response, import_all, *, setup=False):
    """Both login paths persist the same private device credential and respect existing project consent."""
    name, token = response.get("username"), response.get("token")
    if (not isinstance(name, str) or not name.strip() or re.search(r"[\x00-\x1f\ud800-\udfff]", name)
            or not valid_device_token(token)):
        return dict(ok=False, error="服务器未返回有效的设备登录信息。")
    options.update(username=name.strip(), token=token)
    # A manual-import login defers only projects that already existed at login.
    # Later creations must still arrive through the event stream.
    deferred = []
    if not import_all and not setup:
        listing = SyncClient(options).list_remote_projects()
        deferred = [p["id"] for p in listing.get("projects", []) if isinstance(p, dict) and isinstance(p.get("id"), str)]
    with exclusive(root / ".config.lock"):
        current = load_config(root)
        if current.get("sync", SYNC_DEFAULTS) != previous:
            raise ValueError("同步配置已更改，请重试。")
        if previous["serverUrl"] and previous["serverUrl"] != options["serverUrl"]:
            # Consent to publish local projects is specific to the original server.
            for project in current["projects"]:
                project["syncEnabled"] = False
        current.pop("deferredImports", None)
        if deferred:
            current["deferredImports"] = deferred
        current["sync"] = options
        saved = save_config(root, current)
    result = dict(ok=True, sync=public_sync(saved))
    if setup:
        return result
    result.update(imported=0, results=[])
    if import_all:
        remote = SyncClient(options).list_remote_projects()
        if not remote["ok"]:
            result["warning"] = remote["error"]
        existing = {p["id"] for p in saved["projects"]}
        for project in remote.get("projects", []):
            try:
                key = validate_project_id(project["id"])
                if key in existing or (root / "data" / key / "state.json").exists():
                    continue
                imported = import_remote_project(root, key, expected_sync=options)
                if not imported["ok"]:
                    result["warning"] = imported["error"]
                    continue
                existing.add(key)
                result["imported"] += 1
            except (Busy, OSError, ValueError, TypeError, KeyError):
                result["warning"] = "部分项目未能导入，请在同步设置中重试。"
    auto_bind_projects(root)
    result["results"] = sync_all(root, load_config(root)).get("results", [])
    result["sync"] = public_sync(load_config(root))
    return result


def cancel_browser_login(server, login_id=None):
    with server.browser_login_lock:
        pending = server.pending_browser_login
        if login_id is None or (pending and pending.get("loginId") == login_id):
            server.pending_browser_login = None
    return dict(ok=True)


def start_browser_login(server, body):
    if body.keys() - {"serverUrl", "deviceName", "importAll"}:
        raise ValueError("请检查登录选项和设备名称。")
    with exclusive(server.root / ".account.lock", wait=False):
        options = login_options(body, load_config(server.root).get("sync", SYNC_DEFAULTS))
        attempt = {}
        with server.browser_login_lock:
            server.pending_browser_login = attempt
        reply = SyncClient(options).start_browser_login()
        with server.browser_login_lock:
            if server.pending_browser_login is not attempt:
                return dict(ok=False, error="已取消登录。")
            server.pending_browser_login = None
            if not reply["ok"]:
                return reply
            key, code, secret = reply.get("loginId"), reply.get("userCode"), reply.get("pollSecret")
            ttl = reply.get("expiresIn")
            # An untrusted server cannot choose another origin, protocol or query for the system browser.
            if (not isinstance(key, str) or not re.fullmatch(r"[\w-]{32}", key, re.ASCII)
                    or reply.get("authorizePath") != "/?authorize=" + key
                    or not isinstance(code, str) or not re.fullmatch(r"[A-HJ-NP-Z2-9]{4}-[A-HJ-NP-Z2-9]{4}", code)
                    or not isinstance(secret, str) or not re.fullmatch(r"[\w-]{43}", secret, re.ASCII)
                    or type(ttl) is not int or not 0 < ttl <= 300):
                return dict(ok=False, error="服务器未返回有效的网页登录请求。")
            attempt.update(select(options, ("serverUrl", "deviceId", "deviceName")), loginId=key, pollSecret=secret,
                           importAll=body.get("importAll", True), expiresAt=time.time() + ttl)
            server.pending_browser_login = attempt
            return dict(ok=True, loginId=key, userCode=code, serverUrl=options["serverUrl"], expiresIn=ttl,
                        authorizeUrl=options["serverUrl"] + reply["authorizePath"])


def poll_browser_login(server, body):
    if body.keys() != {"loginId"} or not isinstance(body["loginId"], str):
        raise ValueError("请提供登录请求编号。")
    with exclusive(server.root / ".account.lock", wait=False):
        with server.browser_login_lock:
            pending = server.pending_browser_login
            if not pending or pending["loginId"] != body["loginId"]:
                return dict(ok=True, status="expired")
            if pending["expiresAt"] <= time.time():
                server.pending_browser_login = None
                return dict(ok=True, status="expired")
        previous = load_config(server.root).get("sync", SYNC_DEFAULTS)
        options = normalize_sync(dict(select(pending, ("serverUrl", "deviceId", "deviceName")),
                                      enabled=True, timeoutSeconds=previous["timeoutSeconds"]))
        reply = SyncClient(options).poll_browser_login(pending)
        with server.browser_login_lock:
            cancelled = server.pending_browser_login is not pending
            if not cancelled and reply.get("status") != "pending":
                server.pending_browser_login = None
        if cancelled:
            if reply.get("status") == "approved" and valid_device_token(reply.get("token")):
                SyncClient(dict(options, token=reply["token"]), timeout=3).account("logout", {})
            return dict(ok=True, status="expired")
        if not reply["ok"]:
            return reply
        status = reply.get("status")
        if status in ("pending", "denied", "expired"):
            return dict(ok=True, status=status)
        if status != "approved":
            return dict(ok=False, error="服务器返回了无效的登录状态。")
        result = finish_login(server.root, previous, options, reply, pending["importAll"])
        if result["ok"]:
            result["status"] = "approved"
        return result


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
                    mainBranch=remote["mainBranch"], repoPath="", syncEnabled=True,
                    repoFingerprint=remote.get("repoFingerprint", ""))
        _time(response["serverTime"])
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
        return dict(ok=False, error="远端项目快照无效。")
    with exclusive(root / ".config.lock"):
        current = load_config(root)
        if settings["sync"] != current.get("sync"):
            raise ValueError("同步配置已更改。")
        if not current["projects"]:
            current["defaultProjectId"] = project_id
        if any(p["id"] == project_id for p in current["projects"]):
            raise ValueError("本机已有该项目。")
        current["projects"].append(item)
        board = Board(root, current, project=project_id)
        with exclusive(board.state_lock):
            if board.path.exists():
                raise ValueError("此 ID 已有保留数据。")
            board.save_synced_state(state, response["serverTime"], remote_version=response["merged"].get("versionToken"))
            save_config(root, current)
    if expected_sync is None:
        for bound in auto_bind_projects(root):
            if bound.id == project_id:
                item = bound.config
            if bound.sync_enabled:
                sync_project(bound)
    return dict(ok=True, project=item, projectId=project_id)


class BackgroundSync:
    """Coalesce overlapping requests into one trailing push per local project."""
    def __init__(self, changed=None):
        self.lock = threading.Lock()
        self.pending = {}
        self.changed = changed
        self.closed = False
        self.workers = set()

    def submit(self, board, *, pull_only=False):
        if not board.sync_enabled:
            return
        with self.lock:
            if self.closed:
                return
            if board.id in self.pending:
                previous = self.pending[board.id]
                self.pending[board.id] = (board, pull_only and (not previous or previous[1]))
                return
            self.pending[board.id] = (board, pull_only)
            worker = threading.Thread(target=self._run, args=(board,), daemon=True)
            self.workers.add(worker)
            worker.start()

    def close(self):
        with self.lock:
            self.closed = True
            workers = list(self.workers)
        for worker in workers:
            worker.join(timeout=6)

    def _run(self, board):
        while True:
            with self.lock:
                request = self.pending[board.id]
                if not request or self.closed:
                    self.pending.pop(board.id)
                    self.workers.discard(threading.current_thread())
                    return
                board, pull_only = request
                self.pending[board.id] = None
            result = sync_project(board, timeout=5, pull_only=pull_only)
            if self.changed and not self.closed and not result.get("unchanged"):
                self.changed(board.id)

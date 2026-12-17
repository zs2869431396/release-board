"""Release Board MCP over UTF-8 stdio. stdout is exclusively for JSON-RPC frames."""
import argparse
import json
import sys
from pathlib import Path

from scanner import ScanError
from state_store import (APP_VERSION, Board, Busy, Locked, PRIORITY, REQ_FIELDS, REQ_STATUS, STATUS,
                         branch_key, default_data_root, find_requirement, safe, view)

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TEXT = {"type": "string"}
BOOL = {"type": "boolean"}
SCOPE = {
    "project": dict(TEXT, description="Configured project ID. Omit both selectors only for the default project."),
    "repoPath": dict(TEXT, description="Absolute path inside the current repository or a linked worktree."),
}
FORCE = dict(BOOL, description="Only with explicit user authorization. Preserves user locks.")
SESSIONS = {"type": "array", "items": {
    "type": "object", "additionalProperties": False,
    "properties": {k: TEXT for k in ("agent", "sessionTitle", "sessionId", "branch", "status", "updatedAt",
                                      "deviceName", "environmentId")},
    "anyOf": [{"required": ["sessionId"]}, {"required": ["sessionTitle"]}],
}}


def tool(name, description, properties, required=()):
    schema = dict(type="object", properties={**SCOPE, **properties}, additionalProperties=False,
                  required=list(required))
    return dict(name=name, description=description, inputSchema=schema)


TOOLS = [
    tool("board_context", "At session start or handoff, pass repoPath to read open work, unmerged branches, "
         "pending releases, reminders and recent sessions for this project. Register a local repository "
         "in Release Board or with board_cli.py project-add before the first call.", {}),
    tool("board_req_upsert", "Create a requirement with title, or update by id when work changes. Include session "
         "metadata on handoff. Omit unchanged or locked fields.", {
             "id": TEXT, **{k: dict(TEXT, maxLength=limit) for k, limit in REQ_FIELDS.items()},
             "status": dict(TEXT, enum=list(REQ_STATUS)), "priority": dict(TEXT, enum=list(PRIORITY)),
             "force": FORCE}),
    tool("board_branch_upsert", "When a branch is created or its purpose changes, update its summary, status "
         "or note. Omit unchanged or locked fields.", {
             "branch": TEXT, "summary": TEXT, "status": dict(TEXT, enum=list(STATUS)), "note": TEXT,
             "force": FORCE}, ("branch",)),
    tool("board_sessions_sync", "When sessions start or resume, merge their IDs, titles, branches and status. "
         "Use ISO 8601 updatedAt when importing earlier sessions.", {"sessions": SESSIONS}, ("sessions",)),
    tool("board_sync", "After commits, merges or releases, refresh Git and optional Azure facts and regenerate "
         "configured Markdown. Set fetch=false for local refs only.", {"fetch": BOOL, "includeAzure": BOOL}),
]
SCHEMAS = {item["name"]: item["inputSchema"] for item in TOOLS}


def context(model):
    result = {k: model.get(k) for k in ("projectId", "projectName", "versionToken", "syncedAt",
                                         "reminders", "recentSessions", "needsSummary")}
    result["requirements"] = [r for r in model["requirements"] if r["status"] in ("todo", "doing", "testing")]
    for group in ("myUnmergedBranches", "teamUnmergedBranches"):
        result[group] = [{k: v for k, v in b.items() if k != "commits"} for b in model[group]]
    items = [{k: v for k, v in item.items() if k != "commits"} for item in model["prodItems"]]
    result["pendingProd"] = dict(itemCount=len(items), commitCount=model.get("prodRawCount"),
                                 items=items, baseline=model.get("prod"), qa=model.get("qa"))
    result["warnings"] = model.get("warnings", [])
    result["deviceSnapshots"] = {
        key: dict(deviceId=key, deviceName=snapshot["deviceName"], syncedAt=snapshot["syncedAt"],
                  qaHead=snapshot.get("qaHead"), mainHead=snapshot.get("mainHead"),
                  branches=[row.get("key", row.get("name")) for row in snapshot["branches"]],
                  pendingProdCount=len(snapshot["pendingProd"]))
        for key, snapshot in model.get("deviceSnapshots", {}).items()
    }
    return result


def call_tool(name, arguments, *, root=None):
    schema = SCHEMAS[name]
    args = arguments.copy()
    if not args.keys() >= set(schema["required"]) or args.keys() - schema["properties"].keys():
        raise ValueError("缺少必填字段或含有未知参数。")
    for key, value in args.items():
        spec = schema["properties"][key]
        if type(value) is not {"string": str, "boolean": bool, "array": list}[spec["type"]]:
            raise ValueError(f"{key} 参数类型无效。")
    board = Board(root, project=args.pop("project", None), repo_path=args.pop("repoPath", None))
    if name == "board_context":
        return context(view(board.read()))
    result = mutate(board, name, args)
    if board.sync_enabled:
        from sync_engine import sync_project

        synced = sync_project(board, timeout=5)
        if synced["ok"] and name == "board_sync":
            return context(view(board.read()))
        if synced["ok"] and name == "board_sessions_sync":
            result["recentSessions"] = board.read()["recentSessions"]
    return result


def mutate(board, name, args):
    if name == "board_sync":
        return context(board.sync(fetch=args.get("fetch", True), include_azure=args.get("includeAzure", True)))
    if name == "board_sessions_sync":
        model = board.sync_sessions(args["sessions"])
        return dict(projectId=board.id, recentSessions=model["recentSessions"])
    force = args.pop("force", False)
    if name == "board_req_upsert":
        key = args.pop("id", None)
        if key is None:
            row = board.create_requirement(args, by="ai")["requirements"][-1]
        else:
            row = find_requirement(board.update_requirement(key, args, by="ai", force=force), key)
        return dict(row, projectId=board.id)
    key = args.pop("branch")
    model = board.annotate("branches", key, args, by="ai", force=force)
    return dict(projectId=board.id, branch=branch_key(model, key), versionToken=model["versionToken"], **args)


def scrub(value):
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return safe(value) if isinstance(value, str) else value


def error(request_id, code, message):
    return dict(jsonrpc="2.0", id=request_id, error=dict(code=code, message=message))


def dispatch(request, *, root=None):
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
            or ("id" in request and type(request["id"]) not in (int, str))):
        return error(None, -32600, "Invalid Request")
    if "id" not in request:
        # notifications/initialized and other notifications have no reply or write side effects.
        return None
    method, request_id = request["method"], request["id"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return error(request_id, -32602, "Invalid params")
    if method == "initialize":
        version = params.get("protocolVersion")
        result = dict(protocolVersion=version if version in VERSIONS else VERSIONS[0],
                      capabilities={"tools": {}}, serverInfo=dict(name="release-board", version=APP_VERSION))
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in SCHEMAS or not isinstance(arguments, dict):
            return error(request_id, -32602, "Unknown tool or invalid arguments")
        try:
            data = scrub(call_tool(name, arguments, root=root))
            result = dict(content=[dict(type="text", text=json.dumps(data, ensure_ascii=False))],
                          structuredContent=data, isError=False)
        except (Busy, Locked, ScanError, ValueError, OSError) as exc:
            message = "本机文件读写失败。" if isinstance(exc, OSError) and exc.filename else safe(str(exc))
            result = dict(isError=True, content=[dict(type="text", text=message)])
    else:
        return error(request_id, -32601, "Method not found")
    return dict(jsonrpc="2.0", id=request_id, result=result)


def read_frame(stream, first):
    if not first.lower().startswith((b"content-length:", b"content-type:")):
        return first, False
    length = None
    line = first
    while line.strip():
        key, value = line.split(b":", 1)
        if key.lower() == b"content-length":
            if length is not None or not value.strip().isdigit():
                raise ValueError("Invalid Content-Length")
            length = int(value)
        line = stream.readline()
        if not line:
            raise ValueError("Incomplete header")
    if length is None:
        raise ValueError("Missing Content-Length")
    payload = stream.read(length)
    if len(payload) != length:
        raise ValueError("Incomplete message")
    return payload, True


def main(argv=None):
    parser = argparse.ArgumentParser(description="Release Board MCP")
    parser.add_argument("--data-dir", type=Path, help="指定看板配置与项目数据目录")
    directory = parser.parse_args(argv).data_dir
    root = directory.expanduser().resolve() if directory else default_data_root()
    source, target = sys.stdin.buffer, sys.stdout.buffer
    while first := source.readline():
        if not first.strip():
            continue
        try:
            payload, framed = read_frame(source, first)
        except (ValueError, OverflowError):
            # A broken length leaves no reliable way to locate the next frame.
            print("Malformed MCP frame", file=sys.stderr)
            return 1
        try:
            request = json.loads(payload.decode("utf-8"))
        except (ValueError, RecursionError):
            response = error(None, -32700, "Parse error")
        else:
            try:
                response = dispatch(request, root=root)
            except Exception as exc:
                # Isolate unexpected tool failures without logging user data or secrets.
                print("MCP request failed:", type(exc).__name__, file=sys.stderr)
                response = error(None if not isinstance(request, dict) else request.get("id"), -32603, "Internal error")
        if response is None:
            continue
        data = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if framed:
            target.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
        else:
            target.write(data + b"\n")
        target.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

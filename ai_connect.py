"""Local-only, opt-in MCP registration. Never send client settings to the renderer."""
import json
import os
import re
import shutil
import threading
import tomllib
from pathlib import Path

from state_store import atomic_write

SERVER = "release-board"
CLIENTS = {"t3": "T3 Code", "codex": "Codex", "claude": "Claude Code"}
_lock = threading.Lock()


def config_paths(home=None):
    override = home or os.environ.get("RELEASE_BOARD_AI_HOME")
    base = Path(override or Path.home())
    t3 = base / ".t3" / "userdata"
    codex = base / ".codex"
    if not override:
        t3 = Path(os.environ.get("T3_USERDATA_DIR") or t3)
        codex = Path(os.environ.get("CODEX_HOME") or codex)
    return dict(t3=t3 / "settings.json", codex=codex / "config.toml", claude=base / ".claude.json")


def _definition(client, info, root):
    spec = dict(command=info["pythonPath"], args=[info["scriptPath"], "--data-dir", str(root)])
    if client == "t3":
        return dict(enabled=True, transport=dict(type="stdio", **spec, env=[]))
    if client == "claude":
        spec["type"] = "stdio"
    return spec


def _t3_transport(entry):
    transport = entry.get("transport") if isinstance(entry, dict) else None
    return transport if isinstance(transport, dict) else {}


def _configuration(client, path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("配置文件不能是链接。")
    original = path.read_bytes() if path.exists() else None
    text = (original or b"").decode("utf-8-sig")
    value = (tomllib.loads(text) if client == "codex" else json.loads(text)) if text.strip() else {}
    key = "mcp_servers" if client == "codex" else "mcpServers"
    if not isinstance(value, dict) or not isinstance(value.setdefault(key, {}), dict):
        raise ValueError("无法识别 MCP 配置。")
    return original, text, value, value[key]


def clients(root, info, *, home=None):
    result = []
    for client, path in config_paths(home).items():
        directory = path.parent / ".claude" if client == "claude" else path.parent
        installed = path.is_file() or directory.is_dir()
        if not (home or os.environ.get("RELEASE_BOARD_AI_HOME")):
            installed = installed or bool(shutil.which(client))
        try:
            current = _configuration(client, path)[3].get(SERVER)
        except (ValueError, OSError, RecursionError):
            current = None
        spec = _definition(client, info, root)
        if client == "t3":
            transport = _t3_transport(current)
            stdio = transport.get("type") == "stdio"
            enabled = isinstance(current, dict) and current.get("enabled") is True
            # Legacy flat entries need reconnecting. The user's env does not affect command matching.
            connected = enabled and (stdio or bool(current.get("command")))
            up_to_date = (enabled and stdio and transport.get("command") == spec["transport"]["command"]
                          and transport.get("args") == spec["transport"]["args"])
        else:
            connected = isinstance(current, dict) and current.get("enabled", True) is True
            up_to_date = connected and all(current.get(k) == v for k, v in spec.items())
        result.append(dict(id=client, name=CLIENTS[client], installed=installed, connected=connected,
                           upToDate=up_to_date, configPath=str(path)))
    return dict(ok=True, clients=result, prompt=info["prompt"])


def _codex_text(text, value, spec):
    # Preserve unrelated TOML (including comments and formatting) byte for byte.
    newline = "\r\n" if "\r\n" in text else "\n"
    block = newline.join(("[mcp_servers.release-board]",
                          "command = " + json.dumps(spec["command"], ensure_ascii=False),
                          "args = " + json.dumps(spec["args"], ensure_ascii=False), ""))
    header = re.compile(r"""(?m)^[ \t]*\[[ \t]*(?:mcp_servers|"mcp_servers"|'mcp_servers')[ \t]*\.[ \t]*
                         (?:release-board|"release-board"|'release-board')[ \t]*\][ \t]*(?:\#.*)?\r?$""", re.X)
    match = header.search(text)
    if match:
        following = re.search(r"(?m)^[ \t]*\[", text[match.end():])
        end = match.end() + following.start() if following else len(text)
        result = text[:match.start()] + block + newline + text[end:]
    else:
        result = text + (newline * 2 if text else "") + block
    # A false header in a multiline string, dotted keys or an unsupported table
    # must fail closed before either the backup or the original is touched.
    if tomllib.loads(result) != value:
        raise ValueError("无法安全更新 Codex 配置。")
    return result


def connect(root, info, selected=None, *, home=None):
    with _lock:
        status = clients(root, info, home=home)["clients"]
        if selected is None:
            selected = [row["id"] for row in status if row["installed"]]
        if not isinstance(selected, list) or not all(isinstance(k, str) and k in CLIENTS for k in selected):
            raise ValueError("请选择有效的 AI 客户端。")
        paths = config_paths(home)
        plans = []
        for row in status:
            client = row["id"]
            if client not in selected or row["upToDate"]:
                continue
            path = paths[client]
            try:
                original, text, value, servers = _configuration(client, path)
                spec = _definition(client, info, root)
                if client == "t3":
                    spec["transport"]["env"] = _t3_transport(servers.get(SERVER)).get("env") or []
                servers[SERVER] = spec
                result = (_codex_text(text, value, spec) if client == "codex"
                          else json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            except (ValueError, OSError, RecursionError):
                raise ValueError(f"{CLIENTS[client]} 配置无法安全解析，请检查后重试。") from None
            plans.append((path, original, result))
        for path, original, result in plans:
            path.parent.mkdir(parents=True, exist_ok=True)
            if (path.read_bytes() if path.exists() else None) != original:
                raise ValueError("配置刚刚发生变化，请重试。")
            if original is not None:
                atomic_write(path.with_name(path.name + ".bak"), original.decode("utf-8"))
            atomic_write(path, result)
    return clients(root, info, home=home)

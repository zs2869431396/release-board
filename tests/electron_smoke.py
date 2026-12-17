"""Install, exercise and uninstall the real Windows desktop in a disposable directory."""
import argparse
import filecmp
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import uuid
import winreg
from zipfile import ZipFile

from state_store import save_config, write_json
from tests.edge_smoke import sample_board
from tests.setup_smoke import SETUP, free_port, ready, registration, request, shortcuts

# electron-builder derives the install and uninstall keys from this namespace and the app ID.
GUID = str(uuid.uuid5(uuid.UUID("50e065bc-3134-11e6-9bab-38c9862bdaf3"), "io.github.releaseboard.desktop"))
WINDOWS = Path(os.environ["SystemRoot"])
SYSTEM = WINDOWS / "System32"


def registered():
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for prefix in ("Software", r"Software\Microsoft\Windows\CurrentVersion\Uninstall"):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(hive, prefix + "\\" + GUID, access=winreg.KEY_READ | view):
                        return True
                except FileNotFoundError:
                    pass
    return False


def processes(env):
    script = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
              "Get-Process -Name 'Release Board','electron','python','pythonw' -ErrorAction SilentlyContinue | "
              "ForEach-Object { $_.Path }; exit 0")
    output = subprocess.check_output([SYSTEM / "WindowsPowerShell/v1.0/powershell.exe", "-NoProfile",
                                      "-NonInteractive", "-Command", script], creationflags=subprocess.CREATE_NO_WINDOW,
                                     env=env, timeout=15)
    return [Path(p) for p in output.decode("utf-8").splitlines() if p]


def check_payload(resources):
    backend, runtime = resources / "backend", resources / "runtime/python"
    names = {"assets/app.ico", "LICENSE", "server.py", "sync_server.py", "sync_engine.py", "scanner.py",
             "state_store.py", "ai_connect.py", "updater.py", "mcp_server.py", "board_cli.py", "static/board.js", "static/board.css", "static/index.html"}
    if (backend / "defaults.json").exists():
        names.add("defaults.json")
    assert {p.relative_to(backend).as_posix() for p in backend.rglob("*") if p.is_file()} == names
    for name in names:
        assert filecmp.cmp(backend / name, SETUP.parents[1] / name, shallow=False), name
    with ZipFile(SETUP.parent / ".cache/python-3.12.10-embed-amd64.zip") as archive:
        assert {p.name for p in runtime.iterdir()} == set(archive.namelist())
        for name in archive.namelist():
            if name != "python312._pth":
                assert (runtime / name).read_bytes() == archive.read(name), name
    assert (runtime / "python312._pth").read_text("ascii").splitlines() == ["python312.zip", ".", r"..\..\backend"]
    assert all(p.name not in ("config.json", "state.json", "data", "__pycache__", ".env") and p.suffix != ".lock"
               for p in resources.rglob("*"))
    print("Installed backend and Python match the source allowlist and pinned archive.", flush=True)


def prepare_workspace(root, resources, env):
    data = root / "workspace"
    data.mkdir()
    port = free_port()
    credentials = dict(username="Demo", password=secrets.token_urlsafe())
    board = sample_board(data)
    # Leave room for the live sync's recent sessions in the 760px overview.
    state = board.read()
    facts = state["facts"]
    facts["myUnmergedBranches"] = facts["myUnmergedBranches"][:3] + facts["myUnmergedBranches"][-1:]
    facts["prodItems"] = facts["prodItems"][:2] + facts["prodItems"][-1:]
    facts["prodRawCount"] = len(facts["prodItems"])
    write_json(board.path, state)
    save_config(data, dict(board.settings, port=port))
    running = []

    def start(script, **options):
        process = subprocess.Popen([resources / "runtime/python/python.exe", resources / "backend" / script],
                                   cwd=root, env={**env, **options}, creationflags=subprocess.CREATE_NO_WINDOW,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        running.append(process)
        return process

    try:
        server = start("server.py", RELEASE_BOARD_DATA_DIR=str(data))
        assert ready(server, port)["pid"] == server.pid
        remote = free_port()
        cloud = start("sync_server.py", HOST="127.0.0.1", PORT=str(remote), SYNC_TOKEN="",
                      DATA_DIR=str(root / "cloud"), ADMIN_USERNAME="", ADMIN_PASSWORD="")
        assert ready(cloud, remote, "/api/auth/status")["setupRequired"]
        token = request(remote, "/api/auth/setup", dict(credentials, issueToken=True))["token"]
        request(remote, "/api/projects", dict(id="library", name="素材库"), token)
        request(remote, "/api/requirements", dict(title="整理素材标签"), token)
        result = request(port, "/api/sync/login", dict(credentials, serverUrl=f"http://127.0.0.1:{remote}",
                                                       deviceName="开发笔记本"))
        assert result["ok"] and result["imported"] == 1
        assert request(port, "/api/state?project=library")["requirements"][0]["title"] == "整理素材标签"
        request(port, "/api/sync/config", dict(projects={"demo-app": True}))
        assert request(port, "/api/sync/now", dict(project="demo-app"))["ok"]
        print("Local sync_server, account login, import and sample project sync OK.", flush=True)
        return data, port
    finally:
        for process in running:
            process.terminate()
            process.wait(timeout=10)


def check_mcp(port, resources, data, env):
    info = request(port, "/api/mcp-info")
    python = resources / "runtime/python/python.exe"
    script = resources / "backend/mcp_server.py"
    assert info["command"] == f'"{python}" "{script}" --data-dir "{data}"'
    messages = [
        dict(id=1, method="initialize", params=dict(protocolVersion="2025-03-26", capabilities={},
                                                   clientInfo=dict(name="smoke", version="1"))),
        dict(method="notifications/initialized"), dict(id=2, method="tools/list"),
        dict(id=3, method="tools/call", params=dict(name="board_context", arguments=dict(project="demo-app")))
    ]
    frames = b"".join(json.dumps(dict(jsonrpc="2.0", **m)).encode() + b"\n" for m in messages)
    result = subprocess.run(info["command"], cwd=data, env=env, input=frames, capture_output=True,
                            check=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    replies = {r["id"]: r["result"] for r in map(json.loads, result.stdout.splitlines())}
    assert replies[1]["protocolVersion"] == "2025-03-26"
    assert {tool["name"] for tool in replies[2]["tools"]} == {
        "board_context", "board_sync", "board_req_upsert", "board_branch_upsert", "board_sessions_sync"}
    assert replies[3]["structuredContent"]["projectId"] == "demo-app"
    print("Exact /api/mcp-info command: initialize, tools/list (5), board_context OK.", flush=True)


def capture(app, env, data, screenshots, size, port=None):
    png = screenshots / f"electron-real-{data.name}-{size}.png"
    diagnostics = Path(str(png) + ".json")
    child_env = dict(env, RELEASE_BOARD_DATA_DIR=str(data), RELEASE_BOARD_ALLOW_MULTI="1",
                     RELEASE_BOARD_CLOSE_QUITS="1", RELEASE_BOARD_WINDOW_SIZE=size,
                     RELEASE_BOARD_CAPTURE_PNG=str(png))
    started = time.time_ns()
    proc = subprocess.Popen([app / "Release Board.exe", f"--user-data-dir={data / 'browser'}"],
                            cwd=data, env=child_env)
    try:
        if port:
            assert ready(proc, port)["defaultProjectId"] == "demo-app"
            check_mcp(port, app / "resources", data, env)
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            subprocess.run([SYSTEM / "taskkill.exe", "/PID", str(proc.pid), "/T", "/F"], timeout=10, check=True)
    assert png.stat().st_mtime_ns >= started and diagnostics.stat().st_mtime_ns >= started
    width, height = map(int, size.split("x"))
    assert struct.unpack(">II", png.read_bytes()[16:24]) == (width, height)
    stats = json.loads(diagnostics.read_text("utf-8"))
    assert stats["isElectron"] is True and stats["electron"] == "43.2.0" and stats[data.name], stats
    assert stats["scrollHeight"] <= stats["clientHeight"] == height, stats
    assert stats["scrollWidth"] <= stats["clientWidth"] == width, stats
    assert stats["contentFits"], stats
    state = json.loads((data / "window-state.json").read_text("utf-8"))
    assert (state["width"], state["height"], state["maximized"]) == (width, height, False), state
    assert not any(p.is_relative_to(app) for p in processes(env)), "Packaged child process still running"
    print(png, stats, "exit=0, no remaining children", flush=True)


def run(root, screenshots):
    path = os.pathsep.join(map(str, [SYSTEM, WINDOWS]))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RELEASE_BOARD_", "ELECTRON_", "PYTHON"))}
    env.update(PATH=path, TEMP=str(root), TMP=str(root), PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    assert not shutil.which("python.exe", path=path)
    print("Child PATH =", path, flush=True)
    app = root / "app"
    uninstall = app / "Uninstall Release Board.exe"
    menu = Path(env["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Release Board.lnk"
    cache = Path(env["LOCALAPPDATA"]) / "release-board-updater"
    before = registration(), shortcuts()
    if registered() or menu.exists() or cache.exists() or any(p.name == "Release Board.exe" for p in processes(env)):
        raise RuntimeError("Use a test account without an existing Electron installation or running Release Board.")
    installed_link = None
    try:
        # The v1 desktop shortcut shares the v2 name. Neither setup nor uninstall may touch it.
        subprocess.run([SETUP, "/S", "--currentuser", "--no-desktop-shortcut", f"/D={app}"],
                       check=True, timeout=120, env=env, cwd=root)
        installed_link = menu.read_bytes()
        assert uninstall.is_file() and registered() and before == (registration(), shortcuts())
        check_payload(app / "resources")
        first = root / "onboarding"
        first.mkdir()
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            config = dict(port=occupied.getsockname()[1], projects=[], sync=dict(deviceName="开发笔记本"))
            write_json(first / "config.json", config)
            capture(app, env, first, screenshots, "860x560")
            assert json.loads((first / "config.json").read_text("utf-8")) == config
        workspace, port = prepare_workspace(root, app / "resources", env)
        capture(app, env, workspace, screenshots, "1160x760", port)
        check_payload(app / "resources")
    finally:
        if uninstall.is_file():
            subprocess.run([uninstall, "/S", "--keep-shortcuts"], check=True, timeout=90, env=env, cwd=root)
            deadline = time.monotonic() + 60
            while (uninstall.exists() or registered()) and time.monotonic() < deadline:
                time.sleep(.2)
            # The temporary NSIS process can leave the empty installation directory on Windows.
            if app.is_dir() and not any(app.iterdir()):
                app.rmdir()
        if installed_link and menu.exists() and menu.read_bytes() == installed_link:
            menu.unlink()
        copy = cache / "installer.exe"
        if copy.is_file() and filecmp.cmp(copy, SETUP, shallow=False):
            copy.unlink()
        if cache.is_dir() and not any(cache.iterdir()):
            cache.rmdir()
        assert not app.exists() and not registered() and not menu.exists() and not cache.exists()
        assert before == (registration(), shortcuts())
        print("Silent uninstall, registry, cache and original shortcuts OK.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--temp-dir", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--screenshots", type=Path, default=SETUP.parent / "verify-v2-electron")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="rb-electron-smoke-", dir=args.temp_dir.resolve()) as directory:
        test_root = Path(directory).resolve()
        assert test_root.parent == args.temp_dir.resolve() and test_root.name.startswith("rb-electron-smoke-")
        run(test_root, args.screenshots.resolve())
    assert not test_root.exists()
    print("Temporary directory removed.")

"""Exercise the real per-user NSIS package in a disposable Windows directory."""
import argparse
import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import winreg
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

SETUP = Path(__file__).resolve().parents[1] / "dist" / "Release-Board-Setup.exe"
APP_KEY = r"Software\Release-Board"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Release-Board"


def registration():
    def value(key, name):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, access=winreg.KEY_READ | winreg.KEY_WOW64_32KEY) as k:
                return winreg.QueryValueEx(k, name)[0]
        except FileNotFoundError:
            return None

    return value(APP_KEY, "InstallDir"), value(UNINSTALL_KEY, "UninstallString")


def shortcuts():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                        r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
        desktop = Path(os.path.expandvars(winreg.QueryValueEx(key, "Desktop")[0]))
    menu = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Release Board"
    paths = [desktop / "Release Board.lnk", *menu.glob("*.lnk")]
    return {p: p.read_bytes() for p in paths if p.exists()}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(port, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as connection:
        connection.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        assert response.status == 200, (path, response.status)
        return json.load(response)


def ready(process, port, path="/api/health", token=None):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if process:
            assert process.poll() is None, (process.args[0], process.returncode)
        try:
            return request(port, path, token=token)
        except OSError:
            time.sleep(.1)
    raise TimeoutError(path)


def verify_launcher(app, port, env, options):
    from tests.edge import edge

    system = Path(os.environ["SystemRoot"]) / "System32"
    # Hold the disposable profile in headless mode so no interactive browser window appears.
    with edge(app / "edge-profile") as page:
        subprocess.run([system / "wscript.exe", app / "launch.vbs"], env=env, timeout=15, check=True, **options)
        pid = ready(None, port)["pid"]
        output = subprocess.check_output([system / "WindowsPowerShell/v1.0/powershell.exe", "-NoProfile",
                                          "-NonInteractive", "-Command", f"(Get-Process -Id {pid}).Path"],
                                         env=env, timeout=20, **options)
        assert Path(output.decode().strip()) == app / "runtime/python/pythonw.exe"
        # Headless Edge ignores --app requests from another process. Navigate to the launched server.
        page.open(f"http://127.0.0.1:{port}/")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if page.evaluate("document.getElementById('projectSelect')?.value === 'sample'"):
                print("launch.vbs started embedded pythonw, headless Edge loaded the installed board OK", flush=True)
                return
            time.sleep(.25)
        raise TimeoutError("Edge did not load the installed board")


def run_smoke(root, test_launcher):
    app = root / "app"
    runtime = app / "runtime/python"
    python = runtime / "python.exe"
    pythonw = runtime / "pythonw.exe"
    config = app / "config.json"
    uninstaller = app / "Uninstall.exe"
    windows = Path(os.environ["SystemRoot"])
    path = os.pathsep.join(map(str, (windows / "System32", windows)))
    env = dict(os.environ, PATH=path, TEMP=str(root), TMP=str(root))
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(key, None)
    assert not shutil.which("python.exe", path=path)
    print("Child PATH =", path, flush=True)
    options = dict(cwd=root, creationflags=subprocess.CREATE_NO_WINDOW)
    install = [SETUP, "/S", "/NOSHORTCUT", f"/D={app}"]
    before = registration()
    links = shortcuts()
    processes = []
    gui = None

    def start(exe, script, **extra):
        proc = subprocess.Popen([exe, script], env={**env, **extra}, **options)
        processes.append(proc)
        return proc

    try:
        subprocess.run(install, env=env, check=True, timeout=90, **options)
        assert python.is_file() and pythonw.is_file() and uninstaller.is_file()
        assert not any(p.name in ("config.json", "data", "state.json", ".env", "edge-profile") for p in app.rglob("*"))
        assert r"..\.." in (runtime / "python312._pth").read_text("ascii").splitlines()
        assert shortcuts() == links
        assert registration() == (before if before[0] else (str(app), f'"{uninstaller}"'))
        print("Silent install, clean payload, registration and shortcuts OK", flush=True)

        port = free_port()
        config.write_text(json.dumps(dict(port=port, projects=[])), "utf-8")
        local = start(python, app / "server.py")
        assert ready(local, port)["pid"] == local.pid
        assert request(port, "/api/state")["empty"]
        info = request(port, "/api/mcp-info")
        assert info["pythonPath"] == str(python) and info["scriptPath"] == str(app / "mcp_server.py")
        frame = json.dumps(dict(jsonrpc="2.0", id=1, method="tools/list")).encode() + b"\n"
        reply = subprocess.run([python, "-I", "-S", app / "mcp_server.py"], input=frame, capture_output=True,
                               env=env, check=True, timeout=20, **options)
        assert any(t["name"] == "board_context" for t in json.loads(reply.stdout)["result"]["tools"])
        print("Health, empty state, MCP paths and isolated stdio tools/list OK", flush=True)

        remote = free_port()
        credentials = dict(username="Demo", password=secrets.token_urlsafe())
        cloud = start(python, app / "sync_server.py", HOST="127.0.0.1", PORT=str(remote),
                      DATA_DIR=str(root / "remote"), SYNC_TOKEN="", ADMIN_USERNAME="", ADMIN_PASSWORD="")
        assert ready(cloud, remote, "/api/auth/status")["setupRequired"]
        token = request(remote, "/api/auth/setup", dict(credentials, issueToken=True))["token"]
        request(remote, "/api/projects", dict(id="sample", name="示例"), token)
        request(remote, "/api/requirements", dict(title="导入验证"), token)
        result = request(port, "/api/sync/login", dict(credentials, serverUrl=f"http://127.0.0.1:{remote}"))
        assert result["ok"] and result["imported"] == 1
        assert request(port, "/api/state")["requirements"][0]["title"] == "导入验证"
        assert len(request(port, "/api/sync/devices")["devices"]) == 2
        cloud.terminate()
        cloud.wait(timeout=10)
        print("Live cloud login, project import and device list OK", flush=True)

        profile = app / "edge-profile" / "sentinel"
        profile.parent.mkdir()
        profile.write_bytes(b"preserve")
        preserved = {p: p.read_bytes() for p in (config, profile, app / "data/sample/state.json")}
        # A second, unrelated process with the same script name must survive both operations.
        other = root / "other"
        shutil.copytree(runtime, other)
        (other / "server.py").write_text("import time; time.sleep(240)", "ascii")
        unrelated = start(other / "python.exe", other / "server.py")
        subprocess.run(install, env=env, check=True, timeout=90, **options)
        assert local.wait(timeout=10) == 0 and unrelated.poll() is None
        assert all(p.read_bytes() == data for p, data in preserved.items())
        gui = start(pythonw, app / "server.py")
        assert ready(gui, port)["pid"] == gui.pid
        assert request(port, "/api/state")["projectId"] == "sample"
        print("In-place upgrade, graceful stop, data retention and pythonw OK", flush=True)
        if test_launcher:
            subprocess.run(install, env=env, check=True, timeout=90, **options)
            assert gui.wait(timeout=10) == 0
            verify_launcher(app, port, env, options)
    finally:
        try:
            if uninstaller.is_file():
                subprocess.run([uninstaller, "/S"], env=env, timeout=90, check=True, **options)
                # NSIS relaunches the uninstaller from a temporary copy on Windows.
                deadline = time.monotonic() + 60
                while uninstaller.exists() and time.monotonic() < deadline:
                    time.sleep(.2)
            assert not uninstaller.exists() and registration() == before and shortcuts() == links
            if gui:
                assert gui.wait(timeout=10) == 0 and unrelated.poll() is None
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=10)
    assert not (app / "runtime").exists()
    assert not (set(p.name for p in app.iterdir()) - {"config.json", "data", "edge-profile", ".config.lock"})
    assert all(p.read_bytes() == data for p, data in preserved.items())
    print("Uninstall removed program and runtime, kept private files and unrelated process OK", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--temp-dir", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--test-launcher", action="store_true", help="Also verify launch.vbs using headless Edge")
    args = parser.parse_args()
    parent = args.temp_dir.resolve()
    with tempfile.TemporaryDirectory(prefix="rb-exe-smoke-", dir=parent) as directory:
        root = Path(directory).resolve()
        assert root.parent == parent and root.name.startswith("rb-exe-smoke-")
        print("Isolated test root:", root, flush=True)
        run_smoke(root, args.test_launcher)
    assert not root.exists()
    print("Temporary directory removed.")


if __name__ == "__main__":
    main()

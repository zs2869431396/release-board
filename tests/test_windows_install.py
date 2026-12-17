"""Build and upgrade an extracted Windows release, always under a disposable root."""
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import unittest
import venv
from pathlib import Path
from zipfile import ZipFile

import sync_server
from sync_engine import SyncClient, login
from state_store import ROOT, Board, load_config, write_json


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "Windows PowerShell required")
class WindowsInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT, prefix=".release-test-")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.source = self.temp / "解压 目录"
        self.target = self.temp / "安装 目录"
        self.secret = secrets.token_hex()
        package = self.temp / "发行包.zip"
        self.powershell(ROOT / "scripts/build_package.ps1", "-OutputPath", package)
        with ZipFile(package) as archive:
            self.assertIsNone(archive.testzip())
            archive.extractall(self.source)

    def powershell(self, script, *args, success=True):
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                 "-File", script, *args], cwd=self.temp, capture_output=True, timeout=45)
        output = result.stdout + result.stderr
        self.assertFalse(self.secret.encode() in output, "Installer printed a private token")
        self.assertEqual(result.returncode == 0, success, output)
        return output

    def install(self, *args, success=True):
        return self.powershell(self.source / "scripts/install_windows.ps1", "-InstallDir", self.target,
                               "-NoShortcut", "-NoLaunch", *args, success=success)

    def test_package_manifest_and_private_file_exclusion(self):
        # Even unexpected files inside the public directories must stay out.
        shutil.copyfile(ROOT / "scripts/build_package.ps1", self.source / "scripts/build_package.ps1")
        for name in ("config.json", "defaults.json", "auth.json", "data/a/state.json", "cloud-data/projects.json", "edge-profile/cache",
                     "deploy/.env", "static/private.txt", "static/file.lock", "assets/__pycache__/temp.pyc"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.secret)
        package = self.temp / "clean.zip"
        self.powershell(self.source / "scripts/build_package.ps1", "-OutputPath", package)
        with ZipFile(package) as archive:
            expected = {"install.cmd", "launch.ps1", "launch.vbs", "install_shortcut.ps1", "server.py",
                        "sync_server.py", "sync_engine.py", "state_store.py", "scanner.py", "board_cli.py",
                        "mcp_server.py", "ai_connect.py", "updater.py", "config.example.json", "LICENSE", "README.md", "static/board.js",
                        "static/board.css", "static/index.html", "assets/app.ico", "scripts/install_windows.ps1",
                        "deploy/Dockerfile", "deploy/docker-compose.example.yml", "安装与多电脑同步说明.md"}
            self.assertCountEqual(archive.namelist(), expected)
            self.assertIn(b"install.cmd", archive.read("安装与多电脑同步说明.md"))
            self.assertFalse(any(self.secret.encode() in archive.read(name) for name in expected))

    def test_cloud_import_upgrade_and_failed_credentials(self):
        cloud = sync_server.create_server("localhost", 0, data_dir=self.temp / "remote", token=self.secret)
        thread = threading.Thread(target=cloud.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(cloud.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(cloud.shutdown)
        url = "http://%s:%d" % cloud.server_address
        project = cloud.store.create(dict(id="demo", name="演示项目"))
        cloud.store.edit(project, "POST", "/api/requirements/create", dict(title="已有的云端需求"))
        self.install("-DeviceName", "TestPC")
        credentials = dict(username="Demo", password=secrets.token_urlsafe(), serverUrl=url)
        self.assertTrue(login(self.target, credentials, setup=True)["ok"])
        out = self.install("-AutoImport")
        self.assertIn(b"mcp_server.py", out)
        config = load_config(self.target)
        self.assertEqual(config["sync"]["deviceName"], "TestPC")
        self.assertTrue(config["sync"]["enabled"])
        self.assertEqual(config["sync"]["username"], credentials["username"])
        self.assertNotIn(config["sync"]["token"].encode(), out)
        self.assertNotIn(credentials["password"].encode(), out)
        self.assertEqual(config["defaultProjectId"], "demo")
        board = Board(self.target)
        self.assertEqual(board.config["repoPath"], "")
        self.assertTrue(board.sync_enabled)
        self.assertEqual(board.read()["requirements"][0]["title"], "已有的云端需求")

        board.create_requirement(dict(title="尚未上传的本地需求"))
        state = board.path.read_bytes()
        config["projects"].append(dict(id="offline", name="保留项目", repoPath="", qaBranch="qa", mainBranch="main",
                                       syncEnabled=False))
        config["staleDays"] = 20
        write_json(self.target / "config.json", config)
        profile = self.target / "edge-profile" / "sample"
        profile.parent.mkdir()
        profile.write_bytes(b"existing")
        cloud.store.create(dict(id="extra", name="后续项目"))
        self.install("-Force", "-DeviceName", "第二台电脑", "-AutoImport")
        current = load_config(self.target)
        self.assertEqual([p["id"] for p in current["projects"]], ["demo", "offline", "extra"])
        self.assertEqual(current["projects"][:2], config["projects"])
        self.assertEqual(current["sync"]["deviceName"], "第二台电脑")
        self.assertEqual(current["sync"]["deviceId"], config["sync"]["deviceId"])
        self.assertEqual(current["staleDays"], 20)
        self.assertEqual(board.path.read_bytes(), state)
        self.assertEqual(profile.read_bytes(), b"existing")
        original = (self.target / "config.json").read_bytes()
        self.assertTrue(SyncClient(current["sync"]).account("logout", {})["ok"])
        self.install("-AutoImport", success=False)
        self.assertEqual((self.target / "config.json").read_bytes(), original)

    def test_offline_default_and_preferred_portable_interpreter(self):
        runtime = self.target / "runtime"
        venv.EnvBuilder(with_pip=False).create(runtime)
        shutil.copytree(runtime / "Scripts", runtime / "python")
        out = self.install("-DeviceName", "离线电脑")
        self.assertIn(b"runtime\\python\\python.exe", out)
        config = load_config(self.target)
        self.assertFalse(config["sync"]["enabled"])
        self.assertEqual(config["projects"], [])
        path = self.target / "config.json"
        original = path.read_bytes()
        self.install()
        self.assertEqual(path.read_bytes(), original)

    def test_cmd_entrypoint_uses_default_directory(self):
        profile = self.temp / "test profile"
        profile.mkdir()
        result = subprocess.run([self.source / "install.cmd", "-NoShortcut", "-NoLaunch"], cwd=self.temp,
                                env=dict(os.environ, USERPROFILE=str(profile)), stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        installed = profile / "Release-Board"
        self.assertTrue((installed / "launch.vbs").is_file())
        self.assertFalse(load_config(installed)["sync"]["enabled"])

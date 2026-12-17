"""Discover releases and stage verified Windows installers outside the application."""
import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from state_store import APP_VERSION
from sync_engine import NoRedirect

GITHUB_REPO = "zs2869431396/release-board"
GITHUB_LATEST = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
MAX_INSTALLER = 512 * 1024 * 1024


def semver(version):
    """SemVer precedence, ignoring build metadata and an optional release tag prefix."""
    match = re.fullmatch(r"v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
                         r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
                         version, re.ASCII)
    if not match:
        raise ValueError("版本号无效。")
    prerelease = match[4]
    parts = prerelease.split(".") if prerelease else []
    if any(p.isdigit() and len(p) > 1 and p.startswith("0") for p in parts):
        raise ValueError("版本号无效。")
    return (*map(int, match.groups()[:3]), not prerelease,
            tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts))


class AssetRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if url.scheme != "https" or url.netloc not in ("release-assets.githubusercontent.com",
                                                       "objects.githubusercontent.com", "github.com"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def get_json(url, token=None):
    headers = {"Accept": "application/json", "User-Agent": "Release-Board/" + APP_VERSION}
    if token:
        headers["Authorization"] = "Bearer " + token
    with build_opener(NoRedirect(), ProxyHandler({})).open(Request(url, headers=headers), timeout=5) as response:
        data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError
        return json.loads(data)


def github_release():
    info = get_json(GITHUB_LATEST)
    if info.get("draft") or info.get("prerelease"):
        return None
    prefix = f"https://github.com/{GITHUB_REPO}/releases/download/"
    assets = [a for a in info.get("assets", []) if a["name"].lower().endswith(".exe")
              and a["browser_download_url"].startswith(prefix)]
    asset = next((a for a in assets if "setup" in a["name"].lower()), assets[0] if assets else {})
    digest = (asset.get("digest") or "").removeprefix("sha256:")
    return dict(version=info["tag_name"], notes=info.get("body") or "", source="github",
                sha256=digest, url=asset.get("browser_download_url"), size=asset.get("size"))


def download(release, token=None):
    digest = release.get("sha256")
    if not digest or not re.fullmatch("[a-fA-F0-9]{64}", digest):
        raise ValueError("缺少有效的 SHA-256 校验值。")
    private = release["source"] == "server"
    headers = {"User-Agent": "Release-Board/" + APP_VERSION}
    if private:
        headers["Authorization"] = "Bearer " + token
    opener = build_opener(NoRedirect() if private else AssetRedirect(), ProxyHandler({}))
    sha = hashlib.sha256()
    size = 0
    path = None
    try:
        with opener.open(Request(release["url"], headers=headers), timeout=40) as response:
            with tempfile.NamedTemporaryFile(prefix="Release-Board-", suffix=".exe", delete=False) as file:
                path = Path(file.name)
                while chunk := response.read(256 * 1024):
                    size += len(chunk)
                    if size > MAX_INSTALLER:
                        raise ValueError("安装包过大。")
                    sha.update(chunk)
                    file.write(chunk)
        if not size or not hmac.compare_digest(sha.hexdigest(), digest.lower()):
            raise ValueError("安装包 SHA-256 校验失败，已取消更新。")
        if release.get("size") is not None and size != release["size"]:
            raise ValueError("安装包大小不符，已取消更新。")
        return path
    except BaseException:
        if path:
            path.unlink(missing_ok=True)
        raise


def launch(installer, executable):
    # Pass paths as data, never interpolate them into shell source. Start-Sleep
    # also works with detached stdin, where timeout.exe would immediately exit.
    script = """Start-Sleep -Seconds 2
$p = Start-Process -FilePath $env:RB_INSTALLER -ArgumentList '/S' -WindowStyle Hidden -Wait -PassThru
if ($p.ExitCode -eq 0) { Start-Process -FilePath $env:RB_RELAUNCH }
"""
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.Popen([str(powershell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
                     env=dict(os.environ, RB_INSTALLER=str(installer), RB_RELAUNCH=str(executable)),
                     cwd=installer.parent, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class UpdateManager:
    def __init__(self, executable=None):
        self.executable = executable
        self.check_lock = threading.Lock()
        self.install_lock = threading.Lock()
        self.github = None
        self.expires = 0

    def latest(self, sync):
        with self.check_lock:
            if sync.get("enabled") and sync.get("token") and sync.get("serverUrl"):
                base = sync["serverUrl"] + "/api/client/"
                try:
                    info = get_json(base + "latest", sync["token"])
                    if info.get("available") is True:
                        if not re.fullmatch(r"[a-fA-F0-9]{64}", info["sha256"]):
                            raise ValueError("无效的发布校验值。")
                        return dict(version=info["version"], sha256=info["sha256"], source="server",
                                    notes=info.get("notes", ""), url=base + "download", size=info.get("size"))
                except HTTPError as exc:
                    exc.close()
                    if exc.code != 404:
                        raise
            if time.monotonic() >= self.expires:
                self.github = github_release()
                self.expires = time.monotonic() + 900
            return self.github

    def check(self, sync):
        try:
            release = self.latest(sync) or {}
            version = release.get("version", APP_VERSION).removeprefix("v")
            newer = semver(version) > semver(APP_VERSION)
            verified = bool(release.get("url") and re.fullmatch("[a-fA-F0-9]{64}", release.get("sha256", "")))
            return dict(ok=True, currentVersion=APP_VERSION, latestVersion=version, updateAvailable=newer,
                        notes=release.get("notes", ""), source=release.get("source", "github"),
                        canInstall=bool(newer and verified and self.executable))
        except (HTTPException, OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
            return dict(ok=False, currentVersion=APP_VERSION, latestVersion=None, updateAvailable=False,
                        notes="", source=None, canInstall=False, error="暂时无法检查更新。")

    def install(self, sync):
        if not self.executable:
            raise ValueError("请在已安装的 Windows 桌面版中更新。")
        if not self.install_lock.acquire(blocking=False):
            raise ValueError("正在更新，请稍候。")
        path = None
        try:
            release = self.latest(sync)
            if not release or semver(release["version"]) <= semver(APP_VERSION):
                raise ValueError("当前已是最新版本。")
            path = download(release, sync.get("token"))
            launch(path, self.executable)
            return dict(ok=True, version=release["version"])
        except (ValueError, OSError, HTTPException, AttributeError, KeyError, TypeError, RecursionError) as exc:
            self.install_lock.release()
            if path:
                path.unlink(missing_ok=True)
            if isinstance(exc, ValueError) and "SHA-256" in str(exc):
                raise
            raise ValueError("无法安装更新，请稍后重试。") from None

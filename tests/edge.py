"""Small stdlib driver for an isolated, headless Edge smoke test."""
import base64
import json
import os
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch


def edge_executable():
    for name in ("msedge", "microsoft-edge", "microsoft-edge-stable"):
        if path := shutil.which(name):
            return path
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if os.environ.get(base):
            path = Path(os.environ[base]) / "Microsoft/Edge/Application/msedge.exe"
            if path.is_file():
                return str(path)
    raise RuntimeError("Install Microsoft Edge to run the browser smoke test.")


def page_socket(profile, process):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and process.poll() is None:
        try:
            port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
            client = HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                client.request("GET", "/json/list")
                pages = json.load(client.getresponse())
            finally:
                client.close()
            for item in pages:
                if item["type"] == "page":
                    return port, urlsplit(item["webSocketDebuggerUrl"]).path
        except (OSError, ValueError, IndexError):
            pass
        time.sleep(.05)
    raise RuntimeError("Edge did not open the test page.")


class Page:
    """Sequential DevTools commands over the browser's local, uncompressed WebSocket."""
    def __init__(self, sock, stream, port, path):
        self.sock, self.stream, self.sequence = sock, stream, 0
        self.on_event = None
        nonce = base64.b64encode(os.urandom(16)).decode()
        sock.sendall((f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                      f"Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Key: {nonce}\r\n"
                      "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        if not stream.readline().startswith(b"HTTP/1.1 101 "):
            raise RuntimeError("Edge rejected the DevTools connection.")
        while stream.readline().strip():
            pass

    def send(self, data, opcode=1):
        length = len(data)
        size = bytes([128 + length]) if length < 126 else (
            b"\xfe" + length.to_bytes(2) if length < 65536 else b"\xff" + length.to_bytes(8))
        mask = os.urandom(4)
        self.sock.sendall(bytes([128 + opcode]) + size + mask +
                          bytes(ch ^ mask[i % 4] for i, ch in enumerate(data)))

    def receive(self):
        message = bytearray()
        while True:
            prefix = self.stream.read(2)
            if len(prefix) != 2 or prefix[0] & 15 == 8:
                raise ConnectionError("Edge closed DevTools.")
            flags, size = prefix
            if size in (126, 127):
                size = int.from_bytes(self.stream.read(2 if size == 126 else 8))
            chunk = self.stream.read(size)
            if flags & 15 == 9:
                self.send(chunk, opcode=10)
                continue
            message.extend(chunk)
            if flags & 128:
                return json.loads(message)

    def call(self, method, **params):
        self.sequence += 1
        self.send(json.dumps(dict(id=self.sequence, method=method, params=params)).encode())
        while True:
            packet = self.receive()
            if self.on_event and "method" in packet:
                self.on_event(packet["method"], packet.get("params", {}))
            if packet.get("id") == self.sequence:
                if "error" in packet:
                    raise RuntimeError(packet["error"])
                return packet["result"]

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True,
                           awaitPromise=True, userGesture=True)
        if "exceptionDetails" in result:
            raise AssertionError(result["exceptionDetails"]["exception"]["description"])
        return result["result"].get("value")

    def open(self, url):
        self.call("Page.navigate", url=url)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.evaluate(f"location.href === {json.dumps(url)} && document.readyState === 'complete'"):
                return
            time.sleep(.05)
        raise RuntimeError("Board page did not finish loading.")

    def screenshot(self, path):
        self.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        path.write_bytes(base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"]))


@contextmanager
def edge(profile):
    # Some Edge builds also write diagnostic files under the system temp directory.
    scratch = str(profile.parent)
    env = dict(os.environ, TEMP=scratch, TMP=scratch, TMPDIR=scratch)
    args = [edge_executable(), "--headless=new", "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", "--disable-background-mode", "--remote-debugging-port=0",
            f"--user-data-dir={profile}", "about:blank"]
    process = subprocess.Popen(args, env=env, cwd=profile.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        port, path = page_socket(profile, process)
        with socket.create_connection(("127.0.0.1", port), timeout=25) as sock, sock.makefile("rb") as stream:
            page = Page(sock, stream, port, path)
            try:
                page.call("Emulation.setDeviceMetricsOverride", width=1140, height=840, deviceScaleFactor=1,
                          mobile=False)
                page.call("Emulation.setFocusEmulationEnabled", enabled=True)
                with (patch.dict(os.environ, T3_USERDATA_DIR=str(profile.parent / "t3"),
                                 RELEASE_BOARD_AI_HOME=str(profile.parent / "clients")),
                      patch("updater.github_release", return_value=None)):
                    yield page
            finally:
                try:
                    page.call("Browser.close")
                except OSError:
                    pass
    finally:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

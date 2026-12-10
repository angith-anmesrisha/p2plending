"""Standalone Desktop App Launcher for PeerQuad (opens Chrome/Edge in --app window mode)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import types
import webbrowser
from pathlib import Path

_PQ_DIR = Path(__file__).resolve().parent
if (_PQ_DIR.parent / "peerquad" / "config.py").is_file():
    if str(_PQ_DIR.parent) not in sys.path:
        sys.path.insert(0, str(_PQ_DIR.parent))
elif "peerquad" not in sys.modules:
    _pkg = types.ModuleType("peerquad")
    _pkg.__path__ = [str(_PQ_DIR)]
    _pkg.__package__ = "peerquad"
    sys.modules["peerquad"] = _pkg

import requests
import tornado.httpserver
import tornado.ioloop

from peerquad.api.server import create_app
from peerquad.config import CLOUD_REGION


def _find_browser_exe() -> str | None:
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for path in candidates:
        if Path(path).exists():
            return path
    return None


def launch_desktop_app(port: int | None = None) -> None:
    port_num = port or int(os.environ.get("PEERQUAD_PORT", "8510"))
    url = f"http://127.0.0.1:{port_num}"
    app = create_app()
    loop = tornado.ioloop.IOLoop(make_current=False)
    ready = threading.Event()

    def _serve() -> None:
        import asyncio
        asyncio.set_event_loop(loop.asyncio_loop)
        srv = tornado.httpserver.HTTPServer(app)
        srv.listen(port_num, "127.0.0.1")
        ready.set()
        loop.start()

    server_thread = threading.Thread(target=_serve, daemon=True)
    server_thread.start()
    ready.wait(timeout=5)

    # Wait briefly for health check
    for _ in range(20):
        try:
            if requests.get(f"{url}/api/public/overview", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    print(f"PeerQuad App running at {url} ({CLOUD_REGION})")
    browser = _find_browser_exe()
    if browser:
        print(f"Launching standalone app window via: {browser}")
        proc = subprocess.Popen([browser, f"--app={url}", "--window-size=1360,880"])
        try:
            proc.wait()
        except KeyboardInterrupt:
            pass
    else:
        print("Standalone Chrome/Edge not found; opening default browser. Press Ctrl+C to quit.")
        webbrowser.open(url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass

    loop.add_callback(loop.stop)
    server_thread.join(timeout=2)


if __name__ == "__main__":
    launch_desktop_app()

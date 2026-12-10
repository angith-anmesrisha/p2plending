"""WSGI entrypoint for PeerQuad (Vercel / Gunicorn / cloud Python runtimes)."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from types import SimpleNamespace

# Support both repo-root execution and flat deployment (e.g., Vercel Root Directory = peerquad/)
_PEERQUAD_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PEERQUAD_DIR.parent
if (_REPO_ROOT / "peerquad" / "config.py").is_file():
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
elif "peerquad" not in sys.modules:
    _pkg = types.ModuleType("peerquad")
    _pkg.__path__ = [str(_PEERQUAD_DIR)]
    _pkg.__package__ = "peerquad"
    _pkg.__file__ = str(_PEERQUAD_DIR / "__init__.py")
    sys.modules["peerquad"] = _pkg

import tornado.httputil
from peerquad.api.server import create_app


class _WSGIInMemoryConnection:
    """Minimal Tornado HTTPConnection adapter capturing status, headers, and body for WSGI."""

    def __init__(self, remote_ip: str) -> None:
        self.context = SimpleNamespace(remote_ip=remote_ip, protocol="http")
        self.status_line = "200 OK"
        self.headers: list[tuple[str, str]] = []
        self.chunks: list[bytes] = []
        self.finished = False

    def set_close_callback(self, callback) -> None:  # noqa: ANN001
        return None

    def write_headers(self, start_line, headers, chunk=None):  # noqa: ANN001
        self.status_line = f"{start_line.code} {start_line.reason or 'OK'}"
        self.headers = [(k, v) for k, v in headers.get_all()]
        if chunk:
            self.chunks.append(bytes(chunk))
        fut = asyncio.Future()
        fut.set_result(None)
        return fut

    def write(self, chunk):  # noqa: ANN001
        if chunk:
            self.chunks.append(bytes(chunk))
        fut = asyncio.Future()
        fut.set_result(None)
        return fut

    def finish(self) -> None:
        self.finished = True


_tornado_app = None


def _get_tornado_app():
    global _tornado_app
    if _tornado_app is None:
        _tornado_app = create_app()
    return _tornado_app


def application(environ: dict, start_response):  # noqa: ANN001, ANN201
    """Standard PEP 3333 WSGI callable wrapping PeerQuad's Tornado application."""
    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = environ.get("PATH_INFO", "/") or "/"
    query = environ.get("QUERY_STRING", "")
    uri = f"{path}?{query}" if query else path

    req_headers = tornado.httputil.HTTPHeaders()
    if environ.get("CONTENT_TYPE"):
        req_headers.add("Content-Type", environ["CONTENT_TYPE"])
    if environ.get("CONTENT_LENGTH"):
        req_headers.add("Content-Length", environ["CONTENT_LENGTH"])
    for key, value in environ.items():
        if key.startswith("HTTP_"):
            hdr_name = key[5:].replace("_", "-").title()
            req_headers.add(hdr_name, str(value))

    try:
        content_len = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        content_len = 0
    body = environ["wsgi.input"].read(content_len) if content_len > 0 and "wsgi.input" in environ else b""

    remote_ip = environ.get("HTTP_X_FORWARDED_FOR", environ.get("REMOTE_ADDR", "127.0.0.1")).split(",")[0].strip()
    conn = _WSGIInMemoryConnection(remote_ip=remote_ip)
    request = tornado.httputil.HTTPServerRequest(
        method=method,
        uri=uri,
        version="HTTP/1.1",
        headers=req_headers,
        body=body,
        host=environ.get("HTTP_HOST", "localhost"),
        connection=conn,
    )

    tornado_app = _get_tornado_app()

    async def _run_request() -> None:
        res = tornado_app(request)
        if res is not None:
            await res

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(_run_request())
    finally:
        loop.close()

    # Filter hop-by-hop headers and provide clean Content-Length
    body_bytes = b"".join(conn.chunks)
    out_headers = [
        (k, v)
        for k, v in conn.headers
        if k.lower() not in ("transfer-encoding", "connection")
    ]
    start_response(conn.status_line, out_headers)
    return [body_bytes]


# Standard top-level exports expected by Vercel, Gunicorn, Flask-style runners, etc.
app = application

"""A small web server for the browser workspace's tests: local pages and files, no internet.

It serves the pages in tests/fixtures/browser and a few dynamic routes (a login that sets a cookie and
remembers what it was sent, a file that needs the cookie, downloads of every kind). Port 0: the system
picks a free one, and the test reads it from `server.port`.
"""

from __future__ import annotations

import io
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

PAGES = Path(__file__).resolve().parent / "fixtures" / "browser"
SECRET_COOKIE = "session=abc123"


def _files() -> dict[str, tuple[bytes, str, str | None]]:
    """path -> (body, content type, Content-Disposition)."""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("hello.txt", "hello")
    attach = 'attachment; filename="{}"'
    return {
        "/files/report.txt": (b"Quarterly report\n" * 20, "text/plain", attach.format("report.txt")),
        "/files/setup.exe": (b"MZ\x90\x00" + b"\x00" * 200, "application/octet-stream", attach.format("setup.exe")),
        # a program renamed to look like data: caught by its first bytes
        "/files/notes.txt.dat": (b"\x7fELF" + b"\x00" * 200, "application/octet-stream", attach.format("notes.txt.dat")),
        "/files/run.sh": (b"#!/bin/sh\necho hi\n", "text/plain", attach.format("run.sh")),
        "/files/script.txt": (b"#!/bin/sh\necho hi\n", "text/plain", attach.format("readme.txt")),
        "/files/big.dat": (b"\x01" * (3 * 1024 * 1024), "application/octet-stream", attach.format("big.dat")),
        "/files/archive.zip": (archive.getvalue(), "application/zip", attach.format("archive.zip")),
        "/files/evil": (b"just text\n", "text/plain", attach.format("../../.hidden\x01name.txt")),
        "/files/script.bat": (b"echo hello\r\n", "text/plain", attach.format("script.bat")),
        "/files/trail": (b"echo hi\r\n", "application/octet-stream", attach.format("payload.bat.")),
        "/files/trail2": (b"echo hi\r\n", "application/octet-stream", attach.format("payload.cmd . .")),
        "/files/open.url": (b"[InternetShortcut]\r\nURL=file://x\r\n", "application/octet-stream", attach.format("open.url")),
        "/files/image.iso": (b"CD001" + b"\x00" * 100, "application/octet-stream", attach.format("image.iso")),
        "/files/a.txt": (b"a\n", "text/plain", attach.format("a.txt")),
        "/files/b.txt": (b"b\n", "text/plain", attach.format("b.txt")),
        "/files/c.txt": (b"c\n", "text/plain", attach.format("c.txt")),
        "/files/inline.txt": (b"shown in the browser\n", "text/plain", None),
    }


class Handler(BaseHTTPRequestHandler):
    server: "FixtureServer"

    def log_message(self, *args) -> None:  # silence
        pass

    def _send(self, status: int, body: bytes, kind: str = "text/html; charset=utf-8", extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        self.server.hits.append(("GET", self.path))
        files = _files()
        if path in files:
            body, kind, disposition = files[path]
            self._send(200, body, kind, {"Content-Disposition": disposition} if disposition else None)
        elif path == "/private/file.txt":
            if SECRET_COOKIE in (self.headers.get("Cookie") or ""):
                self._send(200, b"only with the session cookie\n", "text/plain",
                           {"Content-Disposition": 'attachment; filename="private.txt"'})
            else:
                self._send(403, b"no cookie", "text/plain")
        elif path == "/echo":
            self._send(200, f"<html><title>Echo</title><body>Echo: {parse_qs(urlsplit(self.path).query)}</body></html>".encode())
        elif path in ("/", ""):
            self._send(200, b"<html><title>Home</title><body>Home</body></html>")
        else:
            page = PAGES / path.lstrip("/")
            if page.is_file() and page.resolve().parent == PAGES.resolve():
                self._send(200, page.read_bytes())
            else:
                self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        path = urlsplit(self.path).path
        self.server.hits.append(("POST", self.path))
        if path == "/login":
            self.server.logins.append({k: v[0] for k, v in form.items()})
            who = (form.get("user") or ["?"])[0]
            self._send(200, f"<html><title>Welcome</title><body><h1>Welcome {who}</h1></body></html>".encode(),
                       extra={"Set-Cookie": f"{SECRET_COOKIE}; Path=/"})
        else:
            self.server.posts.append({k: v[0] for k, v in form.items()})
            self._send(200, b"<html><title>Posted</title><body>Posted</body></html>")


class FixtureServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.hits: list[tuple[str, str]] = []
        self.logins: list[dict] = []
        self.posts: list[dict] = []
        self.thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return self.server_address[1]

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "FixtureServer":
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()

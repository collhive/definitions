"""Tests of services/fetch-page/1.1.0 and services/fetch-page-js/1.1.0, with saved HTML pages and no internet.

fetch-page is run against a small HTTP server on 127.0.0.1 in this process. fetch-page-js needs Chromium
for the fetching itself, which is not run here; its page-to-text logic (the same `main` code as fetch-page)
is tested on the same pages.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "_collhive_stub"))

from collhive import ToolError  # noqa: E402  (the stub)

SERVICES = HERE.parent / "services"
PAGES = HERE / "fixtures" / "pages"
BEGIN = "# --- BEGIN main-content logic"
END = "# --- END main-content logic ---"


def _load(name: str, path: Path):
    sys.dont_write_bytecode = True  # never leave a __pycache__ inside a version folder
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FETCH_PATH = SERVICES / "fetch-page" / "1.1.0" / "service.py"
JS_PATH = SERVICES / "fetch-page-js" / "1.1.0" / "service.py"
fetch = _load("fetch_page_under_test", FETCH_PATH)
js = _load("fetch_page_js_under_test", JS_PATH)


def page(name: str) -> bytes:
    return (PAGES / name).read_bytes()


HTML = "text/html; charset=utf-8"


class Site:
    """Routes: path -> (status, content-type or None, body, extra headers)."""

    def __init__(self):
        self.routes = {}
        self.hits = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                site.hits.append(self.path)
                status, ctype, body, extra = site.routes.get(self.path, (404, "text/plain", b"not found", {}))
                self.send_response(status)
                if ctype:
                    self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for key, value in extra.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def add(self, path, body, ctype=HTML, status=200, **headers):
        self.routes[path] = (status, ctype, body, headers)


@pytest.fixture
def site():
    s = Site()
    yield s
    s.server.shutdown()
    s.server.server_close()


def read(site, path, **kwargs):
    return fetch.fetch_page(None, site.base + path, **kwargs)


# ---- fetch-page: main mode on an article ----

def test_main_drops_navigation_and_footer_and_keeps_metadata(site):
    site.add("/article", page("article.html"))
    result = read(site, "/article")
    assert result["mode"] == "main"
    assert result["title"] == "Rivers of the North"
    assert result["author"] == "Jane Doe"
    assert result["date"].startswith("2024-03-05")
    text = result["text"]
    assert "rivers of the northern plateau" in text
    assert "## Early settlement" in text  # Markdown headings
    assert "- Grain stores near the landings" in text  # Markdown list
    for boilerplate in ("Sport", "cookies", "Privacy policy", "hiking trails"):
        assert boilerplate not in text
    assert "note" not in result and "truncated" not in result


def test_full_keeps_the_whole_page(site):
    site.add("/article", page("article.html"))
    result = read(site, "/article", mode="full")
    assert result["mode"] == "full"
    assert "title" not in result
    for part in ("Sport", "cookies", "Privacy policy", "rivers of the northern plateau"):
        assert part in result["text"]


def test_main_falls_back_to_full_with_a_note_on_a_listing(site):
    site.add("/listing", page("listing.html"))
    result = read(site, "/listing")
    assert result["mode"] == "full"
    assert fetch.FALLBACK_NOTE in result["note"]
    assert "Northgate" in result["text"] and "Platform" in result["text"]
    assert "JavaScript" not in result["note"]


def test_mode_must_be_main_or_full(site):
    with pytest.raises(ToolError, match="mode"):
        read(site, "/x", mode="raw")


# ---- fetch-page: fetching ----

def test_meta_refresh_is_followed_once(site):
    site.add("/start", page("refresh.html"))
    site.add("/article", page("article.html"))
    result = read(site, "/start")
    assert result["url"] == site.base + "/article"
    assert result["title"] == "Rivers of the North"


def test_a_second_meta_refresh_is_not_followed(site):
    site.add("/a", b'<html><head><meta http-equiv="refresh" content="0;url=/b"></head><body>one</body></html>')
    site.add("/b", b'<html><head><meta http-equiv="refresh" content="0;url=/c"></head><body>two</body></html>')
    site.add("/c", page("article.html"))
    result = read(site, "/a")
    assert result["url"] == site.base + "/b"
    assert "/c" not in site.hits


def test_http_redirects_are_followed_up_to_five(site):
    for i in range(5):
        site.add(f"/r{i}", b"", status=302, Location=f"/r{i + 1}")
    site.add("/r5", page("article.html"))
    assert read(site, "/r0")["url"] == site.base + "/r5"


def test_a_sixth_redirect_is_an_error(site):
    for i in range(6):
        site.add(f"/r{i}", b"", status=302, Location=f"/r{i + 1}")
    site.add("/r6", page("article.html"))
    with pytest.raises(ToolError, match="redirects more than 5"):
        read(site, "/r0")


def test_a_redirect_to_a_non_web_address_is_refused(site):
    site.add("/r", b"", status=302, Location="file:///etc/passwd")
    with pytest.raises(ToolError, match="Only http"):
        read(site, "/r")


@pytest.mark.parametrize("status", [404, 410, 500, 503])
def test_error_status_is_an_error_not_content(site, status):
    site.add("/gone", page("article.html"), status=status)
    with pytest.raises(ToolError, match=f"HTTP {status}"):
        read(site, "/gone")


@pytest.mark.parametrize("ctype", ["application/pdf", "image/png", "application/json", "application/octet-stream"])
def test_non_html_content_types_are_refused_by_name(site, ctype):
    site.add("/f", b"%PDF-1.7 data", ctype=ctype)
    with pytest.raises(ToolError, match=ctype.replace("+", r"\+")):
        read(site, "/f")


def test_plain_text_is_returned_as_it_is(site):
    site.add("/t", b"line one\n\n\n\nline two\n", ctype="text/plain; charset=utf-8")
    result = read(site, "/t")
    assert result["text"] == "line one\n\nline two"  # tidied: runs of blank lines collapse
    assert result["mode"] == "full" and fetch.FALLBACK_NOTE not in result.get("note", "")


def test_oversized_body_is_cut_at_the_cap_and_says_so(site, monkeypatch):
    sizes = []
    real_decode = fetch._decode
    monkeypatch.setattr(fetch, "_decode", lambda body, ctype: (sizes.append(len(body)), real_decode(body, ctype))[1])
    filler = b"<p>" + b"word " * 40 + b"</p>\n"
    body = b"<html><body><article>" + filler * (fetch.MAX_BODY_BYTES // len(filler) + 2000) + b"</article></body></html>"
    assert len(body) > fetch.MAX_BODY_BYTES
    site.add("/big", body)
    result = read(site, "/big", mode="full", max_chars=100000)
    assert sizes == [fetch.MAX_BODY_BYTES]  # no more than the cap is kept
    assert "larger than 5 MB" in result["truncated"]
    assert len(result["text"]) == 100000


def test_charset_declared_by_the_server_is_used(site):
    site.add("/l", page("latin1.html"), ctype="text/html; charset=iso-8859-1")
    result = read(site, "/l")
    assert "Premières implantations" in result["text"]
    assert result["title"] == "Fleuves du Nord"


def test_charset_declared_by_the_page_is_used_when_the_server_says_none(site):
    site.add("/l", page("latin1.html"), ctype="text/html")
    assert "Premières implantations" in read(site, "/l")["text"]


def test_an_unknown_charset_falls_back_to_utf8(site):
    site.add("/u", page("article.html"), ctype="text/html; charset=no-such-charset")
    assert read(site, "/u")["title"] == "Rivers of the North"


def test_max_chars_truncates_with_a_note(site):
    site.add("/long", b"<html><body>" + b"<p>" + b"alpha beta gamma. " * 400 + b"</p></body></html>")
    long = read(site, "/long", mode="full", max_chars=1000)
    assert len(long["text"]) == 1000
    assert "Cut at 1000" in long["truncated"]


def test_a_page_asking_for_javascript_carries_the_note(site):
    site.add("/spa", b"<html><body><noscript>Please enable JavaScript to use this app.</noscript></body></html>")
    result = read(site, "/spa")
    assert fetch.JS_NOTE in result["note"]


def test_unreachable_host_is_an_error():
    with pytest.raises(ToolError, match="Could not connect"):
        fetch.fetch_page(None, "http://127.0.0.1:9/")


@pytest.mark.parametrize("url", ["ftp://example.com/", "http://user:pw@example.com/", "http:///x", "example.com", "http://exa mple.com/"])
def test_url_checks_are_kept(url):
    with pytest.raises(ToolError):
        fetch.fetch_page(None, url)


# ---- fetch-page: charsets that are not text encodings ----

@pytest.mark.parametrize("name", ["idna", "punycode", "undefined", "base64", "hex", "rot13", "zlib", "no-such-charset"])
def test_a_charset_that_is_not_a_text_encoding_falls_back_to_utf8(site, name):
    site.add("/c", page("article.html"), ctype=f"text/html; charset={name}")
    assert read(site, "/c")["title"] == "Rivers of the North"


@pytest.mark.parametrize("name", ["idna", "punycode", "undefined"])
def test_a_meta_charset_that_is_not_a_text_encoding_falls_back_to_utf8(site, name):
    body = page("article.html").replace(b'<meta charset="utf-8">', f'<meta charset="{name}">'.encode())
    assert f'charset="{name}"'.encode() in body
    site.add("/c", body, ctype="text/html")
    assert read(site, "/c")["title"] == "Rivers of the North"


def test_a_bad_header_charset_still_lets_the_meta_charset_decide(site):
    site.add("/c", page("latin1.html"), ctype="text/html; charset=undefined")
    assert "Premières implantations" in read(site, "/c")["text"]


# ---- fetch-page: tables too big for inscriptis ----

WIDE_TABLE = (
    "<html><body><table>"
    + "".join("<tr>" + "".join(f"<td>{'a long descriptive cell value for padding' if r == 0 else 'x'}</td>" for c in range(12)) + "</tr>" for r in range(2500))
    + "</table></body></html>"
).encode()


def test_the_wide_table_really_passes_inscriptis_default_limit():
    with pytest.raises(ValueError):
        fetch.inscriptis.get_text(WIDE_TABLE.decode())


def test_full_mode_renders_a_table_over_the_default_limit(site):
    site.add("/wide", WIDE_TABLE)
    result = read(site, "/wide", mode="full", max_chars=1000)
    assert result["mode"] == "full" and "a long descriptive cell value" in result["text"]


def test_main_mode_on_such_a_table_does_not_crash(site):
    site.add("/wide", WIDE_TABLE)
    assert read(site, "/wide")["text"]


def test_a_table_that_cannot_be_rendered_is_an_error_not_a_crash(site, monkeypatch):
    monkeypatch.setattr(fetch, "LARGE_TABLE_OUTPUT_CHARS", 10_000)
    site.add("/wide", WIDE_TABLE)
    with pytest.raises(ToolError, match="too large"):
        read(site, "/wide", mode="full")
    # main -> full fallback that cannot render the page: what main found is kept, no crash
    def refuse(html):
        raise ToolError("too large")

    monkeypatch.setattr(fetch, "_full_text", refuse)
    site.add("/listing", page("listing.html"))
    result = read(site, "/listing")
    assert result["mode"] == "main" and "Departures" in result["text"]


# ---- fetch-page: time limits ----

def _raw_server(handler):
    """handler(conn) runs for each connection, after the request has been read; returns the base address."""
    import socket as socketlib

    listener = socketlib.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)

    def serve():
        while True:
            conn, _ = listener.accept()

            def one(conn=conn):
                conn.recv(65536)
                try:
                    handler(conn)
                except OSError:
                    pass

            threading.Thread(target=one, daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    return f"http://127.0.0.1:{listener.getsockname()[1]}/"


def _drip_server(interval: float, stop_after: float = 12.0):
    """A server that sends its headers, then one byte every `interval` seconds."""
    import time

    def handler(conn):
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 100000\r\n\r\n<html><body>")
        begin = time.monotonic()
        while time.monotonic() - begin < stop_after:
            time.sleep(interval)
            conn.sendall(b"x")

    return _raw_server(handler)


def test_a_slow_drip_server_is_cut_at_the_deadline(monkeypatch):
    import time

    monkeypatch.setattr(fetch, "FETCH_DEADLINE_SECONDS", 2.0)
    started = time.monotonic()
    with pytest.raises(ToolError, match="took longer than 2 seconds"):
        fetch.fetch_page(None, _drip_server(0.5))
    assert time.monotonic() - started < 5


def test_the_deadline_cuts_a_read_that_the_read_timeout_would_still_wait_for(monkeypatch):
    import time

    monkeypatch.setattr(fetch, "FETCH_DEADLINE_SECONDS", 1.0)
    monkeypatch.setattr(fetch, "READ_TIMEOUT_SECONDS", 5.0)  # longer than the 2.5 s until the next byte
    started = time.monotonic()
    with pytest.raises(ToolError, match="took longer"):
        fetch.fetch_page(None, _drip_server(2.5))
    assert time.monotonic() - started < 2.0  # before the next byte would have arrived


def test_a_server_that_drips_its_headers_is_cut_at_the_deadline(monkeypatch):
    import time

    def handler(conn):
        conn.sendall(b"HTTP/1.1 200 OK\r\n")
        for _ in range(20):
            time.sleep(0.8)
            conn.sendall(b"X-A: b\r\n")

    monkeypatch.setattr(fetch, "FETCH_DEADLINE_SECONDS", 1.0)
    monkeypatch.setattr(fetch, "READ_TIMEOUT_SECONDS", 5.0)
    started = time.monotonic()
    with pytest.raises(ToolError, match="took longer than 1 seconds"):
        fetch.fetch_page(None, _raw_server(handler))
    assert time.monotonic() - started < 3.0


def test_a_cut_body_that_looks_like_a_clean_end_is_not_returned(monkeypatch):
    import time

    def handler(conn):  # no Content-Length: the end of the body is the end of the connection
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n<html><body><p>partial text " + b"word " * 60)
        time.sleep(6)

    monkeypatch.setattr(fetch, "FETCH_DEADLINE_SECONDS", 1.0)
    monkeypatch.setattr(fetch, "READ_TIMEOUT_SECONDS", 5.0)
    with pytest.raises(ToolError, match="took longer"):
        fetch.fetch_page(None, _raw_server(handler))


def test_a_huge_flat_page_is_cut_before_conversion_and_stays_fast(site):
    import time

    body = b"<html><body>" + b"<p>word word word word.</p>" * 80000 + b"</body></html>"
    assert len(body) > 2 * fetch.MAX_HTML_CHARS
    site.add("/huge", body)
    for mode in ("main", "full"):
        started = time.monotonic()
        result = read(site, "/huge", mode=mode)
        assert time.monotonic() - started < 20  # generous: about 3 s here
        assert "very large" in result["note"]


def test_a_delayed_meta_refresh_is_not_followed(site):
    site.add("/news", page("article.html").replace(b"<head>", b'<head><meta http-equiv="refresh" content="1800; url=/logout">'))
    site.add("/logout", b"<html><body>signed out</body></html>")
    result = read(site, "/news")
    assert result["url"] == site.base + "/news" and "/logout" not in site.hits


@pytest.mark.parametrize("target", ["javascript:alert(1)", "mailto:a@example.com", "http://exa mple.com/x", "ftp://example.com/"])
def test_an_unusable_meta_refresh_target_keeps_the_page(site, target):
    site.add("/p", page("article.html").replace(b"<head>", f'<head><meta http-equiv="refresh" content="0; url={target}">'.encode()))
    result = read(site, "/p")
    assert result["url"] == site.base + "/p" and result["title"] == "Rivers of the North"


def test_a_meta_refresh_to_the_same_page_is_ignored(site):
    site.add("/p", page("article.html").replace(b"<head>", b'<head><meta http-equiv="refresh" content="0; url=/p">'))
    assert read(site, "/p")["title"] == "Rivers of the North"
    assert site.hits == ["/p"]


def test_no_meta_refresh_is_looked_for_in_plain_text(site):
    site.add("/t", b'<meta http-equiv="refresh" content="0; url=/article"> some text', ctype="text/plain")
    site.add("/article", page("article.html"))
    assert read(site, "/t")["url"] == site.base + "/t"


def test_a_redirect_without_location_is_an_error(site):
    site.add("/r", b"<p>body</p>", status=302)
    with pytest.raises(ToolError, match="without saying where"):
        read(site, "/r")


# ---- fetch-page-js: the page-to-text logic ----

def _inner_text(name: str) -> str:
    """Stand-in for the browser's innerText: the visible text of the page."""
    return fetch.inscriptis.get_text(page(name).decode("utf-8", "replace"))


def test_js_main_mode_on_an_article():
    html = page("article.html").decode()
    result = js._read(html, "main", lambda: _inner_text("article.html"))
    assert result["mode"] == "main"
    assert (result["title"], result["author"]) == ("Rivers of the North", "Jane Doe")
    assert "Privacy policy" not in result["text"]


def test_js_main_mode_falls_back_with_the_note():
    html = page("listing.html").decode()
    result = js._read(html, "main", lambda: _inner_text("listing.html"))
    assert result["mode"] == "full"
    assert js.FALLBACK_NOTE == result["note"]
    assert "Northgate" in result["text"]


def test_js_full_mode_never_extracts():
    html = page("article.html").decode()
    result = js._read(html, "full", lambda: _inner_text("article.html"))
    assert result["mode"] == "full" and "Privacy policy" in result["text"] and "title" not in result


def test_js_signature_has_the_same_mode_parameter():
    import inspect

    for module, name in ((fetch, "fetch_page"), (js, "fetch_page_js")):
        param = inspect.signature(getattr(module, name)).parameters["mode"]
        assert param.default == "main"
        assert "mode:" in getattr(module, name).__doc__


# ---- the two copies of the main logic ----

def _block(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    assert text.count(BEGIN) == 1 and text.count(END) == 1, f"markers missing in {path}"
    start = text.index(BEGIN)
    return text[start : text.index(END) + len(END)]


def test_the_main_logic_is_identical_in_both_services():
    first, second = _block(FETCH_PATH), _block(JS_PATH)
    assert first == second
    assert len(first) > 500  # the markers enclose real code, not an empty block


def test_both_services_pin_the_same_trafilatura():
    import yaml

    pins = []
    for service in ("fetch-page", "fetch-page-js"):
        data = yaml.safe_load((SERVICES / service / "1.1.0" / "definition.yaml").read_text(encoding="utf-8"))
        assert data["version"] == "1.1.0" and data["requires"]["context_api"] == 1
        found = [p for p in data["pip_packages"] if p.startswith("trafilatura==")]
        assert len(found) == 1
        pins.append(found[0])
        assert all("==" in p for p in data["pip_packages"])
    assert pins[0] == pins[1]


def test_fetch_page_has_no_system_packages():
    import yaml

    data = yaml.safe_load((SERVICES / "fetch-page" / "1.1.0" / "definition.yaml").read_text(encoding="utf-8"))
    assert data["packages"] == []


# ---- fetch-page-js: the whole tool, with a fake Playwright (no Chromium) ----

class FakePlaywrightError(Exception):
    pass


class FakePage:
    def __init__(self, spec):
        self.spec = spec
        self.url = spec.get("final_url", "https://example.org/final")
        self.main_frame = object()
        self.handlers = {}
        self.content_calls = 0

    def route(self, *args):
        pass

    def on(self, event, handler):
        self.handlers[event] = handler

    def goto(self, url, **kwargs):
        spec = self.spec
        if "response_event" in spec:
            status = spec["response_event"]
            request = type("R", (), {"is_navigation_request": lambda self: True})()
            self.handlers["response"](type("Resp", (), {"status": status, "url": self.url, "request": request, "frame": self.main_frame})())
        if "goto_error" in spec:
            raise FakePlaywrightError(spec["goto_error"])
        return type("Resp", (), {"status": spec.get("status", 200), "headers": {"content-type": spec.get("ctype", "text/html")}})()

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, script):
        if "evaluate_error" in self.spec:
            raise FakePlaywrightError(self.spec["evaluate_error"])
        return self.spec.get("inner", "")

    def content(self):
        self.content_calls += 1
        if "content_error" in self.spec:
            raise FakePlaywrightError(self.spec["content_error"])
        return self.spec.get("html", "")


@pytest.fixture
def browser(monkeypatch):
    """Install a fake `playwright.sync_api`; returns a function that runs fetch_page_js on a page spec."""
    import types

    pages = []

    class Browser:
        def __init__(self, spec):
            self.spec = spec

        def new_context(self, **kwargs):
            return self

        def new_page(self):
            pages.append(FakePage(self.spec))
            return pages[-1]

        def close(self):
            pass

    def run(spec, **kwargs):
        class Playwright:
            chromium = types.SimpleNamespace(launch=lambda **kw: Browser(spec))

        class Manager:
            def __enter__(self):
                return Playwright()

            def __exit__(self, *exc):
                return False

        module = types.ModuleType("playwright.sync_api")
        module.Error = FakePlaywrightError
        module.sync_playwright = Manager
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
        monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
        return js.fetch_page_js(None, "https://example.org/start", wait=0, **kwargs)

    run.pages = pages
    return run


ARTICLE = page("article.html").decode()
ARTICLE_INNER = "Home World Sport\nRivers of the North\nBy Jane Doe\n" + "word " * 100


def test_js_main_reads_page_content_and_returns_the_metadata(browser):
    result = browser({"html": ARTICLE, "inner": ARTICLE_INNER})
    assert browser.pages[0].content_calls == 1
    assert result["mode"] == "main" and result["title"] == "Rivers of the North" and result["author"] == "Jane Doe"
    assert result["status"] == 200 and result["final_url"] == "https://example.org/final"
    assert "Sport" not in result["text"] and "Early settlement" in result["text"]


def test_js_full_returns_inner_text_and_does_not_read_page_content(browser):
    result = browser({"html": ARTICLE, "inner": ARTICLE_INNER}, mode="full")
    assert browser.pages[0].content_calls == 0
    assert result["mode"] == "full" and "Sport" in result["text"] and "title" not in result


def test_js_main_falls_back_to_inner_text_with_the_note(browser):
    result = browser({"html": "<html><body><p>Short.</p></body></html>", "inner": "Short. but the inner text is longer than that"})
    assert result["mode"] == "full" and result["note"] == js.FALLBACK_NOTE


def test_js_proxy_refusal_is_an_error(browser):
    with pytest.raises(ToolError, match="network proxy answered"):
        browser({"status": 403, "html": "<html><body>The destination is not a public address</body></html>", "inner": "The destination is not a public address"})


def test_js_error_status_with_no_body_returns_empty_text_in_full_mode(browser):
    result = browser({"goto_error": "net::ERR_HTTP_RESPONSE_CODE_FAILURE at https://example.org/", "response_event": 404})
    assert result == {"text": "", "mode": "full", "final_url": "https://example.org/final", "status": 404}


def test_js_a_page_with_no_text_is_an_error(browser):
    with pytest.raises(ToolError, match="shows no text"):
        browser({"html": "", "inner": ""})


def test_js_a_failure_reading_the_page_is_an_error_the_model_can_read(browser):
    with pytest.raises(ToolError, match="redirects in a loop"):
        browser({"evaluate_error": "net::ERR_TOO_MANY_REDIRECTS", "inner": "x"})
    with pytest.raises(ToolError, match="thread limit"):
        browser({"html": ARTICLE, "inner": ARTICLE_INNER, "content_error": "Target crashed"})
    with pytest.raises(ToolError, match="Could not load"):
        browser({"html": ARTICLE, "inner": ARTICLE_INNER, "content_error": "Execution context was destroyed"})


def test_js_the_html_handed_to_the_extractor_is_capped(browser, monkeypatch):
    seen = []
    real = js._extract_main
    monkeypatch.setattr(js, "_extract_main", lambda html: (seen.append(len(html)), real(html))[1])
    browser({"html": "<html><body>" + "<p>word word word word.</p>" * 60000 + "</body></html>", "inner": "word " * 500})
    assert seen and max(seen) <= js.MAX_HTML_CHARS


def test_js_a_huge_page_is_cut_before_extraction_with_a_note(browser):
    html = "<html><body>" + "<p>word word word word.</p>" * 60000 + "</body></html>"
    assert len(html) > js.MAX_HTML_CHARS
    result = browser({"html": html, "inner": "word " * 500})
    assert result["mode"] == "main" and "very large" in result["note"]

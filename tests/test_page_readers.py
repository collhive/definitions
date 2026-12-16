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
def site(monkeypatch):
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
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
    assert result["text"] == "line one\n\nline two"
    assert "note" not in result or fetch.FALLBACK_NOTE not in result["note"]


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


def test_unreachable_host_is_an_error(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with pytest.raises(ToolError, match="Could not connect"):
        fetch.fetch_page(None, "http://127.0.0.1:9/")


@pytest.mark.parametrize("url", ["ftp://example.com/", "http://user:pw@example.com/", "http:///x", "example.com", "http://exa mple.com/"])
def test_url_checks_are_kept(url):
    with pytest.raises(ToolError):
        fetch.fetch_page(None, url)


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

"""Web page reader (httpx, trafilatura, inscriptis), in Python.

One read-only tool, `fetch_page`, fetches a public http(s) page with httpx and returns its text: the main
content as Markdown (`mode="main"`, trafilatura) or the whole page as text (`mode="full"`, inscriptis).
The call runs under the sandbox's proxy (proxychains, which catches Python's connections), so nothing
here configures a proxy.
"""

import codecs
import re
import socket
import threading
import time
from typing import Literal
from urllib.parse import urljoin, urlsplit

import httpx
import inscriptis
import trafilatura
from inscriptis.model.config import ParserConfig
from collhive import ToolError, tool

DEFAULT_MAX_CHARS = 20000
MIN_MAX_CHARS = 1000
MAX_MAX_CHARS = 100000
FETCH_DEADLINE_SECONDS = 15.0  # the whole fetch (connect, redirects, headers, body), enforced even against a server that sends a byte now and then
CONNECT_TIMEOUT_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 5.0  # waiting for the headers, or for the next chunk of the body
# Converting the page also takes time (up to about 6 s for 1 MB of HTML in the worst case measured), so the HTML handed
# to the converters is capped; fetch + conversion then stays well under call_timeout_seconds (45).
MAX_HTML_CHARS = 1_000_000
MAX_META_REFRESH_DELAY_SECONDS = 5  # a refresh that waits longer than this is a "come back later", not a redirect
LARGE_TABLE_OUTPUT_CHARS = 20_000_000  # second try for inscriptis when a table passes its default output limit
MAX_REDIRECTS = 5  # HTTP redirects over the whole fetch
MAX_META_REFRESHES = 1  # <meta http-equiv="refresh"> hops the tool follows itself
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_URL_CHARS = 2048
ACCEPTED_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
USER_AGENT = "Mozilla/5.0 (compatible; CollHive-fetch-page/1.1; +https://github.com/collhive/definitions)"
SHORT_TEXT_CHARS = 100  # fewer non-whitespace characters than this suggests a page that needs JavaScript
JS_PHRASES = ("enable javascript", "enable java script", "javascript is required", "javascript is disabled", "requires javascript", "turn on javascript", "javascript must be enabled")
JS_NOTE = "This page may need JavaScript, which this tool does not run; the text above may be incomplete."
META_REFRESH = re.compile(r"<meta\b[^>]*http-equiv\s*=\s*[\"']?refresh[\"']?[^>]*>", re.IGNORECASE)
META_REFRESH_URL = re.compile(r"content\s*=\s*([\"'])\s*(\d*)(?:\.\d*)?\s*[;,]\s*(?:url\s*=\s*)?['\"]?([^\"'>]+?)['\"]?\s*\1", re.IGNORECASE)
META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?\s*([\w.:-]+)", re.IGNORECASE)
CHARSET_PARAM = re.compile(r"charset\s*=\s*[\"']?([\w.:-]+)", re.IGNORECASE)
META_SCAN_BYTES = 4096


def _check_url(url: str) -> str:
    url = (url or "").strip()
    if not url or len(url) > MAX_URL_CHARS:
        raise ToolError(f"url must be a web address of up to {MAX_URL_CHARS} characters.")
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise ToolError("url must not contain spaces or control characters; percent-encode them.")
    if not url.lower().startswith(("http://", "https://")):
        raise ToolError("Only http:// and https:// addresses can be fetched.")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise ToolError("url is not a valid web address.") from None
    if "@" in parts.netloc:
        raise ToolError("url must not contain a user name or password.")
    if not host:
        raise ToolError("url has no host name.")
    return url


# --- BEGIN main-content logic (identical in fetch-page and fetch-page-js 1.1.0; a test checks the copies match) ---
MAIN_MIN_CHARS = 200  # fewer non-whitespace characters than this from `main` means "not an article": show the whole page
FALLBACK_NOTE = (
    "Main-content mode found almost no article text on this page, so the whole page is shown instead "
    "(as with mode=full). It is probably a listing, table, search result or similar page."
)


def _tidy(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r", "").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _size(text: str) -> int:
    return sum(not c.isspace() for c in text)


def _extract_main(html: str) -> dict:
    """The main content of an HTML page as Markdown, with title, author and date when the page has them.
    Returns {} when trafilatura finds nothing."""
    try:
        found = trafilatura.bare_extraction(
            html, with_metadata=True, include_formatting=True, include_tables=True, include_links=False, include_comments=False
        )
    except Exception:  # noqa: BLE001 - a page the extractor chokes on is handled as "no main content"
        return {}
    if found is None or not (found.text or "").strip():
        return {}
    result = {"text": _tidy(found.text)}
    for field in ("title", "author", "date"):
        value = getattr(found, field, None)
        if value and str(value).strip():
            result[field] = str(value).strip()
    return result


def _read(html: str, mode: str, full_text) -> dict:
    """Apply `mode` ("main" or "full") to a page. `full_text` is a function returning the whole page as text,
    called only when it is needed. Returns text, mode (the one actually used) and, when present, title, author,
    date and a note about the fallback from main to full."""
    if mode == "main":
        main = _extract_main(html)
        if _size(main.get("text", "")) >= MAIN_MIN_CHARS:
            return {**main, "mode": "main"}
        try:
            whole = _tidy(full_text())
        except Exception:  # noqa: BLE001 - the whole page cannot be rendered: keep whatever main found
            whole = ""
        if _size(whole) > _size(main.get("text", "")):
            return {"text": whole, "mode": "full", "note": FALLBACK_NOTE}
        if main:
            return {**main, "mode": "main"}
        return {"text": whole, "mode": "full"}
    return {"text": _tidy(full_text()), "mode": "full"}
# --- END main-content logic ---


def _meta_refresh_target(html: str, base_url: str) -> str | None:
    """The address a `<meta http-equiv="refresh" content="N; url=...">` in the page's head sends the reader to,
    when N is at most MAX_META_REFRESH_DELAY_SECONDS and the target is a web address other than this page."""
    for tag in META_REFRESH.findall(html[:20000]):
        found = META_REFRESH_URL.search(tag)
        if not found or int(found.group(2) or 0) > MAX_META_REFRESH_DELAY_SECONDS:
            continue
        target = urljoin(base_url, found.group(3).strip())
        try:
            _check_url(target)
        except ToolError:
            continue  # javascript:, mailto:, a malformed address: keep the page that was fetched
        return None if target == base_url else target
    return None


def _usable_charset(name: str) -> str | None:
    """The Python codec for a declared charset name, only when it is a real text encoding (not idna, punycode,
    undefined, base64, hex, rot13 and the like, which Python also knows by name)."""
    name = name.strip().strip("\"'")
    try:
        info = codecs.lookup(name)
    except (LookupError, ValueError):
        return None
    if not getattr(info, "_is_text_encoding", True) or info.name in ("idna", "punycode", "undefined"):
        return None
    return name


def _decode(body: bytes, content_type: str) -> str:
    """Decode with the charset the server declares, else the one the page declares, else UTF-8."""
    declared = []
    header = CHARSET_PARAM.search(content_type)
    if header:
        declared.append(header.group(1))
    meta = META_CHARSET.search(body[:META_SCAN_BYTES])
    if meta:
        declared.append(meta.group(1).decode("ascii", "replace"))
    for name in declared:
        usable = _usable_charset(name)
        if usable:
            try:
                return body.decode(usable, "replace")
            except (LookupError, UnicodeError, ValueError):
                continue
    return body.decode("utf-8", "replace")


def _full_text(html: str) -> str:
    """The whole page as text (inscriptis). A table too big for its default output limit gets one more try
    with a much larger limit; a page that still cannot be rendered is an error the model can read."""
    try:
        return inscriptis.get_text(html)
    except ValueError:  # inscriptis' TableOutputLimitError
        pass
    try:
        return inscriptis.get_text(html, ParserConfig(max_table_output_size=LARGE_TABLE_OUTPUT_CHARS))
    except ValueError:
        raise ToolError("This page has a table too large to render as text.") from None


def _too_slow(url: str) -> ToolError:
    return ToolError(f"Fetching {url} took longer than {FETCH_DEADLINE_SECONDS:g} seconds.")


class _Deadline:
    """One deadline for the whole fetch: connecting, every redirect and refresh hop, the headers and the body.
    A timer fires at the deadline and shuts down the socket of the latest connection (captured from httpx's
    trace events), which wakes any blocked read or write, even before a response exists."""

    def __init__(self, seconds: float):
        self.at = time.monotonic() + seconds
        self.expired = threading.Event()
        self.stream = None
        self.timer = threading.Timer(seconds, self._fire)
        self.timer.daemon = True
        self.timer.start()

    def trace(self, event: str, info: dict) -> None:
        if event in ("connection.connect_tcp.complete", "connection.start_tls.complete"):
            self.stream = info.get("return_value")
            if self.expired.is_set():
                self._cut()

    def _fire(self) -> None:
        self.expired.set()
        self._cut()

    def _cut(self) -> None:
        try:
            self.stream.get_extra_info("socket").shutdown(socket.SHUT_RDWR)
        except Exception:  # noqa: BLE001 - best effort; the connect and read timeouts are the backstop
            pass

    def remaining(self) -> float:
        return self.at - time.monotonic()

    def stop(self) -> None:
        self.timer.cancel()


def _too_slow(url: str) -> ToolError:
    return ToolError(f"Fetching {url} took longer than {FETCH_DEADLINE_SECONDS:g} seconds.")


def _get(client: httpx.Client, url: str, clock: _Deadline, redirects_left: int) -> tuple[str, str, bytes, bool, int]:
    """GET one address, following HTTP redirects by hand (each hop is checked like the first address).
    Returns (final url, content type, body, whether the body was cut at the size cap, redirects left)."""
    while True:
        remaining = clock.remaining()
        if remaining <= 0 or clock.expired.is_set():
            raise _too_slow(url)
        try:
            with client.stream(
                "GET", url,
                extensions={
                    "trace": clock.trace,
                    "timeout": {
                        "connect": min(CONNECT_TIMEOUT_SECONDS, remaining),
                        "read": READ_TIMEOUT_SECONDS,  # the deadline's socket shutdown, not this, ends a late read
                        "write": READ_TIMEOUT_SECONDS,
                        "pool": READ_TIMEOUT_SECONDS,
                    },
                },
            ) as response:
                if response.is_redirect:
                    if not response.headers.get("location"):
                        raise ToolError(f"The page at {url} answered HTTP {response.status_code} without saying where to go.")
                    if redirects_left <= 0:
                        raise ToolError(f"{url} redirects more than {MAX_REDIRECTS} times.")
                    redirects_left -= 1
                    url = _check_url(urljoin(str(response.url), response.headers["location"]))
                    continue
                content_type = response.headers.get("content-type", "")
                if response.status_code >= 400:
                    raise ToolError(f"The page at {url} returned HTTP {response.status_code} ({response.reason_phrase or 'error'}), not a page to read.")
                kind = content_type.split(";")[0].strip().lower()
                if kind and kind not in ACCEPTED_TYPES:
                    raise ToolError(f"{url} is not a web page (content type {kind}); only HTML and text pages are read.")
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > MAX_BODY_BYTES:
                        chunks = [b"".join(chunks)[:MAX_BODY_BYTES]]
                        break
                    if clock.remaining() <= 0:
                        raise _too_slow(url)
                if clock.expired.is_set():  # the shutdown can look like a clean end of the body
                    raise _too_slow(url)
                return str(response.url), content_type, b"".join(chunks), size > MAX_BODY_BYTES, redirects_left
        except httpx.TimeoutException:
            raise (_too_slow(url) if clock.expired.is_set() else ToolError(f"Fetching {url} timed out (the site is slow or not answering).")) from None
        except httpx.TooManyRedirects:
            raise ToolError(f"{url} redirects in a loop.") from None
        except httpx.ConnectError as error:
            if clock.expired.is_set():
                raise _too_slow(url) from None
            raise ToolError(f"Could not connect to {url}: the host does not exist, is unreachable, or is not a public website on port 80 or 443 ({str(error)[:150]}).") from None
        except httpx.InvalidURL:
            raise ToolError("url is not a valid web address.") from None
        except httpx.HTTPError as error:
            if clock.expired.is_set():
                raise _too_slow(url) from None
            raise ToolError(f"Could not fetch {url}: {type(error).__name__}: {str(error)[:150]}") from None


@tool(read_only=True)
def fetch_page(context, url: str, max_chars: int = DEFAULT_MAX_CHARS, mode: Literal["main", "full"] = "main"):
    """Fetch a public web page and return its text.

    By default returns only the main content (the article text as Markdown) with the page's title,
    author and date when it has them, leaving out menus, banners and footers. For pages that are not
    articles (search results, listings, tables, forums) use mode "full", which returns the whole page
    as text; if "main" finds almost no text the whole page is returned anyway, with a note. It runs no
    JavaScript, so a page built in the browser may come back nearly empty or as an "enable JavaScript"
    shell; logins, cookie walls and bot checks are not handled. Only http:// and https:// addresses
    of public websites work.

    Args:
        url: The full web address, starting with http:// or https://.
        max_chars: The most text to return (1000 to 100000); longer pages are cut.
        mode: "main" for the article or main text only (default), "full" for the whole page.
    """
    url = _check_url(url)
    if mode not in ("main", "full"):
        raise ToolError('mode must be "main" or "full".')
    limit = min(max(int(max_chars), MIN_MAX_CHARS), MAX_MAX_CHARS)
    redirects_left, refreshes_left = MAX_REDIRECTS, MAX_META_REFRESHES
    clock = _Deadline(FETCH_DEADLINE_SECONDS)
    try:
        with httpx.Client(headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1"}, follow_redirects=False, trust_env=False) as client:
            while True:
                final_url, content_type, body, cut, redirects_left = _get(client, url, clock, redirects_left)
                html = _decode(body, content_type)
                plain = content_type.split(";")[0].strip().lower() == "text/plain"
                target = _meta_refresh_target(html, final_url) if refreshes_left and not plain else None
                if target is None:
                    break
                refreshes_left -= 1
                url = target
    finally:
        clock.stop()
    shortened = False
    if plain:
        page = {"text": _tidy(html), "mode": "full"}
    else:
        if len(html) > MAX_HTML_CHARS:
            html, shortened = html[:MAX_HTML_CHARS], True
        page = _read(html, mode, lambda: _full_text(html))
    text = page["text"]
    if not text:
        raise ToolError(f"The page at {final_url} had no text.")
    result = {"url": final_url, **page, "text": text[:limit]}
    cuts = []
    if len(text) > limit:
        cuts.append(f"Cut at {limit} of {len(text)} characters; ask for a larger max_chars (up to {MAX_MAX_CHARS}) to read more.")
    if cut:
        cuts.append(f"The page is larger than {MAX_BODY_BYTES // (1024 * 1024)} MB; only the first {MAX_BODY_BYTES // (1024 * 1024)} MB were read.")
    if cuts:
        result["truncated"] = " ".join(cuts)
    notes = [page["note"]] if page.get("note") else []
    if shortened:
        notes.append(f"The page is very large: only its first {MAX_HTML_CHARS:,} characters of HTML were read, so text further down is missing.")
    if _size(text) < SHORT_TEXT_CHARS or any(p in text.lower() for p in JS_PHRASES):
        notes.append(JS_NOTE)
    if notes:
        result["note"] = " ".join(notes)
    return result

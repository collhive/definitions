"""Web page reader (httpx, trafilatura, inscriptis), in Python.

One read-only tool, `fetch_page`, fetches a public http(s) page with httpx and returns its text: the main
content as Markdown (`mode="main"`, trafilatura) or the whole page as text (`mode="full"`, inscriptis).
The call runs under the sandbox's proxy (proxychains, which catches Python's connections), so nothing
here configures a proxy.
"""

import re
import time
from typing import Literal
from urllib.parse import urljoin, urlsplit

import httpx
import inscriptis
import trafilatura
from collhive import ToolError, tool

DEFAULT_MAX_CHARS = 20000
MIN_MAX_CHARS = 1000
MAX_MAX_CHARS = 100000
TOTAL_BUDGET_SECONDS = 25.0  # the whole fetch, under the definition's call_timeout_seconds (30)
CONNECT_TIMEOUT_SECONDS = 6.0
READ_TIMEOUT_SECONDS = 10.0  # between two chunks of the body; the total budget still applies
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
META_REFRESH_URL = re.compile(r"content\s*=\s*([\"'])\s*\d*\s*[;,]\s*(?:url\s*=\s*)?['\"]?([^\"'>]+?)['\"]?\s*\1", re.IGNORECASE)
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
        whole = _tidy(full_text())
        if _size(whole) > _size(main.get("text", "")):
            return {"text": whole, "mode": "full", "note": FALLBACK_NOTE}
        if main:
            return {**main, "mode": "main"}
        return {"text": whole, "mode": "full"}
    return {"text": _tidy(full_text()), "mode": "full"}
# --- END main-content logic ---


def _meta_refresh_target(html: str, base_url: str) -> str | None:
    """The address a `<meta http-equiv="refresh" content="N; url=...">` in the page's head points to."""
    for tag in META_REFRESH.findall(html[:20000]):
        found = META_REFRESH_URL.search(tag)
        if found:
            return urljoin(base_url, found.group(2).strip())
    return None


def _decode(body: bytes, content_type: str) -> str:
    """Decode with the charset the server declares, else the one the page declares, else UTF-8."""
    declared = CHARSET_PARAM.search(content_type)
    if not declared:
        declared = META_CHARSET.search(body[:META_SCAN_BYTES])
    names = []
    if declared:
        names.append(declared.group(1) if isinstance(declared.group(1), str) else declared.group(1).decode("ascii", "replace"))
    names.append("utf-8")
    for name in names:
        try:
            return body.decode(name.strip(), "replace")
        except LookupError:
            continue
    return body.decode("utf-8", "replace")


def _get(client: httpx.Client, url: str, deadline: float, redirects_left: int) -> tuple[str, str, bytes, str, int]:
    """GET one address, following HTTP redirects by hand (each hop is checked like the first address).
    Returns (final url, content type, body, whether the body was cut at the size cap, redirects left)."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ToolError(f"Fetching {url} took longer than {TOTAL_BUDGET_SECONDS:g} seconds.")
        try:
            with client.stream("GET", url, timeout=httpx.Timeout(min(READ_TIMEOUT_SECONDS, remaining), connect=min(CONNECT_TIMEOUT_SECONDS, remaining))) as response:
                if response.is_redirect and response.headers.get("location"):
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
                    if time.monotonic() > deadline:
                        raise ToolError(f"Fetching {url} took longer than {TOTAL_BUDGET_SECONDS:g} seconds.")
                return str(response.url), content_type, b"".join(chunks), size > MAX_BODY_BYTES, redirects_left
        except httpx.TimeoutException:
            raise ToolError(f"Fetching {url} timed out (the site is slow or not answering).") from None
        except httpx.TooManyRedirects:
            raise ToolError(f"{url} redirects in a loop.") from None
        except httpx.ConnectError as error:
            raise ToolError(f"Could not connect to {url}: the host does not exist, is unreachable, or is not a public website on port 80 or 443 ({str(error)[:150]}).") from None
        except httpx.InvalidURL:
            raise ToolError("url is not a valid web address.") from None
        except httpx.HTTPError as error:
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
    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS
    redirects_left, refreshes_left = MAX_REDIRECTS, MAX_META_REFRESHES
    with httpx.Client(headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1"}, follow_redirects=False, trust_env=True) as client:
        while True:
            final_url, content_type, body, cut, redirects_left = _get(client, url, deadline, redirects_left)
            html = _decode(body, content_type)
            target = _meta_refresh_target(html, final_url) if refreshes_left else None
            if target is None:
                break
            refreshes_left -= 1
            url = _check_url(target)
    plain = content_type.split(";")[0].strip().lower() == "text/plain"
    if plain:
        page = {"text": _tidy(html), "mode": "full"}
    else:
        page = _read(html, mode, lambda: inscriptis.get_text(html))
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
    if _size(text) < SHORT_TEXT_CHARS or any(p in text.lower() for p in JS_PHRASES):
        notes.append(JS_NOTE)
    if notes:
        result["note"] = " ".join(notes)
    return result

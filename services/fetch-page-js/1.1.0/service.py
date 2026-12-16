"""Web page reader (with JavaScript), run by headless Chromium driven by Playwright (Python).

One read-only tool, `fetch_page_js`, opens a public http(s) page in Debian's `chromium` (Playwright's
own browsers are not downloaded; `executable_path` points at the package), lets its JavaScript run
and returns the text the page shows: the main content as Markdown (`mode="main"`, trafilatura on the HTML after
the JavaScript has run) or the browser's `innerText` of the whole page (`mode="full"`).

Network: the call runs under the sandbox's proxy (proxychains, an LD_PRELOAD). Chromium is started
WITHOUT that preload (it does its own networking and the preload breaks it) and instead gets the same
egress proxy as an explicit `--proxy-server`, read from the runtime's proxychains config. The proxy,
not this code, decides what may be reached (public websites on ports 80 and 443 only).
"""

import os
import re
from typing import Literal
from urllib.parse import urlsplit

import trafilatura
from collhive import ToolError, tool

CHROMIUM = "/usr/bin/chromium"
CHROMIUM_FLAGS = [
    "--no-sandbox",  # the container is the sandbox; Chromium's own cannot start without privileges
    "--disable-gpu",
    "--disable-dev-shm-usage",  # /dev/shm is small in a sandbox: use /tmp
    "--disable-background-networking",
    "--mute-audio",
    "--disable-features=OptimizationHints,OptimizationGuideModelDownloading,Translate,MediaRouter,AutofillServerCommunication,CertificateTransparencyComponentUpdater,SafeBrowsing,PrivacySandboxSettings4",
    "--disable-component-update",
    "--disable-sync",
    "--no-pings",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--safebrowsing-disable-auto-update",
    "--disable-default-apps",
    "--no-first-run",
    "--disable-breakpad",
    "--metrics-recording-only",
    "--proxy-bypass-list=accounts.google.com;clients*.google.com;content-autofill.googleapis.com;update.googleapis.com;optimizationguide-pa.googleapis.com;safebrowsing.googleapis.com;*.gvt1.com;*.gvt2.com;<-loopback>",
]
PROXYCHAINS_CONF = "/tmp/collhive-proxychains.conf"
PROXY_LINE = re.compile(r"^\s*http\s+(\S+)\s+(\d{1,5})\s*$", re.MULTILINE)

DEFAULT_MAX_CHARS = 20000
MIN_MAX_CHARS = 1000
MAX_MAX_CHARS = 100000
DEFAULT_WAIT_SECONDS = 1.0
MAX_WAIT_SECONDS = 10.0
NAVIGATION_TIMEOUT_MS = 25000  # + the wait (at most 10 s) + start-up stays under call_timeout_seconds (60)
MAX_URL_CHARS = 2048
# Converting the page takes time (up to about 6 s for 1 MB of HTML in the worst case measured): the HTML handed to
# trafilatura is capped, so fetch + conversion stays well under call_timeout_seconds (60).
MAX_HTML_CHARS = 1_000_000
BLOCKED_RESOURCES = ("image", "font", "media")  # the text does not need them; they cost time and memory
TEXT_TYPES = ("text/", "application/xhtml+xml", "application/xml")
ALLOWED_SCHEMES = ("http:", "https:", "data:", "blob:", "about:")
# What the egress proxy answers (as a small HTML/text page) to a plain-http request it refuses or cannot
# complete. HTTPS requests are refused at the tunnel instead and surface as a connection error.
PROXY_REFUSAL_STATUSES = (403, 429, 502, 503, 504)
PROXY_REFUSAL_TEXTS = (
    "the destination is not a public address",
    "the destination is not allowed for this sandbox",
    "no egress rule for this sandbox",
    "the egress rules are not available",
    "the name could not be resolved",
    "the name did not resolve in time",
    "the destination refused the connection",
    "too many connections",
    "too many connections from this sandbox",
)
PROXY_REFUSAL_PORT = re.compile(r"^port \d+ is not allowed$")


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


def _proxy_server() -> str | None:
    """The egress proxy of this sandbox as `http://host:port`, from the runtime's proxychains config;
    None when the sandbox has no proxy (no network, or a local test)."""
    try:
        with open(PROXYCHAINS_CONF, encoding="utf-8") as handle:
            found = PROXY_LINE.search(handle.read())
    except OSError:
        return None
    return f"http://{found.group(1)}:{found.group(2)}" if found else None


def _browser_env() -> dict:
    """The environment of Chromium: this call's, without the proxychains preload."""
    return {k: v for k, v in os.environ.items() if k != "LD_PRELOAD" and not k.startswith("PROXYCHAINS_")}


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


THREAD_LIMIT_MESSAGE = (
    "The browser could not start: the sandbox's thread limit is too low for it "
    "(an administrator must raise this service's call_nproc to 256)."
)
# Chromium dying right after it launched is what a thread limit looks like from the page calls.
BROWSER_GONE_MARKERS = ("has been closed", "Target crashed", "Target closed", "Browser closed")


def _browser_failure(error: Exception, what: str) -> ToolError:
    """Short message for a Playwright failure while the browser starts or opens its page."""
    message = str(error)
    if "pthread_create" in message or any(m in message for m in BROWSER_GONE_MARKERS):
        return ToolError(THREAD_LIMIT_MESSAGE)
    detail = message.strip().splitlines()[0][:200] if message.strip() else type(error).__name__
    return ToolError(f"{what}: {detail}")


def _explain(error: Exception, url: str) -> ToolError:
    message = str(error)
    if "pthread_create" in message:
        return ToolError(THREAD_LIMIT_MESSAGE)
    if "Timeout" in type(error).__name__ or "Timeout" in message:
        return ToolError(f"Loading {url} took too long; the site may be slow or blocking automated browsers.")
    if "Download is starting" in message:
        return ToolError(f"{url} is a file download, not a web page.")
    if "ERR_NAME_NOT_RESOLVED" in message:
        return ToolError(
            f"{url} cannot be fetched: this tool does not reach the Google service hosts that the browser "
            "itself uses (accounts.google.com, update.googleapis.com and similar)."
        )
    if "ERR_ADDRESS_UNREACHABLE" in message:
        return ToolError(f"{url} cannot be reached: there is no route to that address from this sandbox.")
    if "ERR_TUNNEL_CONNECTION_FAILED" in message or "ERR_PROXY_CONNECTION_FAILED" in message:
        return ToolError(
            f"Could not connect to {url}: the host does not exist or is unreachable, or it is not a public "
            "website on port 80 or 443 (private addresses and other ports are refused)."
        )
    if "ERR_CONNECTION_REFUSED" in message or "ERR_CONNECTION_TIMED_OUT" in message or "ERR_CONNECTION_RESET" in message:
        return ToolError(f"Could not connect to {url}: the server refused or dropped the connection.")
    if "ERR_CERT" in message or "ERR_SSL" in message:
        return ToolError(f"The secure connection to {url} failed (certificate or TLS error).")
    if "ERR_TOO_MANY_REDIRECTS" in message:
        return ToolError(f"{url} redirects in a loop.")
    detail = message.strip().splitlines()[0][:200] if message.strip() else type(error).__name__
    return ToolError(f"Could not load {url}: {detail}")


@tool(read_only=True)
def fetch_page_js(context, url: str, max_chars: int = DEFAULT_MAX_CHARS, wait: float = DEFAULT_WAIT_SECONDS, mode: Literal["main", "full"] = "main"):
    """Fetch a public web page with its JavaScript run, and return the text it shows.

    By default returns only the main content (the article text as Markdown) with the page's title,
    author and date when it has them, leaving out menus, banners and footers. For pages that are not
    articles (search results, listings, tables, forums) use mode "full", which returns everything the
    page shows; if "main" finds almost no text the whole page is returned anyway, with a note.

    Slow (about 6 seconds a page): prefer fetch_page, which is fast but runs no JavaScript, and use
    this one when that returns little or asks for JavaScript (single-page apps, content loaded after
    the page opens). Logins, cookie walls and bot checks are not handled. Only http:// and https://
    addresses of public websites work.

    Args:
        url: The full web address, starting with http:// or https://.
        max_chars: The most text to return (1000 to 100000); longer pages are cut and say so. Menus and
            banners count too, so use a larger value for long articles.
        wait: Extra seconds to wait after the page has loaded, for content that appears late (0 to 10).
        mode: "main" for the article or main text only (default), "full" for the whole page.
    """
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    url = _check_url(url)
    if mode not in ("main", "full"):
        raise ToolError('mode must be "main" or "full".')
    limit = min(max(int(max_chars), MIN_MAX_CHARS), MAX_MAX_CHARS)
    extra_wait = min(max(float(wait), 0.0), MAX_WAIT_SECONDS)
    args = list(CHROMIUM_FLAGS)
    proxy = _proxy_server()
    if proxy:
        args.append(f"--proxy-server={proxy}")

    def gate(route):
        request = route.request
        if request.resource_type in BLOCKED_RESOURCES or not request.url.lower().startswith(ALLOWED_SCHEMES):
            route.abort()
        else:
            route.continue_()

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                executable_path=CHROMIUM, headless=True, args=args, env=_browser_env()
            )
        except PlaywrightError as error:
            raise _browser_failure(error, "The browser could not start") from None
        try:
            try:
                page = browser.new_context(accept_downloads=False, service_workers="block").new_page()
            except PlaywrightError as error:
                raise _browser_failure(error, "The browser could not open a page") from None
            page.route("**/*", gate)
            seen = {}
            page.on(
                "response",
                lambda r: seen.update(status=r.status, url=r.url) if r.request.is_navigation_request() and r.frame == page.main_frame else None,
            )
            try:
                response = page.goto(url, wait_until="load", timeout=NAVIGATION_TIMEOUT_MS)
            except PlaywrightError as error:
                if "ERR_HTTP_RESPONSE_CODE_FAILURE" in str(error) and seen:
                    # An error status with no body (e.g. a bare 404): report the status, empty text.
                    response = None
                elif any(m in str(error) for m in BROWSER_GONE_MARKERS) and not seen:
                    raise _browser_failure(error, f"Could not load {url}") from None
                else:
                    raise _explain(error, url) from None
            if response is None and seen:
                status, raw, html, final_url = seen["status"], "", "", seen["url"]
            else:
                status = response.status if response else None
                kind = ((response.headers.get("content-type") if response else "") or "").split(";")[0].strip().lower()
                if kind and not kind.startswith(TEXT_TYPES):
                    raise ToolError(f"{url} is not a web page (content type {kind}); only HTML and text pages are read.")
                if extra_wait:
                    page.wait_for_timeout(int(extra_wait * 1000))
                try:
                    raw = page.evaluate("document.body ? document.body.innerText : (document.documentElement ? document.documentElement.textContent : '')")
                    html = page.content() if mode == "main" else ""
                except PlaywrightError as error:
                    if any(m in str(error) for m in BROWSER_GONE_MARKERS):
                        raise _browser_failure(error, f"Could not read {url}") from None
                    raise _explain(error, url) from None
                final_url = page.url
        finally:
            browser.close()
    whole = _tidy("\n".join(line.strip() for line in (raw or "").split("\n")))
    if status in PROXY_REFUSAL_STATUSES and (whole.lower() in PROXY_REFUSAL_TEXTS or PROXY_REFUSAL_PORT.match(whole.lower())):
        raise ToolError(
            f"Could not reach {url}: the sandbox's network proxy answered \"{whole}\". Only public websites "
            "on ports 80 and 443 can be reached."
        )
    if not whole and status is not None and status >= 400:
        return {"text": "", "mode": "full", "final_url": final_url, "status": status}
    if not whole:
        raise ToolError(f"The page at {url} shows no text (HTTP status {status}).")
    shortened = len(html) > MAX_HTML_CHARS
    page = _read(html[:MAX_HTML_CHARS], mode, lambda: whole)
    if shortened and page["mode"] == "main":
        page["note"] = (
            f"The page is very large: only its first {MAX_HTML_CHARS:,} characters of HTML were read for "
            "the main content, so text further down is missing; use mode=full to read the rest."
        )
    text = page["text"]
    if len(text) > limit:
        text = (
            text[:limit]
            + f"\n\n[Cut: showing the first {limit} of {len(text)} characters. Ask for a larger max_chars "
            f"(up to {MAX_MAX_CHARS}) to read more.]"
        )
    return {**page, "text": text, "final_url": final_url, "status": status}

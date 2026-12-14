"""Web page reader (text browser), run by the w3m text browser (Python).

One read-only tool, `fetch_page`, fetches a public http(s) page and returns it
as plain text. The call runs under the sandbox's proxy (proxychains), which the
w3m child process inherits, so nothing here configures a proxy.
"""

import subprocess
from urllib.parse import urlsplit

from collhive import ToolError, tool

W3M = "w3m"
DUMP_COLUMNS = 100
DEFAULT_MAX_CHARS = 20000
MIN_MAX_CHARS = 1000
MAX_MAX_CHARS = 100000
FETCH_TIMEOUT_SECONDS = 25  # under the definition's call_timeout_seconds (30)
MAX_URL_CHARS = 2048
SHORT_TEXT_CHARS = 100  # fewer non-whitespace characters than this suggests a page that needs JavaScript
JS_PHRASES = ("enable javascript", "enable java script", "javascript is required", "javascript is disabled", "requires javascript", "turn on javascript", "javascript must be enabled")
JS_NOTE = "This page may need JavaScript, which this tool does not run; the text above may be incomplete."
MAX_OUTPUT_BYTES = 8 * 1024 * 1024  # what is read from w3m before the rest is dropped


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


@tool(read_only=True)
def fetch_page(context, url: str, max_chars: int = DEFAULT_MAX_CHARS):
    """Fetch a public web page and return its text.

    Returns the text of the HTML the server sends, rendered by a text browser.
    It runs no JavaScript, so a page built in the browser (single-page apps,
    content loaded after the page opens) may come back nearly empty or as an
    "enable JavaScript" shell; logins, cookie walls and bot checks are not
    handled. Only http:// and https:// addresses of public websites work.

    Args:
        url: The full web address, starting with http:// or https://.
        max_chars: The most text to return (1000 to 100000); longer pages are cut.
    """
    url = _check_url(url)
    limit = min(max(int(max_chars), MIN_MAX_CHARS), MAX_MAX_CHARS)
    argv = [
        W3M, "-dump", "-no-cookie", "-no-mouse", "-cols", str(DUMP_COLUMNS),
        "-o", "display_charset=UTF-8", "-o", "document_charset=UTF-8",
        url,
    ]
    try:
        done = subprocess.run(  # noqa: S603 - argv list, no shell, URL checked above
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=FETCH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise ToolError(f"Fetching {url} took longer than {FETCH_TIMEOUT_SECONDS} seconds.") from None
    except OSError as error:
        raise ToolError(f"The text browser could not start: {error}") from None
    text = done.stdout[:MAX_OUTPUT_BYTES].decode("utf-8", "replace").strip()
    if done.returncode != 0 or not text:
        detail = done.stderr.decode("utf-8", "replace").strip()[:300]
        reason = f"exit code {done.returncode}" if done.returncode else "the page had no text"
        raise ToolError(f"Could not fetch {url} ({reason}{': ' + detail if detail else ''}).")
    result = {"url": url, "text": text[:limit]}
    if len(text) > limit:
        result["truncated"] = f"Cut at {limit} of {len(text)} characters; ask for a larger max_chars (up to {MAX_MAX_CHARS}) to read more."
    if sum(not c.isspace() for c in text) < SHORT_TEXT_CHARS or any(p in text.lower() for p in JS_PHRASES):
        result["note"] = JS_NOTE
    return result

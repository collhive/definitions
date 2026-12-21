"""Web search through a private SearXNG metasearch server, in Python.

SearXNG runs as the `searxng` daemon declared in definition.yaml and listens on 127.0.0.1:8888 inside the
service's container; these tools only talk to it over the loopback (which never goes through the egress
proxy; SearXNG's own requests to the public engines do). The standard library is enough for the client.
"""

import http.client
import json
import re
from typing import Literal
from urllib.parse import urlencode, urlsplit

from collhive import ToolError, tool

SEARXNG_HOST = "127.0.0.1"
SEARXNG_PORT = 8888
REQUEST_TIMEOUT_SECONDS = 30.0  # below the service's call limit (45 s); SearXNG's own engine limit is 15 s
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_RESULTS = 10
MAX_MAX_RESULTS = 30
MAX_QUERY_CHARS = 500
MAX_SNIPPET_CHARS = 500
MAX_TITLE_CHARS = 300
MAX_ENGINES = 8  # engines named in one call; SearXNG starts a thread per engine and the daemon's memory is limited
MAX_ERROR_CHARS = 200
LANGUAGE = re.compile(r"(?:all|auto|[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?)")


def _get_json(path: str, params: dict | None = None):
    """GET a JSON document from the local SearXNG server."""
    target = path + ("?" + urlencode(params) if params else "")
    connection = http.client.HTTPConnection(SEARXNG_HOST, SEARXNG_PORT, timeout=REQUEST_TIMEOUT_SECONDS)
    try:
        connection.request("GET", target, headers={"Accept": "application/json", "User-Agent": "collhive-web-search"})
        response = connection.getresponse()
        body = response.read(MAX_RESPONSE_BYTES + 1)
    except ConnectionRefusedError as exc:
        raise ToolError("The search server (SearXNG) is not running yet or has stopped; try again in a minute.") from exc
    except TimeoutError as exc:
        raise ToolError("The search server did not answer in time; try again, or use fewer engines.") from exc
    except OSError as exc:
        raise ToolError(f"The search server could not be reached ({exc.__class__.__name__}); try again in a minute.") from exc
    finally:
        connection.close()
    if response.status != 200:
        raise ToolError(f"The search server answered with HTTP {response.status}{_error_detail(body)}.")
    if len(body) > MAX_RESPONSE_BYTES:
        raise ToolError("The search server's answer is too large.")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise ToolError("The search server did not return JSON.") from exc


def _error_detail(body: bytes) -> str:
    """The server's own explanation of an error, if its body has one: ": <text>" or an empty string."""
    text = ""
    try:
        document = json.loads(body)
        if isinstance(document, dict):
            text = str(document.get("error") or document.get("message") or "")
    except ValueError:
        text = body[:MAX_ERROR_CHARS].decode("utf-8", "replace") if body[:1] not in (b"<", b"") else ""
    text = " ".join(text.split())[:MAX_ERROR_CHARS]
    return f": {text}" if text else ""


def _engine_list() -> list[dict]:
    """The enabled engines from SearXNG's /config: name, categories, shortcut, time_range_support."""
    config = _get_json("/config")
    engines = config.get("engines") if isinstance(config, dict) else None
    if not isinstance(engines, list):
        raise ToolError("The search server returned an unexpected configuration.")
    return [
        {
            "name": e["name"],
            "categories": list(e.get("categories") or []),
            "shortcut": e.get("shortcut") or "",
            "time_range_support": bool(e.get("time_range_support")),
        }
        for e in engines
        if isinstance(e, dict) and e.get("enabled") and isinstance(e.get("name"), str)
    ]


def _resolve_engines(requested: str, available: list[dict]) -> list[dict]:
    """The enabled engines named in a comma-separated string (case-insensitive), or a ToolError naming the valid ones."""
    by_name = {e["name"].lower(): e for e in available}
    chosen, unknown = [], []
    for raw in requested.split(","):
        name = raw.strip()
        if not name:
            continue
        engine = by_name.get(name.lower())
        if engine is None:
            unknown.append(name)
        elif engine not in chosen:
            chosen.append(engine)
    if unknown:
        valid = ", ".join(sorted(e["name"] for e in available))
        raise ToolError(f"Unknown or disabled engine(s): {', '.join(unknown)}. Valid engines: {valid}.")
    if len(chosen) > MAX_ENGINES:
        raise ToolError(f"Name at most {MAX_ENGINES} engines in one call (got {len(chosen)}); or use categories instead.")
    if not chosen:
        raise ToolError("engines is empty; give engine names separated by commas, or leave it out.")
    return chosen


def _clip(text, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _is_web_address(url) -> bool:
    """An absolute http(s) address with a host. (Some engines return fragments such as "http:///go/v1/..." that open nothing.)"""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def _shape_results(raw: dict, limit: int) -> list[dict]:
    """The regular results, then the infoboxes (Wikipedia and Wikidata answer only with those), without repeated addresses."""
    shaped, seen = [], set()

    def add(title, url, snippet, engines, published):
        if not _is_web_address(url) or url in seen or len(shaped) >= limit:
            return
        seen.add(url)
        entry = {
            "title": _clip(title, MAX_TITLE_CHARS) or url,
            "url": url,
            "snippet": _clip(snippet, MAX_SNIPPET_CHARS),
            "engines": [str(e) for e in engines or [] if e],
        }
        if published:
            entry["published"] = str(published)
        shaped.append(entry)

    for item in raw.get("results") or []:
        if isinstance(item, dict):
            add(item.get("title"), item.get("url"), item.get("content"), item.get("engines"), item.get("publishedDate"))
    for box in raw.get("infoboxes") or []:
        if not isinstance(box, dict):
            continue
        url = box.get("id")
        if not _is_web_address(url):
            urls = [u.get("url") for u in box.get("urls") or [] if isinstance(u, dict)]
            url = next((u for u in urls if _is_web_address(u)), None)
        add(box.get("infobox") or box.get("title"), url, box.get("content"), box.get("engines") or [box.get("engine")], None)
    return shaped


def _shape_unresponsive(raw: dict) -> list[dict]:
    shaped = []
    for item in raw.get("unresponsive_engines") or []:
        if isinstance(item, (list, tuple)) and item:
            shaped.append({"engine": str(item[0]), "reason": str(item[1]) if len(item) > 1 else ""})
    return shaped


@tool(read_only=True)
def web_search(
    context,
    query: str,
    max_results: int = DEFAULT_MAX_RESULTS,
    language: str | None = None,
    time_range: Literal["day", "week", "month", "year"] | None = None,
    categories: Literal["general", "news", "science", "it"] = "general",
    engines: str | None = None,
):
    """Search the web and return titles, addresses and snippets (not the pages themselves).

    Asks several public search engines at once through a private SearXNG server and merges the answers.
    To read a result, give its url to a page reader tool. The engines are public services that may
    refuse or slow down automated clients, so some may be missing from an answer; the ones that did not
    answer are listed in unresponsive_engines. Use list_search_engines to see the engines.

    Args:
        query: What to search for (up to 500 characters).
        max_results: The most results to return (1 to 30, default 10).
        language: A language code such as "en", "de" or "en-US", or "all"; leave out for the engines' default.
        time_range: Only results from the last "day", "week", "month" or "year". Engines that cannot filter by date are skipped.
        categories: Which kind of engines to ask: "general" (default), "news", "science" or "it". Ignored when engines is given.
        engines: Ask only these engines instead (at most 8): names separated by commas, as list_search_engines shows them (for example "wikipedia,duckduckgo").
    """
    query = (query or "").strip()
    if not query:
        raise ToolError("query must not be empty.")
    if len(query) > MAX_QUERY_CHARS:
        raise ToolError(f"query must be at most {MAX_QUERY_CHARS} characters.")
    limit = min(max(int(max_results), 1), MAX_MAX_RESULTS)
    if categories not in ("general", "news", "science", "it"):
        raise ToolError('categories must be "general", "news", "science" or "it".')
    if time_range is not None and time_range not in ("day", "week", "month", "year"):
        raise ToolError('time_range must be "day", "week", "month" or "year".')
    params = {"q": query, "format": "json"}
    if language:
        language = language.strip()
        if not LANGUAGE.fullmatch(language):
            raise ToolError('language must be a code such as "en", "de" or "en-US", or "all".')
        params["language"] = language
    if time_range:
        params["time_range"] = time_range

    available = _engine_list()
    if engines is not None and engines.strip():
        queried = _resolve_engines(engines, available)
        params["engines"] = ",".join(e["name"] for e in queried)
    else:
        queried = [e for e in available if categories in e["categories"]]
        params["categories"] = categories
    if time_range:
        capable = [e for e in queried if e["time_range_support"]]
        if not capable:
            names = ", ".join(e["name"] for e in queried) or "none"
            raise ToolError(f"None of the selected engines ({names}) can filter by date; leave time_range out or choose other engines or a category.")
        queried = capable

    raw = _get_json("/search", params)
    if not isinstance(raw, dict):
        raise ToolError("The search server returned an unexpected answer.")
    results = _shape_results(raw, limit)
    unresponsive = _shape_unresponsive(raw)
    silent = {u["engine"] for u in unresponsive}
    if not results and unresponsive and all(e["name"] in silent for e in queried):
        reasons = "; ".join(f"{u['engine']}: {u['reason']}" for u in unresponsive)
        raise ToolError(f"No search engine answered ({reasons}). The engines may be blocking this server or the network may be unavailable; try again later or with other engines.")
    return {"query": query, "results": results, "unresponsive_engines": unresponsive}


@tool(read_only=True)
def list_search_engines(context):
    """List the search engines web_search can use.

    Returns each enabled engine with its name (what the engines argument of web_search takes), its
    categories and its short code. Engines marked time_range_support can filter by date.
    """
    engines = _engine_list()
    engines.sort(key=lambda e: e["name"])
    return {"engines": engines}

"""Tests of services/web-search/1.0.0, with saved SearXNG answers and no internet.

The tools are run against a small HTTP server on 127.0.0.1 in this process that plays SearXNG (saved
/config and /search documents). The daemon's launcher, which lives in definition.yaml, is run in a
temporary directory with SearXNG replaced by stubs.
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import re
import runpy
import stat
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "_collhive_stub"))

from collhive import ToolError  # noqa: E402  (the stub)

VERSION = HERE.parent / "services" / "web-search" / "1.0.0"
FIXTURES = HERE / "fixtures" / "searxng"


def _load():
    sys.dont_write_bytecode = True  # never leave a __pycache__ inside a version folder
    spec = importlib.util.spec_from_file_location("web_search_under_test", VERSION / "service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


svc = _load()


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeSearxng:
    """Serves /config and /search from saved documents and records the requests it gets."""

    def __init__(self):
        self.config = _fixture("config.json")
        self.search = _fixture("search_results.json")
        self.raw: dict[str, tuple[int, bytes]] = {}  # path -> (status, body), overrides the documents
        self.requests: list[tuple[str, dict]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parts = urlsplit(self.path)
                owner.requests.append((parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}))
                if parts.path in owner.raw:
                    status, body = owner.raw[parts.path]
                else:
                    document = owner.config if parts.path == "/config" else owner.search
                    status, body = 200, json.dumps(document).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def searches(self) -> list[dict]:
        return [params for path, params in self.requests if path == "/search"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake(monkeypatch):
    server = FakeSearxng()
    monkeypatch.setattr(svc, "SEARXNG_PORT", server.port)
    yield server
    server.close()


# --- web_search: request building ---


def test_default_request(fake):
    out = svc.web_search(None, "python programming")
    (params,) = fake.searches()
    assert params == {"q": "python programming", "format": "json", "categories": "general"}
    assert out["query"] == "python programming"


def test_time_range_and_category_with_capable_engine(fake):
    svc.web_search(None, "python", language="de", time_range="week", categories="general")
    (params,) = fake.searches()
    assert params == {"q": "python", "format": "json", "language": "de", "time_range": "week", "categories": "general"}


def test_engines_are_sent_without_categories(fake):
    svc.web_search(None, "python", engines="Wikipedia, brave", categories="news")
    (params,) = fake.searches()
    assert params["engines"] == "wikipedia,brave"
    assert "categories" not in params


@pytest.mark.parametrize("bad", ["", "   ", "x" * 501])
def test_bad_query(fake, bad):
    with pytest.raises(ToolError):
        svc.web_search(None, bad)
    assert fake.requests == []


@pytest.mark.parametrize("language", ["en US", "english-language-x", "e", "en/../x", "de&engines=x", "en_US"])
def test_bad_language(fake, language):
    with pytest.raises(ToolError, match="language"):
        svc.web_search(None, "python", language=language)
    assert fake.requests == []


@pytest.mark.parametrize("language", ["en", "de", "en-US", "pt-BR", "all", "auto"])
def test_good_language(fake, language):
    svc.web_search(None, "python", language=language)
    assert fake.searches()[0]["language"] == language


def test_query_is_url_encoded(fake):
    svc.web_search(None, "a&b=c d#e")
    assert fake.searches()[0]["q"] == "a&b=c d#e"


# --- web_search: engine validation ---


def test_unknown_engine_names_the_valid_ones(fake):
    with pytest.raises(ToolError) as err:
        svc.web_search(None, "python", engines="wikipedia,nosuch")
    message = str(err.value)
    assert "nosuch" in message and "duckduckgo" in message and "wikipedia" in message
    assert fake.searches() == []


def test_disabled_engine_is_refused_and_not_listed(fake):
    with pytest.raises(ToolError) as err:
        svc.web_search(None, "python", engines="mojeek")
    assert "mojeek" in str(err.value).split("Valid engines:")[0]
    assert "mojeek" not in str(err.value).split("Valid engines:")[1]


def test_repeated_engine_names_count_once(fake):
    svc.web_search(None, "python", engines="wikipedia, Wikipedia,wikipedia")
    assert fake.searches()[0]["engines"] == "wikipedia"


def test_at_most_eight_engines(fake):
    names = [e["name"] for e in fake.config["engines"] if e["enabled"]]
    assert len(names) >= 9
    svc.web_search(None, "python", engines=",".join(names[:8]))
    with pytest.raises(ToolError, match="at most 8 engines"):
        svc.web_search(None, "python", engines=",".join(names[:9]))
    assert len(fake.searches()) == 1


def test_empty_engines_list(fake):
    with pytest.raises(ToolError, match="engines is empty"):
        svc.web_search(None, "python", engines=" , ")


def test_blank_engines_means_not_given(fake):
    svc.web_search(None, "python", engines="  ")
    assert fake.searches()[0]["categories"] == "general"


def test_time_range_with_engines_that_cannot_filter(fake):
    with pytest.raises(ToolError, match="filter by date"):
        svc.web_search(None, "python", engines="wikipedia", time_range="day")
    assert fake.searches() == []


# --- web_search: response shaping ---


def test_results_are_shaped(fake):
    out = svc.web_search(None, "python programming language")
    assert out["unresponsive_engines"] == []
    first, second = out["results"][:2]
    assert first == {
        "title": first["title"],
        "url": "https://en.wikipedia.org/wiki/Python",
        "snippet": first["snippet"],
        "engines": ["wikipedia"],
    }
    assert "published" not in first  # publishedDate is null in the saved answer
    assert second["engines"] == ["arxiv"] and second["published"] == "2020-10-28T09:01:27"
    for result in out["results"]:
        assert set(result) <= {"title", "url", "snippet", "engines", "published"}


def test_addresses_without_a_host_are_dropped(fake):
    # the saved answer has two Brave results whose address is "http:///go/v1/..." (no host), which open nothing
    raw = fake.search["results"]
    assert sum(1 for r in raw if r["url"].startswith("http:///")) == 2
    out = svc.web_search(None, "python programming language")
    assert len(out["results"]) == len(raw) - 2
    assert all(r["url"].startswith(("http://", "https://")) and "///" not in r["url"] for r in out["results"])


@pytest.mark.parametrize("url", ["", "ftp://x.example/a", "javascript:alert(1)", "//x.example/a", "https:///a", "http://[bad", None, 5])
def test_unusable_addresses_are_dropped(fake, url):
    fake.search = {"results": [{"url": url, "title": "t"}, {"url": "https://ok.example/", "title": "ok"}], "unresponsive_engines": []}
    assert [r["url"] for r in svc.web_search(None, "x")["results"]] == ["https://ok.example/"]


def test_max_results_caps_and_clamps(fake):
    assert len(svc.web_search(None, "python", max_results=2)["results"]) == 2
    assert len(svc.web_search(None, "python", max_results=0)["results"]) == 1
    assert len(svc.web_search(None, "python", max_results=999)["results"]) == 4  # all the usable ones in the fixture; the cap is 30
    assert svc.MAX_MAX_RESULTS == 30


def test_max_results_never_exceeds_thirty(fake):
    fake.search = {"results": [{"url": f"https://r{i}.example/", "title": f"r{i}"} for i in range(60)], "unresponsive_engines": []}
    assert len(svc.web_search(None, "x", max_results=500)["results"]) == 30
    assert len(svc.web_search(None, "x")["results"]) == 10


def test_published_date_and_partial_unresponsive(fake):
    fake.search = _fixture("search_news_partial.json")
    out = svc.web_search(None, "python", categories="news")
    assert out["results"][0]["published"] == "2024-12-18T10:54:41"
    assert out["unresponsive_engines"] == [{"engine": "duckduckgo news", "reason": "access denied"}]


def test_long_snippet_is_clipped_and_odd_items_skipped(fake):
    fake.search = {
        "results": [
            {"url": "https://a.example/", "title": "A", "content": "word " * 500, "engines": ["brave"]},
            {"title": "no url"},
            "not a dict",
            {"url": "https://b.example/", "title": "", "content": None, "engines": []},
        ],
        "unresponsive_engines": [],
    }
    out = svc.web_search(None, "x")
    assert [r["url"] for r in out["results"]] == ["https://a.example/", "https://b.example/"]
    assert len(out["results"][0]["snippet"]) <= svc.MAX_SNIPPET_CHARS
    assert out["results"][1]["title"] == "https://b.example/"


def test_repeated_addresses_are_listed_once(fake):
    fake.search = {
        "results": [
            {"url": "https://a.example/", "title": "first", "engines": ["brave"]},
            {"url": "https://a.example/", "title": "second", "engines": ["duckduckgo"]},
            {"url": "https://b.example/", "title": "b", "engines": ["brave"]},
        ],
        "unresponsive_engines": [],
    }
    out = svc.web_search(None, "x")
    assert [(r["url"], r["title"]) for r in out["results"]] == [("https://a.example/", "first"), ("https://b.example/", "b")]


def test_infoboxes_become_results_after_the_regular_ones(fake):
    # Wikipedia and Wikidata answer only with infoboxes
    fake.search = _fixture("search_infoboxes.json")
    out = svc.web_search(None, "python programming language", engines="wikipedia,wikidata")
    (box,) = out["results"]
    assert box["title"] == "Python (programming language)"
    assert box["url"] == "https://en.wikipedia.org/wiki/Python_(programming_language)"
    assert box["snippet"].startswith("Python is a high-level")
    assert box["engines"] == ["wikipedia", "wikidata"]


def test_infobox_order_dedup_and_fallback_address(fake):
    fake.search = {
        "results": [{"url": "https://a.example/", "title": "a", "engines": ["brave"]}],
        "infoboxes": [
            {"infobox": "A again", "id": "https://a.example/", "content": "dup", "engine": "wikipedia"},
            {"infobox": "No id", "id": "not an address", "urls": [{"url": "ftp://x"}, {"url": "https://b.example/x"}], "content": "c", "engine": "wikidata"},
            {"infobox": "Nothing usable", "id": None, "urls": []},
            "junk",
        ],
        "unresponsive_engines": [],
    }
    out = svc.web_search(None, "x")
    assert [(r["url"], r["engines"]) for r in out["results"]] == [("https://a.example/", ["brave"]), ("https://b.example/x", ["wikidata"])]
    assert len(svc.web_search(None, "x", max_results=1)["results"]) == 1


def test_infoboxes_alone_are_not_a_failure(fake):
    fake.search = {"results": [], "infoboxes": [{"infobox": "T", "id": "https://t.example/", "content": "c", "engines": ["wikipedia"]}], "unresponsive_engines": [["duckduckgo", "x"], ["brave", "x"], ["wikipedia", "x"], ["wikidata", "x"]]}
    assert len(svc.web_search(None, "x")["results"]) == 1


def test_empty_results_are_not_an_error(fake):
    fake.search = _fixture("search_empty.json")
    assert svc.web_search(None, "zzzz") == {"query": "zzzz", "results": [], "unresponsive_engines": []}


def test_no_engine_answered_is_an_error(fake):
    fake.search = _fixture("search_all_unresponsive.json")
    with pytest.raises(ToolError, match="No search engine answered") as err:
        svc.web_search(None, "python")
    assert "access denied" in str(err.value)


def test_empty_with_some_engines_unresponsive_is_not_an_error(fake):
    fake.search = {"results": [], "unresponsive_engines": [["duckduckgo", "access denied"]]}
    out = svc.web_search(None, "python")  # brave and wikipedia answered with nothing
    assert out["results"] == [] and out["unresponsive_engines"] == [{"engine": "duckduckgo", "reason": "access denied"}]


def test_time_range_only_counts_the_engines_that_were_asked(fake):
    # wikipedia and wikidata cannot filter by date and are not asked; duckduckgo and brave are, and both failed
    fake.search = {"results": [], "unresponsive_engines": [["duckduckgo", "access denied"], ["brave", "timeout"]]}
    with pytest.raises(ToolError, match="No search engine answered"):
        svc.web_search(None, "python", time_range="week")
    assert fake.searches()[0]["time_range"] == "week"


def test_no_engine_answered_for_a_named_engine(fake):
    fake.search = {"results": [], "unresponsive_engines": [["arxiv", "timeout"]]}
    with pytest.raises(ToolError, match="No search engine answered"):
        svc.web_search(None, "python", engines="arxiv")


# --- web_search: server problems ---


def test_server_not_ready(monkeypatch):
    server = FakeSearxng()
    port = server.port
    server.close()  # nothing listens on the port now
    monkeypatch.setattr(svc, "SEARXNG_PORT", port)
    with pytest.raises(ToolError, match="not running yet"):
        svc.web_search(None, "python")
    with pytest.raises(ToolError, match="not running yet"):
        svc.list_search_engines(None)


def test_http_error_and_bad_json(fake):
    fake.raw["/search"] = (429, b"too many requests")
    with pytest.raises(ToolError, match="HTTP 429"):
        svc.web_search(None, "python")
    fake.raw["/search"] = (400, b'{"error": "invalid  language\\n code"}')
    with pytest.raises(ToolError, match="HTTP 400: invalid language code"):
        svc.web_search(None, "python")
    fake.raw["/search"] = (500, b"<html>boom</html>")
    with pytest.raises(ToolError) as err:
        svc.web_search(None, "python")
    assert str(err.value) == "The search server answered with HTTP 500."
    fake.raw["/search"] = (200, b"<html>not json</html>")
    with pytest.raises(ToolError, match="did not return JSON"):
        svc.web_search(None, "python")
    fake.raw["/search"] = (200, b"[1, 2]")
    with pytest.raises(ToolError, match="unexpected"):
        svc.web_search(None, "python")


def test_oversized_answer(fake, monkeypatch):
    monkeypatch.setattr(svc, "MAX_RESPONSE_BYTES", 100)
    with pytest.raises(ToolError, match="too large"):
        svc.web_search(None, "python")


def test_unexpected_config(fake):
    fake.raw["/config"] = (200, b'{"engines": "no"}')
    with pytest.raises(ToolError, match="unexpected configuration"):
        svc.list_search_engines(None)


# --- list_search_engines ---


def test_list_search_engines(fake):
    out = svc.list_search_engines(None)["engines"]
    names = [e["name"] for e in out]
    assert names == sorted(names)
    assert "mojeek" not in names  # disabled in the saved /config
    by_name = {e["name"]: e for e in out}
    assert by_name["wikipedia"] == {"name": "wikipedia", "categories": ["general"], "shortcut": "wp", "time_range_support": False}
    assert "news" in by_name["brave.news"]["categories"]
    assert by_name["brave"]["time_range_support"] is True


def test_tool_decorators(fake):
    assert svc.web_search.__collhive_tool__ == (True, False)
    assert svc.list_search_engines.__collhive_tool__ == (True, False)


# --- the daemon's launcher ---


def _daemon():
    definition = yaml.safe_load((VERSION / "definition.yaml").read_text(encoding="utf-8"))
    (daemon,) = definition["daemons"]
    return definition, daemon


class Launched:
    """What the daemon's launcher did when run with SearXNG replaced by stubs."""

    def __init__(self):
        self.stack_sizes: list[int] = []
        self.modules_run: list[str] = []
        self.version_frozen = None
        self.settings: dict = {}
        self.settings_path = ""
        self.stream = io.StringIO()
        self.root_logger = logging.getLogger()


def _launch(tmp_path: Path, monkeypatch, *, run=None, settings_edit=None) -> Launched:
    """Run the daemon's command (the launcher in its env) in `tmp_path` as TMPDIR, with a PATH that has no git, with
    `searx` and `runpy.run_module` replaced; `run` is called in place of SearXNG's server."""
    _, daemon = _daemon()
    assert daemon["command"][1] == "-c"
    launched = Launched()
    for name, value in daemon["env"].items():  # the runner gives the daemon its env
        monkeypatch.setenv(name, value)
    if settings_edit:
        monkeypatch.setenv("WEB_SEARCH_SETTINGS", json.dumps(settings_edit(json.loads(daemon["env"]["WEB_SEARCH_SETTINGS"]))))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "no-git-here"))
    monkeypatch.delenv("SEARXNG_SETTINGS_PATH", raising=False)

    def forbidden(*args, **kwargs):
        raise FileNotFoundError("git")  # what a missing git does in the image

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "check_output", forbidden)

    # the stand-in for the logging set-up `import searx` does: one root handler writing to a buffer
    handler = logging.StreamHandler(launched.stream)
    handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s: %(message)s"))
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    root.handlers = [handler]
    monkeypatch.setitem(sys.modules, "searx", types.ModuleType("searx"))
    monkeypatch.delitem(sys.modules, "searx.version_frozen", raising=False)
    real_stack_size = threading.stack_size
    monkeypatch.setattr(threading, "stack_size", lambda size=0: launched.stack_sizes.append(size))

    def run_module(name, *args, **kwargs):
        launched.modules_run.append(name)
        launched.version_frozen = sys.modules.get("searx.version_frozen")
        launched.settings_path = os.environ["SEARXNG_SETTINGS_PATH"]
        launched.settings = json.loads(Path(launched.settings_path).read_text(encoding="utf-8"))
        launched.argv = list(sys.argv)
        if run:
            run()

    monkeypatch.setattr(runpy, "run_module", run_module)
    saved_argv = list(sys.argv)
    try:
        exec(compile(daemon["command"][2], "<daemon command>", "exec"), {"__name__": "__main__"})
    finally:
        root.handlers = saved_handlers
        sys.argv = saved_argv
        monkeypatch.setattr(threading, "stack_size", real_stack_size)
    return launched


def test_command_is_the_launcher_of_the_env(tmp_path, monkeypatch):
    _, daemon = _daemon()
    assert daemon["command"][0] == "/opt/collhive/python/bin/python3"
    assert daemon["command"][1:] == ["-c", 'import os; exec(os.environ["WEB_SEARCH_LAUNCHER"])']
    assert daemon["env"]["PYTHONPATH"] == "/opt/searxng"
    launched = _launch(tmp_path, monkeypatch)
    assert launched.modules_run == ["searx.webapp"]
    assert launched.argv == ["searx.webapp"]


def test_launcher_needs_no_git(tmp_path, monkeypatch):
    # SearXNG's version module runs git unless searx.version_frozen exists, and git is not in the image
    launched = _launch(tmp_path, monkeypatch)
    frozen = launched.version_frozen
    assert frozen is not None
    for name in ("VERSION_STRING", "VERSION_TAG", "DOCKER_TAG", "GIT_URL", "GIT_BRANCH"):
        assert isinstance(getattr(frozen, name), str) and getattr(frozen, name)


def test_thread_stacks_are_small(tmp_path, monkeypatch):
    launched = _launch(tmp_path, monkeypatch)
    assert launched.stack_sizes == [1 << 20]  # SearXNG starts a thread per engine, and stacks count against the memory limit


def test_settings_are_loopback_json_and_unlimited(tmp_path, monkeypatch):
    settings = _launch(tmp_path, monkeypatch).settings
    server = settings["server"]
    assert server["bind_address"] == "127.0.0.1"
    assert server["port"] == 8888
    assert server["limiter"] is False
    assert server["public_instance"] is False
    assert server["image_proxy"] is False
    assert settings["search"]["formats"] == ["json"]
    assert settings["general"]["debug"] is False
    assert settings["general"]["contact_url"].startswith("https://")
    assert settings["plugins"] == {}  # the tracker-url-remover plugin downloads its rules at startup, and nothing here needs a plugin


def test_settings_file_is_private(tmp_path, monkeypatch):
    launched = _launch(tmp_path, monkeypatch)
    assert launched.settings_path == str(tmp_path / "settings.yml")
    assert stat.S_IMODE(Path(launched.settings_path).stat().st_mode) == 0o600


def test_secret_key_is_fresh_each_start(tmp_path, monkeypatch):
    keys = {_launch(tmp_path, monkeypatch).settings["server"]["secret_key"] for _ in range(2)}
    assert len(keys) == 2
    assert all(len(k) >= 32 and k != "ultrasecretkey" for k in keys)


def test_no_proxy_in_the_environment_means_no_proxy_setting(tmp_path, monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    assert "proxies" not in _launch(tmp_path, monkeypatch).settings["outgoing"]


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy"])
def test_engine_requests_go_through_the_egress_proxy(tmp_path, monkeypatch, name):
    # CollHive gives the daemon HTTPS_PROXY; every engine request then goes to it by hostname (CONNECT host:443)
    for other in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(name, "http://10.1.2.3:3128")
    settings = _launch(tmp_path, monkeypatch).settings
    assert settings["outgoing"]["proxies"] == {"all://": ["http://10.1.2.3:3128"]}
    assert settings["outgoing"]["request_timeout"] == 5.0  # the rest of outgoing is kept


def test_the_tool_never_uses_the_proxy_for_the_local_server(fake, monkeypatch):
    # http.client ignores HTTP(S)_PROXY; the local call must reach 127.0.0.1 even if the proxy is unreachable
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    assert svc.web_search(None, "python")["results"]
    assert len(fake.requests) == 2  # /config and /search, both seen by the local server


def test_service_code_has_no_proxy_aware_client():
    imports = [line for line in (VERSION / "service.py").read_text(encoding="utf-8").splitlines() if line.startswith(("import ", "from "))]
    assert not [line for line in imports if any(word in line for word in ("urllib.request", "requests", "httpx", "aiohttp"))]


def test_engine_allowlist_matches_the_documented_default(tmp_path, monkeypatch):
    settings = _launch(tmp_path, monkeypatch).settings
    keep = settings["use_default_settings"]["engines"]["keep_only"]
    for name in ("duckduckgo", "brave", "wikipedia", "wikidata"):
        assert name in keep
    # every engine the settings force-enable is in the allowlist
    for override in settings["engines"]:
        assert override["name"] in keep and override["disabled"] is False


def test_logs_do_not_carry_queries(tmp_path, monkeypatch):
    # SearXNG logs the URL of a failed engine request, which holds the employee's query
    def log_some():
        logging.getLogger("searx.network.duckduckgo").warning("HTTP Request failed: GET https://duckduckgo.com/html/?q=SECRETWORD+second&kl=wt-wt")
        try:
            raise ValueError("bad answer from https://example.org/api?term=SECRETWORD second&x=1")
        except ValueError:
            logging.getLogger("searx.engines.example").exception("exception : failed")
        logging.getLogger("searx.network.brave").warning("ConnectionError: the server has disconnected, retrying")

    launched = _launch(tmp_path, monkeypatch, run=log_some)
    text = launched.stream.getvalue()
    assert "SECRETWORD" not in text and "second" not in text
    assert "HTTP Request failed: GET https://duckduckgo.com/html/?" in text  # the engine and host stay, for diagnosis
    assert "ValueError" in text and "https://example.org/api?" in text
    assert "the server has disconnected" in text


def test_logs_without_urls_are_kept_as_they_are(tmp_path, monkeypatch):
    launched = _launch(tmp_path, monkeypatch, run=lambda: logging.getLogger("searx.x").error("engine %s took %.1f s (what? maybe)", "arxiv", 2.5))
    assert "engine arxiv took 2.5 s (what? maybe)" in launched.stream.getvalue()


# --- the definition ---


def test_definition_is_consistent_with_the_service(tmp_path, monkeypatch):
    definition, daemon = _daemon()
    assert definition["requires"]["context_api"] == 3
    assert definition["network_access"] == "public_web"
    assert definition["auth_type"] == "none"
    assert daemon["ready"]["port"] == svc.SEARXNG_PORT == 8888
    assert daemon["ready"]["timeout_seconds"] >= 60
    assert all(len(token) <= 1024 for token in daemon["command"])  # CollHive's limit for one argv token
    assert all(len(str(v)) <= 4096 for v in daemon["env"].values())  # and for one env value
    assert svc.REQUEST_TIMEOUT_SECONDS < definition["call_timeout_seconds"]
    (archive,) = definition["files"]
    assert archive["url"].startswith("https://github.com/searxng/searxng/archive/")
    assert len(archive["sha256"]) == 64 and archive["unpack"] is True and archive["path"] == "/opt/searxng"
    assert not (VERSION / "__pycache__").exists()


def test_every_package_is_pinned_and_unique(tmp_path, monkeypatch):
    definition, _ = _daemon()
    specs = definition["pip_packages"]
    assert all(re.fullmatch(r"[A-Za-z0-9._-]+==[0-9][A-Za-z0-9.+!_-]*", spec) for spec in specs)
    names = [spec.split("==")[0].lower().replace("_", "-") for spec in specs]
    assert len(names) == len(set(names)) and len(specs) <= 200
    for needed in ("flask", "werkzeug", "click", "itsdangerous", "blinker", "markupsafe", "cffi", "pydantic", "rich", "lxml", "curl-cffi"):
        assert needed in names


def test_daemon_limits_cover_a_busy_server(tmp_path, monkeypatch):
    _, daemon = _daemon()
    # measured: 24 searches at once (6 in each of 4 categories) peaked at about 390 MiB of data and 122 threads
    assert daemon["memory_mib"] >= 512
    assert daemon["max_processes"] >= 128

"""Tests of services/web-search/1.0.0, with saved SearXNG answers and no internet.

The tools are run against a small HTTP server on 127.0.0.1 in this process that plays SearXNG (saved
/config and /search documents). The daemon's settings writer, which lives in definition.yaml, is run in
a temporary directory with the exec of SearXNG replaced by a recorder.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import threading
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


@pytest.mark.parametrize("language", ["en US", "english-language-x", "e", "en/../x", "de&engines=x"])
def test_bad_language(fake, language):
    with pytest.raises(ToolError, match="language"):
        svc.web_search(None, "python", language=language)
    assert fake.requests == []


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


# --- the daemon's settings writer ---


def _daemon():
    definition = yaml.safe_load((VERSION / "definition.yaml").read_text(encoding="utf-8"))
    (daemon,) = definition["daemons"]
    return definition, daemon


def _run_writer(tmp_path: Path, monkeypatch) -> tuple[dict, dict]:
    """Run the daemon's inline Python with os.execv recorded, in `tmp_path` as TMPDIR; return (settings, exec call)."""
    _, daemon = _daemon()
    assert daemon["command"][1] == "-c"
    calls: list[tuple] = []
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    for name, value in daemon["env"].items():  # the runner gives the daemon its env
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(os, "execv", lambda path, argv: calls.append((path, argv)))
    monkeypatch.delenv("SEARXNG_SETTINGS_PATH", raising=False)
    exec(compile(daemon["command"][2], "<daemon>", "exec"), {"__name__": "__main__"})
    path = tmp_path / "settings.yml"
    assert os.environ["SEARXNG_SETTINGS_PATH"] == str(path)
    (call,) = calls
    return json.loads(path.read_text(encoding="utf-8")), {"call": call, "env_pythonpath": os.environ["PYTHONPATH"]}


def test_settings_are_loopback_json_and_unlimited(tmp_path, monkeypatch):
    settings, ran = _run_writer(tmp_path, monkeypatch)
    server = settings["server"]
    assert server["bind_address"] == "127.0.0.1"
    assert server["port"] == 8888
    assert server["limiter"] is False
    assert server["public_instance"] is False
    assert server["image_proxy"] is False
    assert "json" in settings["search"]["formats"]
    assert settings["general"]["debug"] is False
    assert settings["general"]["contact_url"].startswith("https://")
    assert ran["env_pythonpath"] == "/opt/searxng"
    _, argv = ran["call"]
    assert argv[1:] == ["-m", "searx.webapp"]


def test_settings_file_is_private(tmp_path, monkeypatch):
    _run_writer(tmp_path, monkeypatch)
    assert stat.S_IMODE((tmp_path / "settings.yml").stat().st_mode) == 0o600


def test_secret_key_is_fresh_each_start(tmp_path, monkeypatch):
    first, _ = _run_writer(tmp_path, monkeypatch)
    second, _ = _run_writer(tmp_path, monkeypatch)
    keys = {first["server"]["secret_key"], second["server"]["secret_key"]}
    assert len(keys) == 2
    assert all(len(k) >= 32 and k != "ultrasecretkey" for k in keys)


def test_engine_allowlist_matches_the_documented_default(tmp_path, monkeypatch):
    settings, _ = _run_writer(tmp_path, monkeypatch)
    keep = settings["use_default_settings"]["engines"]["keep_only"]
    for name in ("duckduckgo", "brave", "wikipedia", "wikidata"):
        assert name in keep
    # every engine the writer force-enables is in the allowlist
    for override in settings["engines"]:
        assert override["name"] in keep and override["disabled"] is False


# --- the definition ---


def test_definition_is_consistent_with_the_service(tmp_path, monkeypatch):
    definition, daemon = _daemon()
    assert definition["requires"]["context_api"] == 3
    assert definition["network_access"] == "public_web"
    assert definition["auth_type"] == "none"
    assert daemon["ready"]["port"] == svc.SEARXNG_PORT == 8888
    assert daemon["ready"]["timeout_seconds"] >= 60
    assert all(len(token) <= 1024 for token in daemon["command"])  # CollHive's limit for one argv token
    assert all(len(str(v)) <= 4096 for v in daemon["env"].values())
    assert daemon["command"][0] == "/opt/collhive/python/bin/python3"
    assert svc.REQUEST_TIMEOUT_SECONDS < definition["call_timeout_seconds"]
    (archive,) = definition["files"]
    assert archive["url"].startswith("https://github.com/searxng/searxng/archive/")
    assert len(archive["sha256"]) == 64 and archive["unpack"] is True and archive["path"] == "/opt/searxng"
    assert all("==" in spec for spec in definition["pip_packages"])
    assert not (VERSION / "__pycache__").exists()

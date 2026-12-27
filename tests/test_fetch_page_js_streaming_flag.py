"""services/fetch-page-js/1.3.0: the live view follows the public `context.streaming` flag (context API 5), with
Playwright mocked at its boundary (no Chromium here). It reuses the fake browser of the 1.2.0 live-view tests.

What is checked: flag true does the live-view work; flag false starts nothing and the result is identical; a missing
flag (a CollHive that predates it) counts as streaming; the code never reads the private `_stream`; the version
keeps `requires.context_api: 4` so it still imports where the flag does not exist.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "_collhive_stub"))
sys.path.insert(0, str(HERE))

from collhive import RecordingContext  # noqa: E402  (the stub)
from test_fetch_page_js_live_view import FakePage, PlaywrightError  # noqa: E402  (the fake browser)

FOLDER = HERE.parent / "services" / "fetch-page-js" / "1.3.0"


def _load():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("fetch_page_js_flag_under_test", FOLDER / "service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


js = _load()
DEFINITION = yaml.safe_load((FOLDER / "definition.yaml").read_text())


@pytest.fixture
def run(monkeypatch):
    pages = []
    monkeypatch.setattr(js, "FRAME_INTERVAL_SECONDS", 0.0)

    class Browser:
        def __init__(self, spec):
            self.spec = spec

        def new_context(self, **kw):
            return self

        def new_page(self):
            pages.append(FakePage(self.spec))
            return pages[-1]

        def close(self):
            pass

    def call(spec, context):
        class Manager:
            def __enter__(self):
                return types.SimpleNamespace(chromium=types.SimpleNamespace(launch=lambda **kw: Browser(spec)))

            def __exit__(self, *exc):
                return False

        module = types.ModuleType("playwright.sync_api")
        module.Error = PlaywrightError
        module.sync_playwright = Manager
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
        monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
        return js.fetch_page_js(context, "https://example.org/start", wait=1)

    call.pages = pages
    return call


def _without_flag():
    context = RecordingContext()
    del context.streaming  # a CollHive before context API 5: no such attribute
    return context


def test_flag_true_does_the_live_view_work(run):
    context = RecordingContext(streaming=True)
    run({"frames_while_loading": 2}, context)
    page = run.pages[0]
    assert page.cdp is not None and len(page.screenshots) == 1
    assert len(context.frames) == 3 and "Loading the page" in context.texts


def test_flag_false_starts_nothing_and_the_result_is_identical(run):
    on = run({"frames_while_loading": 2}, RecordingContext(streaming=True))
    context = RecordingContext(streaming=False)
    off = run({"frames_while_loading": 2}, context)
    page = run.pages[-1]
    assert page.cdp is None and page.screenshots == []
    assert context.frames == [] and context.texts == []
    assert off == on


def test_the_public_flag_decides_not_the_private_one(run):
    """Only `streaming` is consulted: a context whose private `_stream` says the opposite changes nothing."""
    context = RecordingContext(streaming=False)
    context._stream.enabled = True
    run({"frames_while_loading": 2}, context)
    assert run.pages[0].cdp is None and run.pages[0].screenshots == []
    context = RecordingContext(streaming=True)
    context._stream.enabled = False
    run({"frames_while_loading": 2}, context)
    assert run.pages[1].cdp is not None and len(run.pages[1].screenshots) == 1


def test_a_missing_flag_counts_as_streaming(run):
    context = _without_flag()
    assert not hasattr(context, "streaming")
    expected = run({"frames_while_loading": 2}, RecordingContext(streaming=False))
    assert run({"frames_while_loading": 2}, context) == expected  # the result is the same
    page = run.pages[-1]
    assert page.cdp is not None and len(page.screenshots) == 1
    assert len(context.frames) == 3


def test_a_context_without_the_live_view_api_is_not_streaming(run):
    assert run({}, None) == run({}, RecordingContext())
    assert run.pages[0].cdp is None


def test_a_flag_that_cannot_be_read_counts_as_streaming():
    class Hostile:
        def stream_frame(self, data):
            pass

        @property
        def streaming(self):
            raise RuntimeError("boom")

    assert js._streaming(Hostile()) is True


def test_the_code_never_reads_the_private_stream():
    code = (FOLDER / "service.py").read_text()
    assert not re.search(r"\b_stream\b", code)
    assert "streaming" in code


def test_the_definition_still_imports_where_the_flag_does_not_exist():
    assert DEFINITION["id"] == "fetch-page-js" and DEFINITION["version"] == "1.3.0" == FOLDER.name
    assert DEFINITION["requires"]["context_api"] == 4
    assert hasattr(js.fetch_page_js, "__collhive_tool__")

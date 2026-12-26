"""The live view of services/fetch-page-js/1.2.0, with Playwright mocked at its boundary (no Chromium here).

What is checked: the pictures sent are JPEGs within the stream block's limits and rate, status lines are sent,
the screencast is stopped on every exit path, nothing at all is started when the call has no live view, and the
tool's result is the same with the live view on and off.
"""

from __future__ import annotations

import base64
import importlib.util
import sys
import types
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "_collhive_stub"))

from collhive import RecordingContext, ToolError  # noqa: E402  (the stub)

FOLDER = HERE.parent / "services" / "fetch-page-js" / "1.2.0"


def _load():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("fetch_page_js_live_under_test", FOLDER / "service.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


js = _load()
DEFINITION = yaml.safe_load((FOLDER / "definition.yaml").read_text())
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 3000 + b"\xff\xd9"
ARTICLE = (HERE / "fixtures" / "pages" / "article.html").read_text()
INNER = "Home World Sport\nRivers of the North\nBy Jane Doe\n" + "word " * 100


class PlaywrightError(Exception):
    pass


class FakeCdp:
    def __init__(self, page):
        self.page = page
        self.handlers = {}
        self.sent = []
        self.detached = False

    def on(self, event, handler):
        self.handlers[event] = handler

    def send(self, method, params=None):
        self.sent.append(method)
        if method == "Page.startScreencast" and self.page.spec.get("cdp_start_error"):
            raise PlaywrightError("no screencast")
        if method == "Page.screencastFrameAck" and self.page.spec.get("cdp_ack_error"):
            raise PlaywrightError("browser gone")

    def detach(self):
        self.detached = True

    def emit(self, n, data=JPEG):
        for i in range(n):
            self.handlers["Page.screencastFrame"]({"data": base64.b64encode(data).decode(), "sessionId": i, "metadata": {}})


class FakePage:
    main_frame = object()
    url = "https://example.org/final"

    def __init__(self, spec):
        self.spec = spec
        self.cdp = None
        self.context = self
        self.screenshots = []

    def new_cdp_session(self, page):
        self.cdp = FakeCdp(self)
        return self.cdp

    def route(self, *a):
        pass

    def on(self, *a):
        pass

    def goto(self, url, **kw):
        if self.cdp and self.cdp.handlers:
            self.cdp.emit(self.spec.get("frames_while_loading", 0))
        if "goto_error" in self.spec:
            raise PlaywrightError(self.spec["goto_error"])
        return types.SimpleNamespace(status=200, headers={"content-type": "text/html"})

    def wait_for_timeout(self, ms):
        if self.cdp and self.cdp.handlers:
            self.cdp.emit(self.spec.get("frames_while_waiting", 0))

    def evaluate(self, script):
        return INNER

    def content(self):
        return ARTICLE

    def screenshot(self, **kw):
        self.screenshots.append(kw)
        if self.spec.get("frame_during_screenshot") and self.cdp and self.cdp.handlers:
            self.cdp.emit(1, JPEG + b"late")  # a repaint that arrives while the screenshot is taken
        if "screenshot_error" in self.spec:
            raise PlaywrightError("screenshot failed")
        return self.spec.get("final_jpeg", JPEG)


@pytest.fixture
def run(monkeypatch):
    pages, browsers = [], []
    monkeypatch.setattr(js, "FRAME_INTERVAL_SECONDS", 0.0)  # no sleeping in tests; the throttle has its own test

    class Browser:
        closed = False

        def __init__(self, spec):
            self.spec = spec

        def new_context(self, **kw):
            return self

        def new_page(self):
            pages.append(FakePage(self.spec))
            return pages[-1]

        def close(self):
            self.closed = True

    def call(spec, context, **kwargs):
        class Playwright:
            chromium = types.SimpleNamespace(launch=lambda **kw: browsers.append(Browser(spec)) or browsers[-1])

        class Manager:
            def __enter__(self):
                return Playwright()

            def __exit__(self, *exc):
                return False

        module = types.ModuleType("playwright.sync_api")
        module.Error = PlaywrightError
        module.sync_playwright = Manager
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
        monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
        return js.fetch_page_js(context, "https://example.org/start", wait=kwargs.pop("wait", 1), **kwargs)

    call.pages, call.browsers = pages, browsers
    return call


def test_pictures_and_status_lines_are_sent_within_the_limits(run):
    context = RecordingContext(max_frame_bytes=DEFINITION["stream"]["max_frame_bytes"])
    run({"frames_while_loading": 3, "frames_while_waiting": 2}, context)
    assert len(context.frames) == 5 + 1  # every picture of the page, then the final one
    assert all(f.startswith(b"\xff\xd8\xff") and len(f) <= DEFINITION["stream"]["max_frame_bytes"] for f in context.frames)
    assert context.dropped == []
    assert context.texts[0].startswith("Starting the browser to open example.org")
    assert "Loading the page" in context.texts and "Extracting the text" in context.texts
    assert "Running the page's scripts" in context.texts
    page = run.pages[0]
    assert page.screenshots == [{"type": "jpeg", "quality": js.FINAL_QUALITY, "scale": "css", "timeout": 5000}]


def test_the_result_is_the_same_with_the_live_view_off(run):
    on = run({"frames_while_loading": 2}, RecordingContext(streaming=True))
    off = run({"frames_while_loading": 2}, RecordingContext(streaming=False))
    assert on == off
    assert on["mode"] == "main" and on["title"] == "Rivers of the North"


def test_nothing_is_started_when_the_call_has_no_live_view(run):
    context = RecordingContext(streaming=False)
    run({"frames_while_loading": 3}, context)
    page = run.pages[0]
    assert page.cdp is None and page.screenshots == []  # no screencast session, no screenshot
    assert context.frames == [] and context.texts == []


def test_a_context_without_the_live_view_api_is_the_same_as_off(run):
    on = run({}, RecordingContext())
    assert run({}, None) == on
    assert run.pages[-1].cdp is None


def test_the_final_picture_is_last_and_the_screencast_stops(run):
    final = JPEG + b"final"
    context = RecordingContext()
    run({"frames_while_waiting": 1, "final_jpeg": final}, context)
    assert context.frames[-1] == final
    cdp = run.pages[0].cdp
    assert cdp.sent[0] == "Page.startScreencast" and cdp.sent[-1] == "Page.stopScreencast" and cdp.detached


def test_the_kept_final_frame_is_the_screenshot_under_a_real_rate(run, monkeypatch):
    """The shim keeps one slot per kind: a final frame sent too soon after another, or followed by a late
    screencast picture, would not be the one kept."""
    monkeypatch.setattr(js, "FRAME_INTERVAL_SECONDS", 0.05)
    final = JPEG + b"final"
    context = RecordingContext(min_interval=0.05)
    run({"frames_while_loading": 1, "frames_while_waiting": 1, "frame_during_screenshot": True, "final_jpeg": final}, context)
    assert context.frames[-1] == final


def test_the_screencast_stops_when_the_page_fails_to_load(run):
    context = RecordingContext()
    with pytest.raises(ToolError, match="took too long"):
        run({"goto_error": "Timeout 25000ms exceeded", "frames_while_loading": 2}, context)
    cdp = run.pages[0].cdp
    assert "Page.stopScreencast" in cdp.sent and cdp.detached
    assert run.browsers[0].closed
    assert len(context.frames) == 2 and "Extracting the text" not in context.texts


def test_the_screencast_stops_when_the_result_is_an_error(run):
    with pytest.raises(ToolError):
        run({"goto_error": "net::ERR_NAME_NOT_RESOLVED"}, RecordingContext())
    assert run.pages[0].cdp.detached


def test_a_picture_over_the_limit_is_not_sent(run):
    big = b"\xff\xd8\xff" + b"\x00" * js.FRAME_MAX_BYTES
    context = RecordingContext()
    run({"frames_while_loading": 2, "final_jpeg": big}, context)
    assert len(context.frames) == 2  # the two screencast pictures; the oversized final one is not sent
    context = RecordingContext()
    cdp = FakeCdp(types.SimpleNamespace(spec={}))
    live = js._LiveView(context)
    live.cdp, live.active = cdp, True
    live._on_frame({"data": base64.b64encode(big).decode(), "sessionId": 1})
    assert context.frames == [] and cdp.sent == ["Page.screencastFrameAck"]


def test_the_picture_rate_is_throttled_and_every_frame_is_acknowledged(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(js.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(js, "FRAME_INTERVAL_SECONDS", 0.3)
    context = RecordingContext()
    live = js._LiveView(context)
    live.cdp, live.active = FakeCdp(types.SimpleNamespace(spec={})), True
    for i in range(12):  # 12 repaints in 1.1 s
        clock[0] = 100.0 + i * 0.1
        live._on_frame({"data": base64.b64encode(JPEG).decode(), "sessionId": i})
    assert live.cdp.sent.count("Page.screencastFrameAck") == 12
    assert 3 <= len(context.frames) <= 4  # about 3 a second, under max_fps (float rounding decides the last)
    assert 1 / js.FRAME_INTERVAL_SECONDS <= DEFINITION["stream"]["max_fps"]


def test_nothing_the_live_view_does_can_fail_the_tool(run):
    class Hostile(RecordingContext):
        def stream_frame(self, data):
            raise RuntimeError("boom")

        def stream_text(self, text):
            raise RuntimeError("boom")

    baseline = run({}, RecordingContext(streaming=False))
    assert run({"frames_while_loading": 2}, Hostile()) == baseline
    assert run({"cdp_start_error": True}, RecordingContext()) == baseline
    assert run({"cdp_ack_error": True, "frames_while_loading": 2}, RecordingContext()) == baseline
    assert run({"screenshot_error": True}, RecordingContext()) == baseline


def test_no_frame_follows_stop():
    context = RecordingContext()
    live = js._LiveView(context)
    live.cdp, live.active = FakeCdp(types.SimpleNamespace(spec={})), True
    cdp = live.cdp
    live.stop()
    live.stop()  # twice is fine
    live._on_frame({"data": base64.b64encode(JPEG).decode(), "sessionId": 1})
    assert context.frames == [] and cdp.sent == ["Page.stopScreencast"]


def test_the_definition_declares_the_live_view():
    assert DEFINITION["version"] == "1.2.0" and DEFINITION["requires"]["context_api"] == 4
    stream = DEFINITION["stream"]
    assert stream["tools"] == ["fetch_page_js"] and hasattr(js.fetch_page_js, "__collhive_tool__")
    assert set(stream["kinds"]) == {"video", "text"}
    assert js.FRAME_MAX_BYTES <= stream["max_frame_bytes"]


def test_the_screencast_skips_repaints(run):
    start = {}
    original = FakeCdp.send
    FakeCdp.send = lambda self, m, p=None: (start.update(p or {}) if m == "Page.startScreencast" else None, original(self, m, p))[1]
    try:
        run({}, RecordingContext())
    finally:
        FakeCdp.send = original
    assert start["everyNthFrame"] > 1 and start["format"] == "jpeg"

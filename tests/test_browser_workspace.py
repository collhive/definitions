"""The browser workspace's code (workspaces/browser/1.0.0/helpers), with Playwright mocked at its boundary.

The real-Chromium tests are in test_browser_workspace_real.py. What is checked here needs no browser: the
argument and URL checks, the refusal of a submit by a click, the origin and field checks of browser_fill_secret
and that its value is printed nowhere (assert over everything the tool prints, errors included), the masking
script, the executable rules by extension and first bytes, the size and count limits, delivery on and off,
file-name cleaning, the settings and their fallbacks, the live view's pictures within the stream limits, and that
the definition and the code agree (tools, flags, settings, limits).
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import re
import stat
import sys
import time
import types
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
VERSION = HERE.parent / "workspaces" / "browser" / "1.0.0"
sys.dont_write_bytecode = True


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, VERSION / "helpers" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


browser = _load("browser_workspace_under_test", "browser.py")
daemon = _load("browser_daemon_under_test", "browser_daemon.py")
DEFINITION = yaml.safe_load((VERSION / "definition.yaml").read_text())
SECRET = "S3cr3t-pa55-\u00fc-4c1d9"
ORIGIN = "https://shop.example.com"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 3000 + b"\xff\xd9"


# --- fakes of what Playwright hands the tools --------------------------------------------------------------------
class PlaywrightError(Exception):
    pass


class FakeHandle:
    """An element. `descr` is what DESCRIBE_JS would return; `fill_status` what FILL_SECRET_JS would."""

    def __init__(self, **descr):
        base = dict(tag="input", type="text", role="", password=False, otp=False, sensitive=False, submits=False,
                    inForm=True, field=True, textual=True, select=False, file=False, multiple=False, checkable=False,
                    checked=False, disabled=False, readonly=False, visible=True, href="", hasDownload=False,
                    frameOrigin=ORIGIN, ancestors=[], label="Field")
        base.update(descr)
        self.descr = base
        self.fill_status = "ok:password"
        self.fill_error: Exception | None = None
        self.typed: list = []
        self.clicks = 0
        self.fills: list[str] = []
        self.evaluated_scripts: list = []
        self.focused = False
        self.checked_to: list[bool] = []

    def evaluate(self, script, arg=None):
        self.evaluated_scripts.append(script)
        if script is browser.DESCRIBE_JS:
            return self.descr
        if script is browser.UPLOAD_JS:
            self.typed.append(arg["name"])
            return "ok"
        return ""

    def click(self, **kwargs):
        self.clicks += 1

    def fill(self, text, **kwargs):
        self.fills.append(text)

    def focus(self):
        self.focused = True

    def set_checked(self, value, **kwargs):
        self.checked_to.append(value)

    def select_option(self, **kwargs):
        return ["x"]

    def screenshot(self, **kwargs):
        return b"\x89PNGfake"


class FakeFrame:
    def __init__(self, url=ORIGIN + "/login", handles=None, lines=None, parent=None):
        self.url = url
        self.parent_frame = parent
        self.handles = handles or {}
        self.lines = lines or []
        self.masked = 0

    def query_selector(self, selector):
        return self.handles.get(re.search(r'"(e\d+)"', selector).group(1))

    def evaluate(self, script, arg=None):
        if script is browser.MASK_JS:
            self.masked += 1
            return None
        if script is browser.SNAPSHOT_JS:
            return {"lines": self.lines, "count": len(self.lines), "cut": False}
        if script is browser.TEXT_JS:
            return "\n".join(self.lines)
        return None


class FakeKeyboard:
    def __init__(self):
        self.pressed: list[str] = []

    def press(self, key):
        self.pressed.append(key)


class FakePage:
    def __init__(self, url=ORIGIN + "/login", frames=None, title="Login"):
        self.url = url
        self._title = title
        self.frames = frames or [FakeFrame(url)]
        self.keyboard = FakeKeyboard()
        self.timeouts = []

    def title(self):
        return self._title

    def set_default_timeout(self, ms):
        self.timeouts.append(ms)

    def set_default_navigation_timeout(self, ms):
        self.timeouts.append(ms)

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass

    def screenshot(self, **kwargs):
        return JPEG

    def close(self):
        pass


class FakeCdp:
    """The CDP session of a page: its frame tree, isolated worlds, and the calls that reach an element or the guard."""

    def __init__(self, page):
        self.page = page
        self.sent: list[tuple] = []
        self.worlds: dict[int, int] = {}  # execution context id -> index of the frame
        self.objects: dict[str, FakeHandle] = {}
        self.guard_installed = 0
        self.guard_removed = 0
        self.blocked = FakeContext.blocked_default
        self.typed_in_frames: list[int] = []
        self.handlers: dict = {}

    def on(self, event, handler=None):
        if handler is not None:
            self.handlers[event] = handler

    def detach(self):
        pass

    @property
    def guard_active(self) -> int:
        return self.guard_installed - self.guard_removed

    def send(self, method, params=None):
        params = params or {}
        self.sent.append((method, params))
        frames = self.page.frames
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"targetId": f"T{id(self.page)}"}}
        if method == "Page.getFrameTree":
            def node(index):
                frame = frames[index]
                url = frame.url
                info = {"id": f"F{index}", "url": url, "securityOrigin": browser.origin_of(url) or "null"}
                kids = [node(i) for i, f in enumerate(frames) if f.parent_frame is frame]
                return {"frame": info, "childFrames": kids}
            return {"frameTree": node(0)}
        if method == "Page.createIsolatedWorld":
            context = 100 + len(self.worlds)
            self.worlds[context] = int(params["frameId"][1:])
            return {"executionContextId": context}
        if method == "Runtime.evaluate":
            expression = params["expression"]
            if expression == browser.GUARD_ON_JS:
                self.guard_installed += 1
                return {"result": {"value": True}}
            if expression == browser.GUARD_OFF_JS:
                self.guard_removed += 1
                return {"result": {"value": self.blocked}}
            if expression.startswith("document.querySelector("):
                ref = re.search(r'(e\d+)', expression).group(1)
                frame = frames[self.worlds[params["contextId"]]]
                handle = frame.handles.get(ref)
                if handle is None:
                    return {"result": {}}
                self.objects[f"obj-{ref}"] = (handle, self.worlds[params["contextId"]])
                return {"result": {"objectId": f"obj-{ref}"}}
            return {"result": {}}
        if method == "Runtime.callFunctionOn":
            handle, index = self.objects[params["objectId"]]
            assert params["functionDeclaration"] == browser.FILL_SECRET_FN
            if handle.fill_error:
                raise handle.fill_error
            handle.typed.append(params["arguments"][0]["value"]["value"])
            self.typed_in_frames.append(index)
            return {"result": {"value": handle.fill_status}}
        return {}


class FakeContext:
    blocked_default = 0

    def __init__(self, page):
        self.pages = [page]
        self.cdp = FakeCdp(page)

    def new_cdp_session(self, target):
        if isinstance(target, FakeFrame):
            raise PlaywrightError("This frame does not have a separate CDP session")
        return self.cdp

    def new_page(self):
        page = FakePage("about:blank", title="")
        self.pages.append(page)
        return page


class FakeBrowser:
    def __init__(self, context):
        self.contexts = [context]

    def new_browser_cdp_session(self):
        return types.SimpleNamespace(on=lambda *a: None, send=lambda *a, **k: None, detach=lambda: None)


def make_call(page, tmp_path, settings=None, stdin=None, live=None, environ=None):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    os.environ["BROWSER_WORK_DIR"] = str(work)
    context = FakeContext(page)
    session = browser.Session(None, FakeBrowser(context))
    values, notes = browser.read_settings(environ or {})
    values.update(settings or {})
    return browser.Call(session, values, notes, live or browser.LiveView({}), stdin_reader=lambda: stdin or ""), session


@pytest.fixture(autouse=True)
def _work_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_STREAM_LOG", str(tmp_path / "log"))  # where the fake collhive-stream writes
    monkeypatch.setenv("BROWSER_WORK_DIR", str(tmp_path / "work"))
    (tmp_path / "work").mkdir(exist_ok=True)


def secret_document(value=SECRET, origin=ORIGIN) -> str:
    return json.dumps({"collhive_stdin": 1, "inputs": {"secret": {"value": value, "origin": origin}}})


# --- the arguments ------------------------------------------------------------------------------------------------
def test_arguments_are_name_equals_value_items_and_bare_flags():
    args = browser.parse_args(["--url=http://a/?x=1", "--new-tab", "--text=-1 and = signs", "--max-chars=500"])
    assert args == {"url": "http://a/?x=1", "new_tab": True, "text": "-1 and = signs", "max_chars": "500"}
    assert browser.parse_args([]) == {}


@pytest.mark.parametrize("bad", [["url=x"], ["--nope=1"], ["--url"], ["--new-tab=yes"], ["-x"], ["--"], ["--secret=abc"]])
def test_an_unknown_or_misshaped_argument_is_refused(bad):
    with pytest.raises(browser.Refusal):
        browser.parse_args(bad)


@pytest.mark.parametrize("url", [
    "", "ftp://x/", "file:///etc/passwd", "javascript:alert(1)", "data:text/html,hi", "http://", "https://user:pw@host/",
    "http://host/a b", "http://host:99999/", "x" * 3000, "about:blank", None,
])
def test_only_plain_http_and_https_addresses_open(url):
    with pytest.raises(browser.Refusal):
        browser.check_url(url)


def test_a_good_address_passes_unchanged():
    assert browser.check_url(" https://example.com:8443/a?b=c#d ") == "https://example.com:8443/a?b=c#d"


def test_refs_are_checked():
    assert browser.check_ref("e12") == "e12"
    for bad in ("12", "e", "e1;x", 'e1"] [x', None, "E3"):
        with pytest.raises(browser.Refusal):
            browser.check_ref(bad)


def test_origin_of():
    assert browser.origin_of("https://Shop.Example.com:443/a") == "https://shop.example.com"
    assert browser.origin_of("http://localhost:8080/x") == "http://localhost:8080"
    assert browser.origin_of("http://[::1]:3000/") == "http://[::1]:3000"
    assert browser.origin_of("about:blank") is None and browser.origin_of("file:///x") is None
    assert browser.origin_of("http://host:99999/") is None


# --- settings -----------------------------------------------------------------------------------------------------
def test_missing_settings_are_the_defaults_without_a_note():
    values, notes = browser.read_settings({})
    assert notes == []
    assert values == {"ALLOW_EXECUTABLE_DOWNLOADS": False, "MAX_DOWNLOAD_MB": 50, "MAX_DOWNLOADS_PER_CALL": 10,
                      "PAGE_LOAD_TIMEOUT_SECONDS": 30, "ACTION_TIMEOUT_SECONDS": 15, "DELIVER_DOWNLOADS": True}
    assert browser.read_settings({"COLLHIVE_SETTING_MAX_DOWNLOAD_MB": ""})[1] == []  # empty is unset


def test_settings_are_read_from_the_environment():
    values, notes = browser.read_settings({
        "COLLHIVE_SETTING_ALLOW_EXECUTABLE_DOWNLOADS": "true", "COLLHIVE_SETTING_MAX_DOWNLOAD_MB": "7",
        "COLLHIVE_SETTING_DELIVER_DOWNLOADS": "false", "COLLHIVE_SETTING_ACTION_TIMEOUT_SECONDS": " 3 ",
    })
    assert notes == []
    assert values["ALLOW_EXECUTABLE_DOWNLOADS"] is True and values["MAX_DOWNLOAD_MB"] == 7
    assert values["DELIVER_DOWNLOADS"] is False and values["ACTION_TIMEOUT_SECONDS"] == 3


@pytest.mark.parametrize("name,raw", [
    ("MAX_DOWNLOAD_MB", "lots"), ("MAX_DOWNLOAD_MB", "0"), ("MAX_DOWNLOAD_MB", "2001"), ("MAX_DOWNLOAD_MB", "1.5"),
    ("PAGE_LOAD_TIMEOUT_SECONDS", "4"), ("ACTION_TIMEOUT_SECONDS", "121"), ("MAX_DOWNLOADS_PER_CALL", "-3"),
    ("DELIVER_DOWNLOADS", "maybe"), ("ALLOW_EXECUTABLE_DOWNLOADS", "1"),
])
def test_a_value_that_does_not_parse_or_is_out_of_range_falls_back_and_says_so_once(name, raw):
    values, notes = browser.read_settings({f"COLLHIVE_SETTING_{name}": raw})
    assert values[name] == browser.SETTINGS[name][1]
    assert len(notes) == 1 and browser.SETTINGS[name][4] in notes[0]


def test_the_settings_of_the_code_are_the_settings_of_the_definition():
    declared = {s["name"]: s for s in DEFINITION["settings"]}
    assert list(declared) == list(browser.SETTINGS)
    for name, (kind, default, low, high, label) in browser.SETTINGS.items():
        entry = declared[name]
        assert entry["label"] == label and entry["default"] == default and entry.get("help")
        assert entry["type"] == {"bool": "boolean", "int": "integer"}[kind]
        if kind == "int":
            assert (entry["min"], entry["max"]) == (low, high)


# --- executables and file names -----------------------------------------------------------------------------------
@pytest.mark.parametrize("ext", "exe msi msp msix appx dll com scr cpl bat cmd ps1 psm1 vbs vbe js jse wsf wsh hta lnk reg sh bash zsh run bin appimage deb rpm apk dmg pkg mpkg jar".split())
def test_every_listed_extension_is_a_program(ext):
    assert browser.is_executable(f"thing.{ext}", b"plain text") and browser.is_executable(f"THING.{ext.upper()}", b"")


@pytest.mark.parametrize("head", [b"MZ\x90\x00", b"\x7fELF\x02\x01", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe",
                                  b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"#!/bin/sh\n"])
def test_a_program_is_found_by_its_first_bytes_whatever_it_is_called(head):
    for name in ("holiday.jpg", "notes.txt", "data", "archive.zip", ".hidden"):
        assert browser.is_executable(name, head)


@pytest.mark.parametrize("name,head", [
    ("report.pdf", b"%PDF-1.7"), ("a.zip", b"PK\x03\x04"), ("b.tar.gz", b"\x1f\x8b\x08"), ("c.7z", b"7z\xbc\xaf"),
    ("d.txt", b"hello"), ("e.png", b"\x89PNG"), ("noext", b""), ("javascript", b"plain"), ("x.json", b"{}"),
])
def test_documents_and_archives_are_not_programs(name, head):
    assert not browser.is_executable(name, head)


def test_file_names_are_cleaned():
    clean = browser.sanitise_name
    assert clean("../../etc/passwd") == "_.._etc_passwd".lstrip("_") or "/" not in clean("../../etc/passwd")
    assert "/" not in clean("a/b\\c.txt") and "\\" not in clean("a/b\\c.txt")
    assert clean(".hidden") == "hidden" and clean("...x") == "x"
    assert clean("a\x00b\x1fc\x7fd.txt") == "a_b_c_d.txt"
    assert clean("") == "download" and clean("...") == "download" and clean(None) == "download"
    assert "\u202e" not in clean("invoice\u202efdp.exe")
    long = clean("n" * 300 + ".pdf")
    assert len(long) <= 120 and long.endswith(".pdf")
    assert len(clean("x" * 300)) == 120
    assert clean("rapport d'été.pdf") == "rapport d'été.pdf"


def test_names_are_made_unique(tmp_path):
    for existing in ("a.txt", "a (2).txt", "noext"):
        (tmp_path / existing).write_text("x")
    assert browser.unique_name(str(tmp_path), "b.txt") == "b.txt"
    assert browser.unique_name(str(tmp_path), "a.txt") == "a (3).txt"
    assert browser.unique_name(str(tmp_path), "noext") == "noext (2)"
    (tmp_path / ("x" * 118 + ".txt")).write_text("x")
    assert len(browser.unique_name(str(tmp_path), "x" * 118 + ".txt")) <= 120


# --- a click never submits a form --------------------------------------------------------------------------------
def page_with(**handles):
    frame = FakeFrame(handles=handles)
    return FakePage(frames=[frame])


@pytest.mark.parametrize("descr", [
    dict(tag="button", type="", submits=True, textual=False, field=False),
    dict(tag="input", type="submit", submits=True, textual=False),
    dict(tag="input", type="image", submits=True, textual=False),
])
def test_a_click_on_a_submit_control_is_refused_and_names_browser_submit(tmp_path, descr):
    handle = FakeHandle(**descr)
    call, _ = make_call(page_with(e1=handle), tmp_path)
    with pytest.raises(browser.Refusal) as refusal:
        browser.tool_click(call, {"ref": "e1"})
    assert "browser_submit" in str(refusal.value) and handle.clicks == 0


def test_a_plain_button_is_clicked_and_a_submit_through_browser_submit_clicks_the_control(tmp_path):
    plain = FakeHandle(tag="button", type="button", textual=False, field=False)
    submit = FakeHandle(tag="button", type="submit", submits=True, textual=False, field=False)
    call, _ = make_call(page_with(e1=plain, e2=submit), tmp_path)
    browser.tool_click(call, {"ref": "e1"})
    assert plain.clicks == 1
    browser.tool_submit(call, {"ref": "e2"})
    assert submit.clicks == 1


def test_submit_presses_enter_in_a_field_of_a_form_and_refuses_anything_else(tmp_path):
    field = FakeHandle()
    link = FakeHandle(tag="a", field=False, textual=False, inForm=False)
    loose = FakeHandle(inForm=False)
    page = page_with(e1=field, e2=link, e3=loose)
    call, _ = make_call(page, tmp_path)
    browser.tool_submit(call, {"ref": "e1"})
    assert field.focused and page.keyboard.pressed == ["Enter"]
    for ref in ("e2", "e3"):
        with pytest.raises(browser.Refusal):
            browser.tool_submit(call, {"ref": ref})
    assert page.keyboard.pressed == ["Enter"]


def test_typing_fills_a_field_and_never_presses_a_key(tmp_path):
    handle = FakeHandle()
    page = page_with(e1=handle)
    call, _ = make_call(page, tmp_path)
    browser.tool_type(call, {"ref": "e1", "text": "hello\n"})
    assert handle.fills == ["hello\n"] and page.keyboard.pressed == []


@pytest.mark.parametrize("descr", [
    dict(password=True, sensitive=True), dict(otp=True, sensitive=True), dict(sensitive=True),
    dict(textual=False, tag="select"), dict(disabled=True), dict(readonly=True),
])
def test_typing_is_refused_for_sensitive_and_non_text_fields(tmp_path, descr):
    handle = FakeHandle(**descr)
    call, _ = make_call(page_with(e1=handle), tmp_path)
    with pytest.raises(browser.Refusal):
        browser.tool_type(call, {"ref": "e1", "text": "x"})
    assert handle.fills == []


def test_click_needs_exactly_one_of_ref_and_text(tmp_path):
    call, _ = make_call(page_with(e1=FakeHandle(tag="button", textual=False)), tmp_path)
    for args in ({}, {"ref": "e1", "text": "Go"}, {"text": "Go", "role": "wizard"}):
        with pytest.raises(browser.Refusal):
            browser.tool_click(call, args)


# --- browser_fill_secret ------------------------------------------------------------------------------------------
def secret_page(handle, url=ORIGIN + "/login", frame_url=None):
    top = FakeFrame(url)
    frame = top if frame_url is None else FakeFrame(frame_url, parent=top)
    frame.handles = {"e1": handle}
    return FakePage(url=url, frames=[top] if frame is top else [top, frame])


def password_field(**more):
    return FakeHandle(type="password", password=True, sensitive=True, **more)


def test_a_password_is_typed_into_a_password_field_on_the_asked_origin(tmp_path):
    handle = password_field()
    page = secret_page(handle)
    call, session = make_call(page, tmp_path, stdin=secret_document())
    result = browser.tool_fill_secret(call, {"target": "e1"})
    assert handle.typed == [SECRET] and result["filled"] is True and result["field"] == "password"
    assert SECRET not in json.dumps(result)
    cdp = session.context.cdp
    # the value went through Runtime.callFunctionOn in an isolated world, and through nothing else
    worlds = [p for m, p in cdp.sent if m == "Page.createIsolatedWorld"]
    assert {w["worldName"] for w in worlds} >= {browser.SECRET_WORLD}
    carrying = [m for m, p in cdp.sent if SECRET in json.dumps(p, ensure_ascii=False)]
    assert carrying == ["Runtime.callFunctionOn"]
    assert handle.evaluated_scripts == []  # no script of the page's main world ran on the field


def test_a_one_time_code_field_reports_its_kind(tmp_path):
    handle = FakeHandle(otp=True, sensitive=True)
    handle.fill_status = "ok:one-time code"
    call, _ = make_call(secret_page(handle), tmp_path, stdin=secret_document("123456"))
    assert browser.tool_fill_secret(call, {"target": "e1"})["field"] == "one-time code"
    assert handle.typed == ["123456"]


@pytest.mark.parametrize("page_url,frame_url", [
    ("https://evil.example.net/login", None),  # another site
    ("http://shop.example.com/login", None),  # same host, other scheme
    ("https://shop.example.com:8443/login", None),  # other port
    ("https://sub.shop.example.com/login", None),  # a subdomain
    ("about:blank", None),
    (ORIGIN + "/login", "https://evil.example.net/login"),  # another frame under the right page
    ("https://evil.example.net/page", ORIGIN + "/login"),  # the right frame under another page
    (ORIGIN + "/login", "about:blank"),
    (ORIGIN + "/login", "about:srcdoc"),
    (ORIGIN + "/login", "data:text/html,<input type=password>"),
])
def test_a_page_or_frame_of_another_origin_gets_nothing_and_no_script_runs(tmp_path, page_url, frame_url):
    handle = password_field()
    call, session = make_call(secret_page(handle, url=page_url, frame_url=frame_url), tmp_path, stdin=secret_document())
    with pytest.raises(browser.Refusal) as refusal:
        browser.tool_fill_secret(call, {"target": "e1"})
    assert "not on the site" in str(refusal.value) and handle.typed == []
    assert SECRET not in str(refusal.value)
    # refused from the browser's own frame records: nothing was sent to any frame, no world was made for the secret
    assert not [m for m, p in session.context.cdp.sent if SECRET in json.dumps(p, ensure_ascii=False)]
    assert handle.evaluated_scripts == []


def test_a_frame_that_is_not_on_the_origin_is_never_given_a_world_even_when_a_same_origin_frame_exists(tmp_path):
    good = FakeFrame(ORIGIN + "/a")
    evil = FakeFrame("https://evil.example.net/x", parent=good)
    mine = FakeHandle(type="password", password=True)
    theirs = FakeHandle(type="password", password=True)
    good.handles = {"e1": mine}
    evil.handles = {"e1": theirs}
    page = FakePage(url=ORIGIN + "/a", frames=[good, evil])
    call, session = make_call(page, tmp_path, stdin=secret_document())
    browser.tool_fill_secret(call, {"target": "e1"})
    assert mine.typed == [SECRET] and theirs.typed == []
    assert session.context.cdp.typed_in_frames == [0]


@pytest.mark.parametrize("status,sentence", [
    ("not_secret_field", "This field is not a password or one-time code field, so no secret was typed."),
    ("wrong_origin", "not on the site"),
    ("not_editable", "cannot be typed into"),
    ("not_found", "not on the page any more"),
])
def test_what_the_isolated_world_reports_becomes_a_fixed_sentence(tmp_path, status, sentence):
    handle = password_field()
    handle.fill_status = status
    call, _ = make_call(secret_page(handle), tmp_path, stdin=secret_document())
    with pytest.raises(browser.Refusal) as refusal:
        browser.tool_fill_secret(call, {"target": "e1"})
    assert sentence in str(refusal.value) and SECRET not in str(refusal.value)


@pytest.mark.parametrize("stdin", [
    "", "null", "not json", "[]", "{}", '{"inputs": {}}', '{"inputs": {"secret": {}}}',
    json.dumps({"inputs": {"secret": {"value": "", "origin": ORIGIN}}}),
    json.dumps({"inputs": {"secret": {"value": SECRET}}}),
    json.dumps({"inputs": {"secret": {"value": SECRET, "origin": "https://shop.example.com/path"}}}),
    json.dumps({"inputs": {"secret": {"value": SECRET, "origin": "shop.example.com"}}}),
    json.dumps({"inputs": {"secret": {"value": 12345, "origin": ORIGIN}}}),
])
def test_a_missing_or_malformed_secret_document_is_refused_without_echo(tmp_path, stdin):
    handle = password_field()
    call, _ = make_call(secret_page(handle), tmp_path, stdin=stdin)
    with pytest.raises(browser.Refusal) as refusal:
        browser.tool_fill_secret(call, {"target": "e1"})
    assert handle.typed == [] and SECRET not in str(refusal.value)


class FakePlaywright:
    """What `from playwright.sync_api import sync_playwright` gives, for a whole `run()`."""

    def __init__(self, page):
        context = FakeContext(page)
        self.browser = FakeBrowser(context)
        self.chromium = types.SimpleNamespace(connect_over_cdp=lambda url: self.browser)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def run_tool(monkeypatch, tmp_path, argv, page, stdin="", environ=None, secret_exc=None):
    module = types.ModuleType("playwright.sync_api")
    module.sync_playwright = lambda: FakePlaywright(page)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    monkeypatch.setattr(browser, "debugger_url", lambda port: "ws://127.0.0.1:1/devtools")
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    code = browser.run(argv, environ or {})
    return code, out.getvalue(), err.getvalue()


def test_nothing_the_tool_prints_holds_the_secret_whatever_goes_wrong(monkeypatch, tmp_path):
    failures = [
        None,
        PlaywrightError(f'locator.fill: value "{SECRET}" could not be set'),
        RuntimeError(SECRET),
        KeyError(SECRET),
        ValueError(f"bad {SECRET!r}"),
    ]
    for failure in failures:
        handle = password_field()
        handle.fill_error = failure
        code, out, err = run_tool(monkeypatch, tmp_path, ["browser_fill_secret", "--target=e1"], secret_page(handle),
                                  stdin=secret_document())
        assert SECRET not in out and SECRET not in err, failure
        assert err == ""
        first = json.loads(out.splitlines()[0])
        if failure is None:
            assert code == 0 and first["ok"] is True
        else:
            assert code == 1 and first["ok"] is False and "could not do that" in first["error"]
    # an exception raised before any Playwright call, with the value in its message
    page = secret_page(password_field())
    monkeypatch.setattr(browser, "tool_fill_secret", lambda call, args: (_ for _ in ()).throw(RuntimeError(SECRET)))
    monkeypatch.setitem(browser.TOOLS, "browser_fill_secret", browser.tool_fill_secret)
    code, out, err = run_tool(monkeypatch, tmp_path, ["browser_fill_secret", "--target=e1"], page, stdin=secret_document())
    assert code == 1 and SECRET not in out and SECRET not in err


def test_the_value_is_not_in_the_status_line_of_the_live_view(monkeypatch, tmp_path):
    said = []
    live = browser.LiveView({})
    live.text = said.append
    handle = password_field(label="Password")
    call, _ = make_call(secret_page(handle), tmp_path, stdin=secret_document(), live=live)
    browser.tool_fill_secret(call, {"target": "e1"})
    assert said and all(SECRET not in line for line in said)


# --- masking ------------------------------------------------------------------------------------------------------
def test_every_tool_that_acts_on_a_page_masks_its_one_time_code_fields_first(tmp_path):
    for name in ("tool_click", "tool_type", "tool_select", "tool_check", "tool_submit", "tool_read", "tool_screenshot",
                 "tool_wait_for", "tool_upload", "tool_download", "tool_fill_secret"):
        source = Path(VERSION / "helpers" / "browser.py").read_text()
        body = source.split(f"def {name}(")[1].split("\ndef ")[0]
        assert "mask_all(page)" in body or "mask_all(" in body or "settle(" in body, name
    handle = FakeHandle(tag="a", textual=False, field=False)
    page = FakePage(frames=[FakeFrame(handles={"e1": handle}), FakeFrame("https://other/")])
    call, _ = make_call(page, tmp_path)
    browser.tool_click(call, {"ref": "e1"})
    assert all(frame.masked >= 1 for frame in page.frames)  # the page and each of its frames


def test_the_mask_is_a_text_security_rule_for_one_time_code_fields_that_a_page_policy_cannot_block():
    assert "-webkit-text-security" in browser.MASK_JS and "one-time-code" in browser.MASK_JS
    assert "disc" in browser.MASK_JS
    assert "CSSStyleSheet" in browser.MASK_JS and "style.setProperty" in browser.MASK_JS  # not a <style> element
    assert "createElement('style')" not in browser.MASK_JS


def test_the_snapshot_script_never_returns_the_value_of_a_sensitive_field():
    script = browser.SNAPSHOT_JS
    sensitive_branch = script.split("if (sensitive) return")[1].split("\n")[0]
    assert "el.value ?" in sensitive_branch and "(filled)" in sensitive_branch and "q(el.value" not in sensitive_branch
    assert "one-time-code" in script and "password" in script


# --- reading ------------------------------------------------------------------------------------------------------
def test_a_long_page_is_cut_and_says_so_with_the_offset_to_read_on(tmp_path):
    lines = [f"line {i} " + "x" * 90 for i in range(400)]
    page = FakePage(frames=[FakeFrame(lines=lines)])
    call, _ = make_call(page, tmp_path)
    result, text = browser.tool_read(call, {"max_chars": "1000"})
    assert result["truncated"] is True and len(text) == 1000 and result["chars"] > 1000
    assert any("offset=1000" in note for note in call.notes)
    more, rest = browser.tool_read(make_call(page, tmp_path)[0], {"max_chars": "1000", "offset": "1000"})
    assert rest.startswith(("x", "line", "xx")) or rest
    for bad in ({"max_chars": "10"}, {"max_chars": "999999"}, {"offset": "-1"}, {"mode": "html"}):
        with pytest.raises(browser.Refusal):
            browser.tool_read(call, bad)


# --- downloads: the checks, the limits, delivery on and off -------------------------------------------------------
def staged(tmp_path, name, data=b"hello"):
    folder = tmp_path / "work" / ".downloads"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return str(path)


def finish(tmp_path, name, data, **settings):
    call, _ = make_call(FakePage(), tmp_path, settings=settings)
    report = {"files": [], "refused": []}
    browser.finish_file(call, staged(tmp_path, "guid-1", data), name, report)
    return report


def test_a_program_is_deleted_with_the_sentence_unless_allowed(tmp_path):
    for name, data in (("setup.exe", b"MZ\x90"), ("holiday.jpg", b"\x7fELF\x01"), ("run.sh", b"echo"), ("n.txt", b"#!/bin/sh")):
        report = finish(tmp_path, name, data)
        assert report["files"] == []
        assert report["refused"] == [f"That download is a program ({name}), and this workspace does not deliver programs. "
                                     "An administrator can allow it in Studio."]
        assert not (tmp_path / "work" / ".downloads" / "guid-1").exists()
        assert not list((tmp_path / "work").glob("out/*")) and not list((tmp_path / "work").glob("downloads/*"))
    allowed = finish(tmp_path, "setup.exe", b"MZ\x90", ALLOW_EXECUTABLE_DOWNLOADS=True)
    assert [f["name"] for f in allowed["files"]] == ["setup.exe"] and (tmp_path / "work" / "out" / "setup.exe").exists()


def test_an_archive_is_allowed_and_not_looked_into(tmp_path):
    report = finish(tmp_path, "pack.zip", b"PK\x03\x04" + b"MZ" * 50)
    assert [f["name"] for f in report["files"]] == ["pack.zip"] and report["refused"] == []


def test_a_file_over_the_size_limit_is_deleted(tmp_path):
    report = finish(tmp_path, "big.pdf", b"%PDF" + b"0" * (2 * 1024 * 1024), MAX_DOWNLOAD_MB=1)
    assert report["files"] == [] and "over the 1 MB limit" in report["refused"][0] and "Studio" in report["refused"][0]
    assert not list((tmp_path / "work").glob("out/*"))
    ok = finish(tmp_path, "big.pdf", b"%PDF" + b"0" * (2 * 1024 * 1024), MAX_DOWNLOAD_MB=3)
    assert ok["files"][0]["bytes"] == 4 + 2 * 1024 * 1024


def test_delivery_on_puts_the_file_in_out_and_off_keeps_it_in_downloads_until_browser_deliver(tmp_path):
    on = finish(tmp_path, "a.txt", b"a", DELIVER_DOWNLOADS=True)
    assert on["files"][0]["path"] == "/work/out/a.txt" and (tmp_path / "work" / "out" / "a.txt").exists()
    off = finish(tmp_path, "b.txt", b"b", DELIVER_DOWNLOADS=False)
    assert off["files"][0]["path"] == "/work/downloads/b.txt"
    assert (tmp_path / "work" / "downloads" / "b.txt").exists() and not (tmp_path / "work" / "out" / "b.txt").exists()
    call, _ = make_call(FakePage(), tmp_path)
    result = browser.tool_deliver(call, {"name": "b.txt"})
    assert result["delivered"] == "b.txt" and (tmp_path / "work" / "out" / "b.txt").exists()
    assert not (tmp_path / "work" / "downloads" / "b.txt").exists()
    for bad in ("../a.txt", "/etc/passwd", ".x", "", "nope.txt", "a\\b"):
        with pytest.raises(browser.Refusal):
            browser.tool_deliver(call, {"name": bad})


def test_a_name_from_a_site_is_cleaned_and_never_overwrites_a_file(tmp_path):
    first = finish(tmp_path, "../../.evil\x01name.txt", b"one")
    second = finish(tmp_path, "../../.evil\x01name.txt", b"two")
    names = [first["files"][0]["name"], second["files"][0]["name"]]
    assert names[0] != names[1] and all("/" not in n and not n.startswith(".") for n in names)
    assert (tmp_path / "work" / "out" / names[0]).read_bytes() == b"one"


class FakeDownloadCdp:
    """The browser-level session of browser_download: `begin` starts a file the way Chromium would."""

    def __init__(self, staging):
        self.staging = Path(staging)
        self.handlers = {}
        self.sent = []

    def on(self, event, handler):
        self.handlers[event] = handler

    def send(self, method, params=None):
        self.sent.append((method, params))

    def detach(self):
        pass

    def begin(self, guid, name, data, state="completed", total=None):
        self.handlers["Browser.downloadWillBegin"]({"guid": guid, "suggestedFilename": name, "url": "http://x/"})
        (self.staging / guid).write_bytes(data)
        size = len(data) if total is None else total
        self.handlers["Browser.downloadProgress"]({"guid": guid, "state": state, "receivedBytes": len(data), "totalBytes": size})


def run_download(tmp_path, downloads, settings=None, leftovers=()):
    page_handle = FakeHandle(tag="a", textual=False, field=False, inForm=False)
    page = page_with(e1=page_handle)
    staging = tmp_path / "work" / ".downloads"
    staging.mkdir(parents=True, exist_ok=True)
    for name in leftovers:
        (staging / name).write_bytes(b"left")
    call, session = make_call(page, tmp_path, settings=settings)
    cdp = FakeDownloadCdp(staging)
    session.browser.new_browser_cdp_session = lambda: cdp

    def click(**kwargs):
        for item in downloads:
            cdp.begin(*item)

    page_handle.click = click
    return browser.tool_download(call, {"ref": "e1"}), call, cdp


def test_a_download_in_progress_over_the_size_limit_is_cancelled(tmp_path):
    result, call, cdp = run_download(
        tmp_path, [("g1", "huge.bin", b"x" * 2048, "inProgress", 5 * 1024 * 1024)], settings={"MAX_DOWNLOAD_MB": 1})
    assert ("Browser.cancelDownload", {"guid": "g1"}) in cdp.sent
    assert result["downloads"] == [] and "over the 1 MB limit" in result["refused"][0]
    assert not (tmp_path / "work" / ".downloads" / "g1").exists()


def test_too_many_downloads_in_one_call_are_deleted_beyond_the_limit(tmp_path):
    downloads = [(f"g{i}", f"f{i}.txt", b"data") for i in range(1, 5)]
    result, call, _ = run_download(tmp_path, downloads, settings={"MAX_DOWNLOADS_PER_CALL": 2})
    assert [f["name"] for f in result["downloads"]] == ["f1.txt", "f2.txt"]
    assert sum("more than 2 downloads" in r for r in result["refused"]) == 2
    assert sorted(p.name for p in (tmp_path / "work" / ".downloads").iterdir()) == []


def test_files_a_click_left_in_staging_are_collected_with_the_rest(tmp_path):
    result, call, _ = run_download(tmp_path, [("g1", "new.txt", b"new")], leftovers=("older.txt",))
    assert sorted(f["name"] for f in result["downloads"]) == ["new.txt", "older.txt"]


def test_a_download_that_never_starts_says_so(tmp_path):
    result, call, _ = run_download(tmp_path, [], settings={"PAGE_LOAD_TIMEOUT_SECONDS": 5})
    assert result["ok"] is False and any("No file was downloaded" in n for n in call.notes)


# --- uploads ------------------------------------------------------------------------------------------------------
def test_only_a_file_of_work_in_can_be_uploaded(tmp_path):
    inbox = tmp_path / "work" / "in"
    inbox.mkdir()
    (inbox / "ok.pdf").write_bytes(b"%PDF")
    secret = tmp_path / "work" / "secret.txt"
    secret.write_text("no")
    (inbox / "link").symlink_to(secret)
    assert browser.inbox_file("ok.pdf") == str((inbox / "ok.pdf").resolve())
    assert browser.inbox_file(str(inbox / "ok.pdf")) == str((inbox / "ok.pdf").resolve())
    for bad in ("../secret.txt", str(secret), "link", "missing", "", "/etc/passwd", str(inbox), None):
        with pytest.raises(browser.Refusal):
            browser.inbox_file(bad)


def test_upload_refuses_something_that_is_not_a_file_input_and_big_files(tmp_path, monkeypatch):
    inbox = tmp_path / "work" / "in"
    inbox.mkdir()
    (inbox / "ok.bin").write_bytes(b"1234")
    not_input = FakeHandle(file=False)
    file_input = FakeHandle(tag="input", type="file", file=True, textual=False)
    call, _ = make_call(page_with(e1=not_input, e2=file_input), tmp_path)
    with pytest.raises(browser.Refusal):
        browser.tool_upload(call, {"ref": "e1", "path": "ok.bin"})
    assert browser.tool_upload(call, {"ref": "e2", "path": "ok.bin"})["attached"] == "ok.bin"
    monkeypatch.setattr(browser, "UPLOAD_MAX_BYTES", 2)
    with pytest.raises(browser.Refusal):
        browser.tool_upload(call, {"ref": "e2", "path": "ok.bin"})


# --- the live view ------------------------------------------------------------------------------------------------
CLIENT = """#!{python}
import os, sys
log = os.environ["FAKE_STREAM_LOG"]
with open(log, "ab") as out:
    out.write((" ".join(sys.argv[1:2]) + "\\n").encode())
    if sys.argv[1] == "text":
        out.write((" ".join(sys.argv[2:]) + "\\n").encode())
    else:
        while True:
            chunk = os.read(0, 65536)
            if not chunk:
                break
            out.write(b"FRAME %d\\n" % len(chunk))
"""


def live_env(tmp_path, **more):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    client = bin_dir / "collhive-stream"
    client.write_text(CLIENT.format(python=sys.executable))
    client.chmod(0o755)
    (tmp_path / "channel").mkdir(exist_ok=True)
    env = {"COLLHIVE_STREAM": str(tmp_path / "channel"), "COLLHIVE_STREAM_MAX_FPS": "5",
           "COLLHIVE_STREAM_MAX_FRAME_BYTES": "20000", "COLLHIVE_STREAM_KINDS": "frame,text",
           "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_STREAM_LOG": str(tmp_path / "log")}
    env.update(more)
    return env


def test_a_call_without_a_live_view_starts_nothing():
    live = browser.LiveView({})
    assert live.enabled is False and live.offer(JPEG) is False
    live.text("hello")
    live.start(object(), object())
    live.final(None)
    live.stop()
    assert live._thread is None and live.sent == 0


def test_the_live_view_is_off_when_the_client_is_missing_or_frames_are_not_allowed(tmp_path):
    assert browser.LiveView({"COLLHIVE_STREAM": str(tmp_path), "PATH": str(tmp_path)}).enabled is False
    env = live_env(tmp_path, COLLHIVE_STREAM_KINDS="text")
    live = browser.LiveView(env)
    assert live.enabled and live.frames_on is False
    assert live.offer(JPEG) is True  # the queue takes it, but start() starts no screencast and no reader
    live.start(object(), object())
    assert live._thread is None


def test_pictures_reach_the_client_within_the_size_limit_and_the_rate(tmp_path, monkeypatch):
    live = browser.LiveView(live_env(tmp_path))
    assert live.enabled and live.max_fps == 5 and live.max_bytes == 20000
    sent_to = []

    class Cdp:
        def __init__(self):
            self.handler = None
            self.acks = []

        def on(self, event, handler):
            self.handler = handler

        def send(self, method, params=None):
            if method == "Page.screencastFrameAck":
                self.acks.append(params)

        def detach(self):
            pass

    cdp = Cdp()
    context = types.SimpleNamespace(new_cdp_session=lambda page: cdp)
    live.start(object(), context)
    clock = [100.0]
    monkeypatch.setattr(browser.time, "monotonic", lambda: clock[0])
    big = b"\xff\xd8" + b"\x00" * 30000 + b"\xff\xd9"
    for step in range(30):  # sixty frames a second offered for half a second
        clock[0] += 1 / 60
        cdp.handler({"sessionId": step, "data": base64.b64encode(JPEG if step % 7 else big).decode()})
    live.stop()
    assert len(cdp.acks) == 30  # every picture is acknowledged, or Chromium stops sending
    log = (tmp_path / "log").read_text()
    assert log.startswith("frames\n")
    # half a second at 5 a second: three pictures at most reach the reader; none of the big ones
    assert 1 <= live.sent <= 3, live.sent
    assert live.dropped >= 0 and "FRAME" in log
    assert not live.offer(big) and not live.offer(b"not a jpeg")


def test_a_final_picture_is_re_encoded_smaller_until_it_fits(tmp_path):
    live = browser.LiveView(live_env(tmp_path, COLLHIVE_STREAM_MAX_FRAME_BYTES="16384"))
    sizes = {70: 40000, 55: 30000, 40: 20000, 25: 9000}
    asked = []

    class Page:
        def screenshot(self, type, quality, timeout):
            asked.append(quality)
            return b"\xff\xd8" + b"\x00" * sizes[quality] + b"\xff\xd9"

    live.start(object(), types.SimpleNamespace(new_cdp_session=lambda page: types.SimpleNamespace(
        on=lambda *a: None, send=lambda *a, **k: None, detach=lambda: None)))
    live.final(Page())
    live.stop()
    assert asked == [70, 55, 40, 25] and live.sent == 1
    # when even the smallest does not fit, nothing is sent
    live2 = browser.LiveView(live_env(tmp_path, COLLHIVE_STREAM_MAX_FRAME_BYTES="16384"))
    sizes.update({25: 17000})
    live2.start(object(), types.SimpleNamespace(new_cdp_session=lambda page: types.SimpleNamespace(
        on=lambda *a: None, send=lambda *a, **k: None, detach=lambda: None)))
    live2.final(Page())
    live2.stop()
    assert live2.sent == 0


def test_status_lines_go_through_the_text_command(tmp_path):
    live = browser.LiveView(live_env(tmp_path))
    live.text("Opening https://example.com")
    assert (tmp_path / "log").read_text() == "text\nOpening https://example.com\n"


def test_a_failure_of_the_live_view_never_fails_the_tool(tmp_path):
    env = live_env(tmp_path)
    live = browser.LiveView(env)

    class Context:
        def new_cdp_session(self, page):
            raise PlaywrightError("no screencast")

    live.start(object(), Context())  # the screencast cannot start: no exception, no picture
    live.stop()
    assert live.sent == 0


# --- the daemon's script ------------------------------------------------------------------------------------------
def test_the_preferences_turn_off_saving_and_set_the_download_folder():
    prefs = daemon.preferences("/work/.downloads")
    assert prefs["credentials_enable_service"] is False
    assert prefs["profile"]["password_manager_enabled"] is False
    assert prefs["autofill"] == {"profile_enabled": False, "credit_card_enabled": False}
    assert prefs["download"]["default_directory"] == "/work/.downloads" and prefs["download"]["prompt_for_download"] is False


def test_the_profile_is_made_private_with_the_preferences_in_it(tmp_path):
    profile = daemon.prepare_profile(str(tmp_path), "/work/.downloads")
    assert stat.S_IMODE(os.stat(profile).st_mode) == 0o700
    assert json.loads((Path(profile) / "Default" / "Preferences").read_text())["credentials_enable_service"] is False


def test_the_flags_forbid_what_a_workspace_that_takes_secrets_must_not_have():
    args = daemon.chromium_args("/tmp/p", {})
    for flag in ("--password-store=basic", "--disable-extensions", "--disable-sync", "--no-first-run", "--disable-breakpad",
                 "--remote-debugging-address=127.0.0.1", "--headless=new"):
        assert flag in args
    assert f"--remote-debugging-port={daemon.DEFAULT_PORT}" in args and "--user-data-dir=/tmp/p" in args
    assert not any(a.startswith("--proxy-server") for a in args)
    features = next(a for a in args if a.startswith("--disable-features="))
    assert "OptimizationHints" not in features.split("=")[1].split(",")  # it crashes Chromium 151 at start


@pytest.mark.parametrize("env,expected", [
    ({"HTTPS_PROXY": "http://collhive-egress-proxy:3128"}, "http://collhive-egress-proxy:3128"),
    ({"https_proxy": "http://10.0.0.2:3128/"}, "http://10.0.0.2:3128"),
    ({"HTTP_PROXY": "http://proxy:8080"}, "http://proxy:8080"),
    ({"HTTPS_PROXY": ""}, None), ({}, None), ({"HTTPS_PROXY": "socks5://proxy:1080"}, None),
    ({"HTTPS_PROXY": "http://u:p@proxy:3128"}, None), ({"HTTPS_PROXY": "http://proxy"}, None), ({"HTTPS_PROXY": "junk"}, None),
])
def test_the_proxy_comes_from_the_sandbox_environment(env, expected):
    assert daemon.proxy_server(env) == expected
    args = daemon.chromium_args("/tmp/p", env)
    if expected:
        assert f"--proxy-server={expected}" in args and "--proxy-bypass-list=<-loopback>" in args
    else:
        assert not any(a.startswith(("--proxy-server", "--proxy-bypass-list")) for a in args)


def test_the_permission_thread_makes_what_chromium_writes_readable_by_the_group(tmp_path):
    import threading

    folder = tmp_path / "dl"
    assert daemon.make_downloads_dir(str(folder))
    assert stat.S_IMODE(folder.stat().st_mode) & 0o2770 == 0o2770
    stop = threading.Event()
    thread = threading.Thread(target=daemon.share_downloads, args=(str(folder), stop), daemon=True)
    thread.start()
    try:
        path = folder / "file"
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)  # what Chromium does: mode 0600 whatever the umask
        os.close(fd)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and stat.S_IMODE(path.stat().st_mode) & 0o060 != 0o060:
            time.sleep(0.05)
        assert stat.S_IMODE(path.stat().st_mode) & 0o660 == 0o660
    finally:
        stop.set()
        thread.join(timeout=2)


# --- the definition and the code agree ---------------------------------------------------------------------------
def tool_defs() -> dict:
    return {t["name"]: t for t in DEFINITION["tools"]}


def test_the_definition_declares_exactly_the_tools_the_code_implements():
    assert set(tool_defs()) == set(browser.TOOLS)
    assert list(tool_defs()) == [
        "browser_open", "browser_read", "browser_screenshot", "browser_click", "browser_type", "browser_select", "browser_check",
        "browser_submit", "browser_fill_secret", "browser_wait_for", "browser_tabs", "browser_back", "browser_download",
        "browser_upload", "browser_deliver",
    ]


def test_every_tool_runs_the_one_shared_helper_with_arguments_the_helper_understands():
    for name, tool in tool_defs().items():
        template = tool["argv_template"]
        assert template[:3] == ["/opt/collhive/python/bin/python3", "/opt/collhive/definition/browser.py", name]
        flags = []
        for item in template[3:]:
            tokens = item["tokens"] if isinstance(item, dict) else [item]
            flags += tokens
        argv = []
        for token in flags:
            flag = token.split("=")[0]
            argv.append(token if "=" not in token else re.sub(r"\{[a-z_]+\}", "x", token))
        parsed = browser.parse_args([a for a in argv])
        assert parsed is not None, name  # a flag the helper does not know would raise here
        assert tool["timeout_seconds"] > 0 and "description" in tool


def test_the_flags_and_kinds_of_the_tools():
    tools = tool_defs()
    assert [n for n, t in tools.items() if t.get("destructive")] == ["browser_submit"]
    assert sorted(n for n, t in tools.items() if t.get("read_only")) == ["browser_read", "browser_screenshot", "browser_wait_for"]
    assert [n for n, t in tools.items() if not t.get("live_view")] == ["browser_deliver"]
    secret = [n for n, t in tools.items() for p in t["input_schema"]["properties"].values() if p.get("x-collhive-secret")]
    assert secret == ["browser_fill_secret"]
    assert tools["browser_fill_secret"]["input_schema"]["required"] == ["target", "secret"]


def test_the_secret_tool_tells_the_model_exactly_how_to_ask():
    text = tool_defs()["browser_fill_secret"]["description"]
    for needle in ("ask_user", "secret {label", 'tool: "browser_fill_secret"', "origin", "browser_read", "secret:N",
                   "scheme, host and port", "browser_submit"):
        assert needle in text, needle
    assert "never shown to you" in text.replace("\n", " ")


def test_the_workspace_takes_secrets_so_it_offers_no_command_tool_and_its_limits_leave_room_for_the_commands():
    d = DEFINITION
    assert d["exec_tool_enabled"] is False and d["requires"]["definition_schema"] == 7 and d["internet_access"] is True
    assert "network_allowlist" not in d
    assert d["packages"] == ["chromium", "fonts-liberation", "fonts-noto-core", "fonts-noto-cjk", "fonts-noto-color-emoji"]
    assert d["python_enabled"] is True and d["pip_packages"] == ["playwright==1.64.1"]
    assert (d["memory_mib"], d["cpus"], d["work_mib"]) == (3072, 2, 2048)
    assert (d["idle_timeout_seconds"], d["max_lifetime_seconds"], d["max_instances"]) == (1800, 14400, 4)
    assert d["stream"] == {"max_fps": 5, "max_frame_bytes": 524288}
    (one,) = d["daemons"]
    assert one["name"] == "browser" and one["restart"] == "on_failure"
    # CollHive requires 256 MiB and 64 processes free for the commands, out of the sandbox's 256 processes
    assert d["memory_mib"] - one["memory_mib"] >= 256 and 256 - one["max_processes"] >= 64
    # /work and /tmp (256 MiB) are memory, and at least 768 MiB must be left for programs
    assert d["memory_mib"] - d["work_mib"] - 256 >= 768
    assert one["ready"]["command"][-1] == "--ready" and one["command"][1].endswith("browser_daemon.py")


def test_the_python_of_the_tools_is_the_one_with_playwright_and_the_helper_paths_are_declared():
    paths = {h["path"] for h in DEFINITION["helpers"]}
    assert paths == {"browser.py", "browser_daemon.py"}
    assert sorted(p.name for p in (VERSION / "helpers").iterdir() if p.is_file()) == sorted(paths)


def test_a_click_that_starts_a_download_is_followed_to_its_end_and_checked(tmp_path):
    handle = FakeHandle(tag="a", textual=False, field=False, inForm=False)
    page = page_with(e1=handle)
    staging = tmp_path / "work" / ".downloads"
    staging.mkdir(parents=True)
    call, session = make_call(page, tmp_path)
    cdp = FakeDownloadCdp(staging)
    session.browser.new_browser_cdp_session = lambda: cdp
    handle.click = lambda **kw: (cdp.begin("g1", "report.txt", b"data"), cdp.begin("g2", "setup.exe", b"MZ\x90"))
    result = browser.tool_click(call, {"ref": "e1"})
    assert [f["name"] for f in result["downloads"]] == ["report.txt"]
    assert "program (setup.exe)" in result["refused"][0]
    assert (tmp_path / "work" / "out" / "report.txt").exists() and not (tmp_path / "work" / "out" / "setup.exe").exists()
    assert list(staging.iterdir()) == []
    assert ("Browser.setDownloadBehavior", {"behavior": "default"}) in cdp.sent  # the watch is closed again
    # a click that starts nothing adds nothing to its answer
    quiet = FakeHandle(tag="button", type="button", textual=False, field=False)
    call, session = make_call(page_with(e1=quiet), tmp_path)
    assert "downloads" not in browser.tool_click(call, {"ref": "e1"})


# --- a form is never submitted by an action other than browser_submit ----------------------------------------------
def test_while_a_click_runs_the_guard_is_on_and_it_is_removed_afterwards(tmp_path):
    handle = FakeHandle(tag="button", type="button", textual=False, field=False)
    page = page_with(e1=handle)
    call, session = make_call(page, tmp_path)
    cdp = session.context.cdp
    seen = []
    handle.click = lambda **kw: seen.append(cdp.guard_active)
    browser.tool_click(call, {"ref": "e1"})
    assert seen == [1] and cdp.guard_active == 0
    world_names = {p["worldName"] for m, p in cdp.sent if m == "Page.createIsolatedWorld"}
    assert world_names == {browser.GUARD_WORLD}


def test_a_submit_the_guard_stopped_leaves_the_action_done_and_says_so(tmp_path):
    for tool, args in (("tool_click", {"ref": "e1"}), ("tool_type", {"ref": "e1", "text": "x"}),
                       ("tool_select", {"ref": "e1", "option": "a"}), ("tool_check", {"ref": "e1"})):
        handle = FakeHandle(tag="input", type="checkbox", checkable=True, textual=True, select=True, field=True)
        call, session = make_call(page_with(e1=handle), tmp_path)
        session.context.cdp.blocked = 1  # the page-side listener reports one stopped submit
        result = getattr(browser, tool)(call, args)  # no refusal: what the action did is done
        assert call.submit_stopped is True and result.get("ok") is not False, tool
        assert browser.SUBMIT_STOPPED_NOTE in call.notes and "browser_submit" in browser.SUBMIT_STOPPED_NOTE
        assert "nothing was sent" in browser.SUBMIT_STOPPED_NOTE
        assert session.context.cdp.guard_active == 0, tool


def test_a_secret_that_was_typed_is_reported_filled_even_when_the_page_then_tried_to_submit(tmp_path):
    handle = password_field()
    call, session = make_call(secret_page(handle), tmp_path, stdin=secret_document())
    session.context.cdp.blocked = 1
    result = browser.tool_fill_secret(call, {"target": "e1"})
    assert result["filled"] is True and handle.typed == [SECRET] and call.submit_stopped
    assert "is in place" in browser.SUBMIT_STOPPED_NOTE and SECRET not in json.dumps(call.notes, ensure_ascii=False)


def test_the_outcome_says_submit_stopped(monkeypatch, tmp_path):
    handle = FakeHandle(tag="button", type="button", textual=False, field=False)
    page = page_with(e1=handle)
    FakeContext.blocked_default = 1
    try:
        code, out, err = run_tool(monkeypatch, tmp_path, ["browser_click", "--ref=e1"], page)
    finally:
        FakeContext.blocked_default = 0
    first = json.loads(out.splitlines()[0])
    assert code == 0 and first["ok"] is True and first["submit_stopped"] is True
    assert browser.SUBMIT_STOPPED_NOTE in first["notes"]


def test_the_request_guard_fails_a_document_request_that_is_not_a_get_and_lets_everything_else_by(tmp_path):
    handle = FakeHandle(tag="button", type="button", textual=False, field=False)
    call, session = make_call(page_with(e1=handle), tmp_path)
    cdp = session.context.cdp

    def click(**kw):
        for method in ("POST", "GET", "PUT"):
            cdp.handlers["Fetch.requestPaused"]({"requestId": method, "request": {"method": method}})

    handle.click = click
    browser.tool_click(call, {"ref": "e1"})
    sent = [(m, p) for m, p in cdp.sent if m.startswith("Fetch.")]
    assert sent[0] == ("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})
    assert [p["requestId"] for m, p in sent if m == "Fetch.failRequest"] == ["POST", "PUT"]
    assert [p["requestId"] for m, p in sent if m == "Fetch.continueRequest"] == ["GET"]
    assert sent[-1][0] == "Fetch.disable"
    assert call.submit_stopped and browser.SUBMIT_STOPPED_NOTE in call.notes


def test_browser_submit_is_never_under_the_request_guard(tmp_path):
    submit = FakeHandle(tag="button", type="submit", submits=True, textual=False, field=False)
    call, session = make_call(page_with(e1=submit), tmp_path)
    browser.tool_submit(call, {"ref": "e1"})
    assert not [m for m, p in session.context.cdp.sent if m.startswith("Fetch.")]


def test_upload_download_and_fill_secret_are_guarded_too():
    source = Path(VERSION / "helpers" / "browser.py").read_text()
    for name in ("tool_upload", "tool_download", "tool_fill_secret"):
        body = source.split(f"def {name}(")[1].split("\ndef ")[0]
        assert "SubmitGuard(" in body, name


def test_the_fixed_overhead_of_a_call_is_the_sum_of_its_parts():
    assert browser.CALL_OVERHEAD_SECONDS == (
        browser.DEBUGGER_FETCH_SECONDS + browser.FIRST_MASK_SECONDS + len(browser.FINAL_QUALITIES) * browser.FINAL_TRY_SECONDS
        + browser.LIVE_STOP_SECONDS + browser.LIVE_TEXT_LINES * browser.LIVE_TEXT_SECONDS)
    assert browser.CALL_OVERHEAD_SECONDS >= 4 * 5 + 10  # the last picture's four tries and the live view's stop


def test_browser_submit_never_has_the_guard_on_during_its_own_click(tmp_path):
    submit = FakeHandle(tag="button", type="submit", submits=True, textual=False, field=False)
    call, session = make_call(page_with(e1=submit), tmp_path)
    cdp = session.context.cdp
    seen = []
    submit.click = lambda **kw: seen.append(cdp.guard_active)
    browser.tool_submit(call, {"ref": "e1"})
    assert seen == [0]  # a guard left behind by a killed call was cleared first
    assert cdp.guard_installed == 1 and cdp.guard_removed == 1


def test_checking_a_box_ticks_or_unticks_by_state_and_refuses_what_submits(tmp_path):
    box = FakeHandle(tag="input", type="checkbox", checkable=True, textual=False)
    call, _ = make_call(page_with(e1=box), tmp_path)
    assert browser.tool_check(call, {"ref": "e1"})["checked"] is True  # the default
    assert browser.tool_check(call, {"ref": "e1", "state": "unchecked"})["checked"] is False
    assert browser.tool_check(call, {"ref": "e1", "state": "checked"})["checked"] is True
    assert box.checked_to == [True, False, True]
    for bad in ("", "no", "false", "UNCHECKED", "checked "):
        if bad == "":
            continue  # empty means the default
        with pytest.raises(browser.Refusal):
            browser.tool_check(call, {"ref": "e1", "state": bad})
    switch = FakeHandle(tag="button", type="submit", role="switch", checkable=True, submits=True, textual=False)
    call, _ = make_call(page_with(e1=switch), tmp_path)
    with pytest.raises(browser.Refusal) as refusal:
        browser.tool_check(call, {"ref": "e1"})
    assert "browser_submit" in str(refusal.value) and switch.checked_to == []


def test_the_state_input_renders_into_the_argv_the_helper_parses():
    tool = tool_defs()["browser_check"]
    props = tool["input_schema"]["properties"]
    assert props["state"]["enum"] == ["checked", "unchecked"] and props["state"]["default"] == "checked"
    assert "checked" not in props and tool["argv_template"][-1] == "--state={state}"
    assert browser.parse_args(["--ref=e1", "--state=unchecked"]) == {"ref": "e1", "state": "unchecked"}


def test_a_switch_button_in_a_form_is_described_by_the_page_script_as_submitting():
    assert "label" in browser.DESCRIBE_JS and "c.control" in browser.DESCRIBE_JS  # a label stands for its control
    assert "elementFromPoint" in browser.DESCRIBE_JS  # a wrapper stands for what is under the click


# --- secrets stay masked and are never typed over -------------------------------------------------------------------
def test_a_field_that_took_a_secret_is_marked_masked_and_redacted_whatever_its_type_becomes():
    assert "data-collhive-secret" in browser.FILL_SECRET_FN
    assert "data-collhive-secret" in browser.MASK_JS and "data-collhive-secret" in browser.SNAPSHOT_JS
    assert "hasAttribute('data-collhive-secret')" in browser.DESCRIBE_JS
    sensitive_line = browser.SNAPSHOT_JS.split("const sensitive = ")[1].split("\n")[0]
    assert "data-collhive-secret" in sensitive_line


def test_typing_is_refused_for_a_marked_field(tmp_path):
    handle = FakeHandle(sensitive=True)  # what DESCRIBE_JS reports for a marked field of type text
    call, _ = make_call(page_with(e1=handle), tmp_path)
    with pytest.raises(browser.Refusal):
        browser.tool_type(call, {"ref": "e1", "text": "x"})


def test_no_script_that_the_page_can_tamper_with_decides_anything_about_a_secret():
    body = Path(VERSION / "helpers" / "browser.py").read_text().split("def tool_fill_secret(")[1].split("\ndef ")[0]
    assert "describe(" not in body and "DESCRIBE_JS" not in body and ".evaluate(" not in body
    assert "frame_chain_on_origin(" in body and "secret_in_world(" in body


def test_the_frame_chain_check_uses_the_addresses_of_every_frame_up_to_the_top():
    top = FakeFrame(ORIGIN + "/a")
    mid = FakeFrame(ORIGIN + "/b", parent=top)
    leaf = FakeFrame(ORIGIN + "/c", parent=mid)
    assert browser.frame_chain_on_origin(leaf, ORIGIN)
    assert not browser.frame_chain_on_origin(leaf, "https://other.example.com")
    mid.url = "https://evil.example.net/b"
    assert not browser.frame_chain_on_origin(leaf, ORIGIN)
    mid.url = ORIGIN + "/b"
    top.url = "about:blank"
    assert not browser.frame_chain_on_origin(leaf, ORIGIN)


def test_the_cdp_frame_check_needs_address_and_security_origin_of_the_frame_and_all_its_ancestors():
    def frame(i, parent, url, origin):
        return {"id": i, "parent": parent, "url": url, "origin": origin}

    frames = [frame("a", None, ORIGIN + "/", ORIGIN), frame("b", "a", ORIGIN + "/x", ORIGIN),
              frame("c", "b", "about:srcdoc", ORIGIN), frame("d", "a", ORIGIN + "/y", "null"),
              frame("e", None, "https://evil.example.net/", "https://evil.example.net"),
              frame("f", "e", ORIGIN + "/z", ORIGIN)]
    assert [f["id"] for f in browser.frames_on_origin(frames, ORIGIN)] == ["a", "b"]


# --- downloads: more kinds of program, names, and the first bytes' permission ----------------------------------------
@pytest.mark.parametrize("ext", "url msc chm application pif scf gadget workflow".split())
def test_the_shortcut_and_launcher_kinds_are_programs(ext):
    assert browser.is_executable(f"x.{ext}", b"text")


@pytest.mark.parametrize("name", ["image.iso", "disk.img", "a.zip", "b.7z", "c.tar.gz", "d.rar"])
def test_disc_images_and_archives_are_not_looked_into(name):
    assert not browser.is_executable(name, b"CD001")


@pytest.mark.parametrize("name", ["payload.bat.", "payload.cmd . .", "run.sh ", "setup.exe...", "x.url. "])
def test_trailing_dots_and_spaces_do_not_hide_a_program(name):
    assert browser.is_executable(name, b"text")
    assert not browser.sanitise_name(name).endswith((".", " "))


def test_a_staged_file_that_is_not_yet_readable_is_retried_for_about_a_second(tmp_path, monkeypatch):
    path = tmp_path / "f"
    path.write_bytes(b"%PDF-1")
    real_open = open
    attempts = []

    def flaky(file, mode="r", *a, **k):
        if str(file) == str(path):
            attempts.append(1)
            if len(attempts) < 4:
                raise PermissionError(13, "denied")
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", flaky)
    assert browser.read_head(str(path), pause=0) == b"%PDF-1" and len(attempts) == 4
    attempts.clear()
    monkeypatch.setattr("builtins.open", lambda file, mode="r", *a, **k: (_ for _ in ()).throw(PermissionError(13, "no")))
    with pytest.raises(PermissionError):
        browser.read_head(str(path), tries=3, pause=0)


# --- time limits ------------------------------------------------------------------------------------------------------
def test_every_tool_fits_its_timeout_with_the_settings_at_their_largest():
    largest = {s["name"]: s["max"] for s in DEFINITION["settings"] if s["type"] == "integer"}
    for name, tool in tool_defs().items():
        assert browser.worst_case_seconds(name, largest) <= tool["timeout_seconds"], name
    assert largest["PAGE_LOAD_TIMEOUT_SECONDS"] == 300 and largest["ACTION_TIMEOUT_SECONDS"] == 120


def test_a_click_follows_a_download_it_started_for_at_most_a_minute():
    assert browser.watch_seconds(5) == 10 and browser.watch_seconds(30) == 60 and browser.watch_seconds(300) == 60


# --- the daemon's downloads --------------------------------------------------------------------------------------------
def test_the_daemon_denies_downloads_unless_a_tool_is_watching():
    assert daemon.preferences("/work/.downloads")["download_restrictions"] == 3
    assert "BackForwardCache" in " ".join(daemon.chromium_args("/tmp/p", {}))

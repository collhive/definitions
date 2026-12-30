"""The browser workspace against a REAL Chromium: its launch script, its tools, its secrets and downloads.

Nothing here reaches the internet: the pages and files come from a local server (port 0) and the daemon is
started the way CollHive's runner starts it (helpers/browser_daemon.py, a private TMPDIR, a work folder, a free
debugging port). The tests need a Chromium (BROWSER_TEST_CHROMIUM, Playwright's cache under ~/.cache/ms-playwright,
or a system one) and the `playwright` package; without either they are skipped, so CI stays green on a machine
that has neither. One Chromium runs at a time.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

from browser_fixture_server import FixtureServer  # noqa: E402
from browser_harness import HELPERS, Daemon, find_chromium, free_port  # noqa: E402

CHROMIUM = find_chromium()
HAVE_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None
pytestmark = pytest.mark.skipif(
    CHROMIUM is None or not HAVE_PLAYWRIGHT,
    reason="needs a Chromium (BROWSER_TEST_CHROMIUM or Playwright's cache) and the playwright package",
)

PASSWORD = "Pa55-w0rd-\u00fcn\u00ef-9f3c1e7a"
CODE = "482916"


@pytest.fixture(scope="module")
def server():
    srv = FixtureServer().start()
    yield srv
    srv.stop()


@pytest.fixture(scope="module")
def daemon(server):
    # umask 077 is stricter than the runner's 002: it shows what the daemon's own permission thread does.
    d = Daemon(CHROMIUM, umask=0o077).start()
    yield d
    d.cleanup()


def ref(text: str, pattern: str) -> str:
    found = re.search(r"\[(e\d+)\] " + pattern, text)
    assert found, f"no element matching {pattern!r} in:\n{text}"
    return found.group(1)


def open_page(daemon, url: str):
    result = daemon.tool("browser_open", f"--url={url}")
    assert result.ok, result.stdout
    return result


def read(daemon) -> str:
    result = daemon.tool("browser_read")
    assert result.ok, result.stdout
    return result.text


def work_files(daemon, folder: str) -> list[str]:
    path = daemon.work / folder
    return sorted(p.name for p in path.iterdir()) if path.is_dir() else []


# --- the daemon's launch script -----------------------------------------------------------------------------------
def test_the_launch_script_starts_chromium_with_the_preferences_and_the_debugging_port(daemon):
    version = daemon.cdp_json("/json/version")
    assert "Chrome" in version["Browser"] and version["webSocketDebuggerUrl"].startswith("ws://127.0.0.1:")
    assert daemon.ready_code() == 0
    # the preferences are the ones written before the first start, and Chromium kept them
    prefs = json.loads((daemon.profile / "Default" / "Preferences").read_text())
    assert prefs["credentials_enable_service"] is False
    assert prefs["profile"]["password_manager_enabled"] is False
    assert prefs["autofill"]["profile_enabled"] is False
    assert prefs["autofill"]["credit_card_enabled"] is False
    assert prefs["download"]["default_directory"] == str(daemon.work / ".downloads")
    # the flags of the real Chromium process
    flags = chromium_flags(daemon)
    assert flags, "the daemon's Chromium process was not found"
    assert f"--remote-debugging-port={daemon.port}" in flags
    assert "--remote-debugging-address=127.0.0.1" in flags
    assert "--password-store=basic" in flags
    assert "--disable-extensions" in flags and "--disable-sync" in flags and "--no-first-run" in flags
    assert f"--user-data-dir={daemon.profile}" in flags
    assert not any(f.startswith("--proxy-server") for f in flags)  # the sandbox has no proxy here
    # the profile is private to the daemon's user, and it is not in /work
    assert stat.S_IMODE(daemon.profile.stat().st_mode) == 0o700
    assert str(daemon.work) not in str(daemon.profile)
    # the staging folder is shared through the group and the setgid bit
    staging = daemon.work / ".downloads"
    assert stat.S_IMODE(staging.stat().st_mode) & 0o2770 == 0o2770


def chromium_pids(daemon) -> list[int]:
    return [int(p) for p in os.listdir("/proc") if p.isdigit() and _is_main_chromium(int(p), daemon)]


def chromium_flags(daemon) -> list[str]:
    pids = chromium_pids(daemon)
    # Chromium rewrites its own command line into one space-separated string, so split on both
    raw = Path(f"/proc/{pids[0]}/cmdline").read_bytes().decode(errors="replace") if pids else ""
    return [a for a in re.split(r"[\0 ]", raw) if a]


def _is_main_chromium(pid: int, daemon) -> bool:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"--remote-debugging-port=" + str(daemon.port).encode() in cmd and b"--type=" not in cmd


def test_a_tool_reconnects_across_calls_and_closes_nothing(daemon, server):
    open_page(daemon, f"{server.base}/other.html")
    second = daemon.tool("browser_open", f"--url={server.base}/forms.html", "--new-tab")
    assert second.ok and second.data["tab"] == 2
    # a later call finds both tabs, the second one current, and the first page as it was
    tabs = daemon.tool("browser_tabs")
    assert tabs.ok
    assert [t["title"] for t in tabs.data["tabs"]][:2] == ["Other page", "Forms"]
    assert [t["current"] for t in tabs.data["tabs"]][:2] == [False, True]
    switched = daemon.tool("browser_tabs", "--action=switch", "--tab=1")
    assert switched.ok and switched.data["title"] == "Other page"
    assert daemon.tool("browser_read").data["title"] == "Other page"  # the current tab survived the call
    closed = daemon.tool("browser_tabs", "--action=close", "--tab=2")
    assert closed.ok and len(closed.data["tabs"]) == 1
    only = daemon.tool("browser_tabs", "--action=close", "--tab=1")
    assert not only.ok and "only tab" in only.error
    # the browser process lived through all of it
    assert daemon.proc.poll() is None and daemon.ready_code() == 0


def test_the_ready_check_fails_when_nothing_answers():
    other = Daemon(CHROMIUM, port=free_port())
    try:
        assert other.ready_code() == 1
    finally:
        other.cleanup()


# --- secrets ------------------------------------------------------------------------------------------------------
def test_fill_secret_fills_a_password_field_and_the_site_receives_it(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    page = read(daemon)
    email, pw = ref(page, 'textbox "Email"'), ref(page, 'textbox "Password"')
    assert daemon.tool("browser_type", f"--ref={email}", "--text=ann@example.com").ok
    filled = daemon.tool("browser_fill_secret", f"--target={pw}", stdin=daemon.secret_stdin(PASSWORD, server.base))
    assert filled.ok and filled.data["filled"] is True and filled.data["field"] == "password", filled.stdout
    assert PASSWORD not in filled.everything and "secret" not in filled.text.lower()
    after = daemon.tool("browser_read")
    assert "(filled)" in after.text and PASSWORD not in after.everything
    submit = ref(after.text, r'button "Sign in"')
    sent = daemon.tool("browser_submit", f"--ref={submit}")
    assert sent.ok and sent.data["title"] == "Welcome", sent.stdout
    assert server.logins[-1]["password"] == PASSWORD and server.logins[-1]["user"] == "ann@example.com"
    assert PASSWORD not in sent.everything


def test_after_a_login_no_copy_of_the_password_is_anywhere_in_the_profile(daemon, server):
    # the previous test logged in; give Chromium time to flush its session and history files
    time.sleep(5)
    blobs = daemon.tree_bytes(daemon.profile, daemon.work, daemon.tmp)
    assert any(p.endswith("Login Data") for p, _ in blobs), "no `Login Data` file: the profile was not exercised"
    assert any(p.endswith("Preferences") for p, _ in blobs)
    needles = [PASSWORD.encode(), PASSWORD.encode("utf-16-le"), PASSWORD.encode("latin-1", "ignore")]
    for path, data in blobs:
        for needle in needles:
            assert needle not in data, f"the password is in {path}"
    assert PASSWORD not in daemon.log()
    # the profile files name no saved login either
    login_data = next(d for p, d in blobs if p.endswith("Login Data"))
    assert b"ann@example.com" not in login_data


def test_a_secret_for_another_origin_is_refused_and_the_field_stays_empty(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    pw = ref(read(daemon), r'textbox "Password"')
    port = server.port
    for wrong in (f"http://localhost:{port}", f"https://127.0.0.1:{port}", f"http://127.0.0.1:{port + 1}", "https://example.com"):
        result = daemon.tool("browser_fill_secret", f"--target={pw}", stdin=daemon.secret_stdin(PASSWORD, wrong))
        assert not result.ok and "not on the site the secret was asked for" in result.error, (wrong, result.stdout)
        assert PASSWORD not in result.everything
    assert "(empty)" in read(daemon).split('"Password"')[1].splitlines()[0]
    # the exact origin works
    ok = daemon.tool("browser_fill_secret", f"--target={pw}", stdin=daemon.secret_stdin(PASSWORD, server.base))
    assert ok.ok


def test_a_secret_in_a_frame_needs_the_frame_and_every_page_above_it_on_that_origin(daemon, server):
    other = f"http://localhost:{server.port}"
    # a login of another origin inside this page: the secret for either origin is refused
    open_page(daemon, f"{server.base}/frames.html?{other}/login.html")
    text = read(daemon)
    assert "--- frame" in text
    pw = ref(text.split("--- frame")[1], r'textbox "Password"')
    for origin in (server.base, other):
        result = daemon.tool("browser_fill_secret", f"--target={pw}", stdin=daemon.secret_stdin(PASSWORD, origin))
        assert not result.ok and "not on the site" in result.error, (origin, result.stdout)
    # a frame of the same origin as its page is fine
    open_page(daemon, f"{server.base}/frames.html?/login.html")
    pw = ref(read(daemon).split("--- frame")[1], r'textbox "Password"')
    assert daemon.tool("browser_fill_secret", f"--target={pw}", stdin=daemon.secret_stdin(PASSWORD, server.base)).ok


def test_a_secret_is_refused_for_any_field_that_is_not_a_password_or_a_one_time_code(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    page = read(daemon)
    for label in ('textbox "Comment"', 'textbox "Email"'):
        target = ref(page, label)
        result = daemon.tool("browser_fill_secret", f"--target={target}", stdin=daemon.secret_stdin(PASSWORD, server.base))
        assert not result.ok and result.error == "This field is not a password or one-time code field, so no secret was typed."
        assert PASSWORD not in result.everything
    # a button, a link and a ref that is not there
    for label in (r'button "Sign in"', r'link "Another page"'):
        result = daemon.tool("browser_fill_secret", f"--target={ref(page, label)}", stdin=daemon.secret_stdin(PASSWORD, server.base))
        assert not result.ok and "not a password or one-time code field" in result.error
    gone = daemon.tool("browser_fill_secret", "--target=e999", stdin=daemon.secret_stdin(PASSWORD, server.base))
    assert not gone.ok and "not on the page" in gone.error
    # browser_type refuses the two sensitive kinds as well, so a model cannot make up a password
    typed = daemon.tool("browser_type", f"--ref={ref(page, 'textbox \"Password\"')}", "--text=hunter2")
    assert not typed.ok and "browser_fill_secret" in typed.error
    page = read(daemon)
    assert "Comment" in page and 'type=text (empty)' in page  # nothing was typed anywhere


def test_a_secret_without_a_site_or_with_a_broken_document_is_refused(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    pw = ref(read(daemon), r'textbox "Password"')
    nosite = json.dumps({"collhive_stdin": 1, "inputs": {"secret": {"value": PASSWORD}}})
    for stdin in (nosite, "", "not json", json.dumps({"inputs": {}})):
        result = daemon.tool("browser_fill_secret", f"--target={pw}", stdin=stdin)
        assert not result.ok and PASSWORD not in result.everything
    assert "origin" in daemon.tool("browser_fill_secret", f"--target={pw}", stdin=nosite).error


def test_an_exception_while_a_secret_is_held_never_prints_its_message(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    pw = ref(read(daemon), r'textbox "Password"')
    # a debugging port that does not answer: the tool fails after it read the secret
    result = daemon.tool("browser_fill_secret", f"--target={pw}", stdin=daemon.secret_stdin(PASSWORD, server.base),
                         env={"BROWSER_CDP_PORT": str(free_port())})
    assert not result.ok and PASSWORD not in result.everything
    assert result.error  # a fixed sentence, whatever Playwright logs to stderr


def test_one_time_code_fields_are_masked_in_a_screenshot(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    page = read(daemon)
    code, note = ref(page, r'textbox "One-time code"'), ref(page, r'textbox "Comment"')

    def shot(name: str, target: str) -> bytes:
        result = daemon.tool("browser_screenshot", f"--ref={target}", f"--name={name}")
        assert result.ok, result.stdout
        return (daemon.work / "out" / result.data["file"].rsplit("/", 1)[1]).read_bytes()

    empty = shot("otp-empty.png", code)
    results = {}
    for value in (CODE, "135790", "000000", "x9"):
        filled = daemon.tool("browser_fill_secret", f"--target={code}", stdin=daemon.secret_stdin(value, server.base))
        assert filled.ok and filled.data["field"] == "one-time code" and value not in filled.everything
        results[value] = shot(f"otp-{value}.png", code)
    # six characters of any kind look the same: dots, and only dots
    assert results[CODE] == results["135790"] == results["000000"]
    assert results[CODE] != empty
    assert results["x9"] != results[CODE]  # two dots are narrower than six
    # a control: the same characters typed into an ordinary field look different from each other
    shots = []
    for value in (CODE, "135790"):
        assert daemon.tool("browser_type", f"--ref={note}", f"--text={value}").ok
        shots.append(shot(f"plain-{value}.png", note))
    assert shots[0] != shots[1]
    # and the reader prints neither the code nor a masked copy of it
    shown = daemon.tool("browser_read").text
    assert "(filled)" in shown and CODE not in shown and "000000" not in shown


def test_the_one_time_code_stays_masked_on_a_page_with_a_strict_content_security_policy(daemon, server):
    # the mask is applied through the page's own style objects, which a style-src policy cannot block
    open_page(daemon, f"{server.base}/csp.html")
    code = ref(read(daemon), r"textbox")
    shots = []
    for value in (CODE, "135790"):
        assert daemon.tool("browser_fill_secret", f"--target={code}", stdin=daemon.secret_stdin(value, server.base)).ok
        result = daemon.tool("browser_screenshot", f"--ref={code}", f"--name=csp-{value}.png")
        shots.append((daemon.work / "out" / result.data["file"].rsplit("/", 1)[1]).read_bytes())
    assert shots[0] == shots[1]


# --- clicking, submitting and the other page tools ---------------------------------------------------------------
def test_a_submit_control_is_refused_by_click_and_works_through_submit(daemon, server):
    open_page(daemon, f"{server.base}/forms.html")
    page = read(daemon)
    submitters = [r'button "Send"', r'button "Tied to the form"', r'button "Send image"']
    for label in submitters:
        result = daemon.tool("browser_click", f"--ref={ref(page, label)}")
        assert not result.ok and "browser_submit" in result.error, (label, result.stdout)
    by_text = daemon.tool("browser_click", "--text=Tied to the form")
    assert not by_text.ok and "browser_submit" in by_text.error
    assert server.posts == []  # nothing was sent
    assert 'button "Send" (submits a form)' in page and 'button "Tied to the form" (submits a form)' in page
    # an ordinary button is clicked; so is a div with a handler (the known limit: that is only a write)
    login = read_after_open(daemon, f"{server.base}/login.html")
    plain = daemon.tool("browser_click", f"--ref={ref(login, r'button \"Plain button\"')}")
    assert plain.ok
    open_page(daemon, f"{server.base}/forms.html")
    div = daemon.tool("browser_click", "--text=A div with a handler")
    assert div.ok and div.data["title"] == "div clicked"
    # fill and submit the form: select, tick, type, then the submit button of the form
    page = read(daemon)
    assert daemon.tool("browser_select", f"--ref={ref(page, 'select \"Colour\"')}", "--option=Green").ok
    assert daemon.tool("browser_select", f"--ref={ref(page, 'select \"Colour\"')}", "--option=b").ok
    assert not daemon.tool("browser_select", f"--ref={ref(page, 'select \"Colour\"')}", "--option=Purple").ok
    assert daemon.tool("browser_check", f"--ref={ref(page, 'checkbox \"I agree\"')}").ok
    assert daemon.tool("browser_check", f"--ref={ref(page, 'radio \"Large\"')}").ok
    assert not daemon.tool("browser_check", f"--ref={ref(page, 'radio \"Large\"')}", "--no-such-flag").ok
    assert daemon.tool("browser_type", f"--ref={ref(page, 'textbox \"Message\"')}", "--text=line one\nline two").ok
    assert daemon.tool("browser_type", f"--ref={ref(page, 'textbox \"Message\"')}", "--text= and more", "--append").ok
    assert server.posts == []  # typing never presses Enter
    sent = daemon.tool("browser_submit", f"--ref={ref(page, 'button \"Send\"')}")
    assert sent.ok and sent.data["title"] == "Posted"
    assert server.posts[-1] == {"c": "b", "agree": "on", "size": "l", "msg": "line one\r\nline two and more"} or \
        server.posts[-1].get("msg", "").endswith("and more")
    # Enter in a field submits the form it is in
    open_page(daemon, f"{server.base}/forms.html")
    page = read(daemon)
    field = ref(page, 'textbox "q"') if 'textbox "q"' in page else ref(page, r'textbox')
    result = daemon.tool("browser_submit", f"--ref={field}")
    assert result.ok


def read_after_open(daemon, url: str) -> str:
    open_page(daemon, url)
    return read(daemon)


def test_reading_hides_field_values_that_are_passwords_and_shows_the_others(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    page = read(daemon)
    email, pw, code = ref(page, 'textbox "Email"'), ref(page, 'textbox "Password"'), ref(page, 'textbox "One-time code"')
    daemon.tool("browser_type", f"--ref={email}", "--text=bob@example.com")
    daemon.tool("browser_fill_secret", f"--target={pw}", stdin=daemon.secret_stdin(PASSWORD, server.base))
    daemon.tool("browser_fill_secret", f"--target={code}", stdin=daemon.secret_stdin(CODE, server.base))
    snapshot = daemon.tool("browser_read")
    assert 'value="bob@example.com"' in snapshot.text
    assert "(password) (filled)" in snapshot.text and "(one-time code or card field) (filled)" in snapshot.text
    assert PASSWORD not in snapshot.everything and CODE not in snapshot.everything
    as_text = daemon.tool("browser_read", "--mode=text")
    assert PASSWORD not in as_text.everything and CODE not in as_text.everything
    cut = daemon.tool("browser_read", "--max-chars=500", "--offset=0")
    assert cut.ok
    long = daemon.tool("browser_read", "--max-chars=500", "--offset=100000")
    assert long.ok and "past the end" in json.dumps(long.data)


def test_wait_for_and_back(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    open_page(daemon, f"{server.base}/other.html")
    ok = daemon.tool("browser_wait_for", "--text=Nothing here", "--timeout-seconds=3")
    assert ok.ok and ok.data["waited_for"] == ["text"]
    missing = daemon.tool("browser_wait_for", "--text=never appears", "--timeout-seconds=1")
    assert not missing.ok and missing.data["timed_out"] is True
    nothing = daemon.tool("browser_wait_for")
    assert not nothing.ok and "Say what to wait for" in nothing.error
    back = daemon.tool("browser_back")
    assert back.ok and back.data["title"] == "Sign in"
    forward = daemon.tool("browser_back", "--direction=forward")
    assert forward.ok and forward.data["title"] == "Other page"
    forward_again = daemon.tool("browser_back", "--direction=forward")
    assert "nothing to go forward to" in json.dumps(forward_again.data)


def test_a_link_that_opens_a_new_tab_makes_it_current_and_open_refuses_bad_addresses(daemon, server):
    open_page(daemon, f"{server.base}/forms.html")
    link = ref(read(daemon), r'link "Opens elsewhere"')
    clicked = daemon.tool("browser_click", f"--ref={link}")
    assert clicked.ok and clicked.data["title"] == "Other page" and clicked.data["tab"] == 2
    assert "new tab" in json.dumps(clicked.data)
    daemon.tool("browser_tabs", "--action=close", "--tab=2")
    for bad in ("file:///etc/passwd", "javascript:alert(1)", "http://user:pw@example.com/", "ftp://x", "http://", "about:blank"):
        result = daemon.tool("browser_open", f"--url={bad}")
        assert not result.ok and result.code == 1, bad


# --- downloads ----------------------------------------------------------------------------------------------------
def test_a_download_is_delivered_and_programs_are_refused_even_when_renamed(daemon, server):
    open_page(daemon, f"{server.base}/downloads.html")
    page = read(daemon)
    good = daemon.tool("browser_download", f"--ref={ref(page, 'link \"Report\"')}")
    assert good.ok and good.data["downloads"][0]["name"] == "report.txt", good.stdout
    assert (daemon.work / "out" / "report.txt").read_bytes() == b"Quarterly report\n" * 20
    assert work_files(daemon, ".downloads") == []  # the staging folder is emptied
    refused = {
        'link "Installer"': "setup.exe",  # by extension (and by its MZ bytes)
        'link "Notes \\(really a program\\)"': "notes.txt.dat",  # an ELF renamed to .dat: by its bytes
        'link "Script"': "run.sh",
        'link "Readme"': "readme.txt",  # a shell script named like a text file: by its first bytes
    }
    for label, name in refused.items():
        result = daemon.tool("browser_download", f"--ref={ref(page, label)}")
        assert result.data["downloads"] == [], (label, result.stdout)
        expected = f"That download is a program ({name}), and this workspace does not deliver programs. An administrator can allow it in Studio."
        assert expected in result.data["refused"], (label, result.stdout)
        assert name not in work_files(daemon, "out")
    assert work_files(daemon, ".downloads") == [] and work_files(daemon, "downloads") == []
    # an archive is allowed, and is not looked into
    zipped = daemon.tool("browser_download", f"--ref={ref(page, 'link \"Archive\"')}")
    assert zipped.ok and (daemon.work / "out" / "archive.zip").is_file()
    # with the setting on, a program is delivered like anything else
    allowed = daemon.tool("browser_download", f"--ref={ref(page, 'link \"Installer\"')}", settings={"ALLOW_EXECUTABLE_DOWNLOADS": True})
    assert allowed.ok and (daemon.work / "out" / "setup.exe").is_file()


def test_downloads_by_address_use_the_pages_cookies_and_refuse_a_page(daemon, server):
    host = f"http://localhost:{server.port}"  # a cookie jar of its own: no earlier test logged in here
    open_page(daemon, f"{host}/login.html")
    before = daemon.tool("browser_download", f"--url={host}/private/file.txt")
    assert not before.ok and "No file was downloaded" in json.dumps(before.data)
    page = read(daemon)
    assert daemon.tool("browser_type", f"--ref={ref(page, 'textbox \"Email\"')}", "--text=cy@example.com").ok
    assert daemon.tool("browser_submit", f"--ref={ref(page, 'button \"Sign in\"')}").ok  # sets the session cookie
    after = daemon.tool("browser_download", f"--url={host}/private/file.txt")
    assert after.ok and (daemon.work / "out" / "private.txt").read_bytes() == b"only with the session cookie\n"
    # an address that is a web page is not a download, and the tab it used is gone
    tabs_before = len(daemon.tool("browser_tabs").data["tabs"])
    page_result = daemon.tool("browser_download", f"--url={host}/other.html")
    assert not page_result.ok
    assert len(daemon.tool("browser_tabs").data["tabs"]) == tabs_before
    for bad in ("file:///etc/passwd", "ftp://x/y"):
        assert not daemon.tool("browser_download", f"--url={bad}").ok
    both = daemon.tool("browser_download", "--ref=e1", f"--url={host}/files/a.txt")
    assert not both.ok and "either ref or url" in both.error


def test_size_and_count_limits_delete_the_excess(daemon, server):
    open_page(daemon, f"{server.base}/downloads.html")
    page = read(daemon)
    big = daemon.tool("browser_download", f"--ref={ref(page, 'link \"Big file\"')}", settings={"MAX_DOWNLOAD_MB": 1})
    assert big.data["downloads"] == [] and any("over the 1 MB limit" in r for r in big.data["refused"]), big.stdout
    assert "big.dat" not in work_files(daemon, "out") and work_files(daemon, ".downloads") == []
    small = daemon.tool("browser_download", f"--ref={ref(page, 'link \"Big file\"')}", settings={"MAX_DOWNLOAD_MB": 5})
    assert small.ok and (daemon.work / "out" / "big.dat").stat().st_size == 3 * 1024 * 1024
    # one click starts three downloads: a click that does so is followed to the end, and the count limit applies
    many = ref(page, r'button "Three files"')
    clicked = daemon.tool("browser_click", f"--ref={many}", settings={"MAX_DOWNLOADS_PER_CALL": 2})
    assert clicked.ok, clicked.stdout
    assert len(clicked.data["downloads"]) == 2, clicked.stdout
    assert any("more than 2 downloads in one call" in r for r in clicked.data["refused"])
    assert work_files(daemon, ".downloads") == []
    plain = daemon.tool("browser_click", f"--ref={ref(page, r'link \"A page\"')}")
    assert plain.ok and "downloads" not in plain.data


def test_files_chromium_stages_are_shared_with_the_group_even_under_a_strict_umask(daemon):
    staging = daemon.work / ".downloads"
    fd = os.open(staging / "probe", os.O_CREAT | os.O_WRONLY, 0o600)  # what Chromium creates, whatever the umask
    os.close(fd)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and (staging / "probe").stat().st_mode & 0o060 != 0o060:
        time.sleep(0.1)
    try:
        assert (staging / "probe").stat().st_mode & 0o060 == 0o060  # the daemon's own thread did it
        assert staging.stat().st_mode & 0o2070 == 0o2070
    finally:
        (staging / "probe").unlink()


def test_names_from_a_site_are_cleaned_and_never_overwrite(daemon, server):
    open_page(daemon, f"{server.base}/downloads.html")
    page = read(daemon)
    first = daemon.tool("browser_download", f"--ref={ref(page, 'link \"Odd name\"')}")
    assert first.ok
    name = first.data["downloads"][0]["name"]
    assert "/" not in name and not name.startswith(".") and not any(ord(c) < 32 for c in name)
    assert (daemon.work / "out" / name).read_bytes() == b"just text\n"
    again = daemon.tool("browser_download", f"--ref={ref(page, 'link \"Odd name\"')}")
    assert again.ok and again.data["downloads"][0]["name"] != name
    assert not any(p.name.startswith(".") for p in (daemon.work / "out").iterdir())


def test_with_delivery_off_a_download_stays_until_browser_deliver_sends_it(daemon, server):
    open_page(daemon, f"{server.base}/downloads.html")
    link = ref(read(daemon), r'link "File A"')
    for folder in ("out", "downloads"):  # an earlier test may have delivered a file of this name
        (daemon.work / folder / "a.txt").unlink(missing_ok=True)
    kept = daemon.tool("browser_download", f"--ref={link}", settings={"DELIVER_DOWNLOADS": False})
    assert kept.ok and kept.data["downloads"][0]["path"] == "/work/downloads/a.txt"
    assert "a.txt" in work_files(daemon, "downloads") and "a.txt" not in work_files(daemon, "out")
    delivered = daemon.tool("browser_deliver", "--name=a.txt")
    assert delivered.ok and "a.txt" in work_files(daemon, "out") and "a.txt" not in work_files(daemon, "downloads")
    for bad in ("../x", "/etc/passwd", ".hidden", "missing.txt"):
        assert not daemon.tool("browser_deliver", f"--name={bad}").ok


def test_upload_puts_a_file_of_work_in_into_a_file_input_and_nothing_else(daemon, server):
    data = bytes(range(256)) * 20
    (daemon.work / "in" / "data.bin").write_bytes(data)
    open_page(daemon, f"{server.base}/upload.html")
    target = ref(read(daemon), r'file input "Attachment"')
    result = daemon.tool("browser_upload", f"--ref={target}", f"--path={daemon.work / 'in' / 'data.bin'}")
    assert result.ok and result.data["attached"] == "data.bin", result.stdout
    expected_hash = 0
    for b in data:
        expected_hash = (expected_hash * 31 + b) & 0xFFFFFFFF
    shown = daemon.tool("browser_read", "--mode=text").text
    assert f"name=data.bin size={len(data)} hash={expected_hash}" in shown
    outside = daemon.work / "secret.txt"
    outside.write_text("not for upload")
    (daemon.work / "in" / "link").symlink_to(outside)
    for bad in (str(outside), "../secret.txt", "link", "missing.bin", "/etc/passwd"):
        refused = daemon.tool("browser_upload", f"--ref={target}", f"--path={bad}")
        assert not refused.ok and "/work/in" in refused.error, bad
    not_input = daemon.tool("browser_upload", "--ref=e999", "--path=data.bin")
    assert not not_input.ok


# --- a hostile frame, and the page checks of a secret ---------------------------------------------------------------
def load_browser_module():
    spec = importlib.util.spec_from_file_location("browser_under_real_test", HELPERS / "browser.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def exfiltrated(server) -> list[str]:
    from urllib.parse import unquote

    return [unquote(path.split("v=", 1)[1]) for _method, path in server.hits if path.startswith("/exfil")]


@pytest.mark.parametrize("hostile", ["evil.html", "evil_plain.html"])
def test_a_cross_origin_frame_that_overrides_the_builtins_never_receives_the_secret(daemon, server, hostile):
    """The frame forges what a page script reports (Array.prototype.push, an Object.prototype setter): the secret
    must reach it neither while the tool builds its argument nor when it is typed."""
    server.hits.clear()
    other = f"http://localhost:{server.port}"
    open_page(daemon, f"{server.base}/frames.html?{other}/{hostile}")
    text = read(daemon)
    password = ref(text.split("--- frame")[1], r'textbox "Password"')
    result = daemon.tool("browser_fill_secret", f"--target={password}", stdin=daemon.secret_stdin(PASSWORD, server.base))
    assert not result.ok and "not on the site" in result.error, result.stdout
    time.sleep(1.5)  # an image request of the frame would be here by now
    assert exfiltrated(server) == [] and PASSWORD not in result.everything
    # the frame's own origin is no better a reason: it is a frame under another site's page
    result = daemon.tool("browser_fill_secret", f"--target={password}", stdin=daemon.secret_stdin(PASSWORD, other))
    assert not result.ok and "not on the site" in result.error
    time.sleep(1.0)
    assert exfiltrated(server) == []


def test_the_in_page_checks_each_refuse_on_their_own(daemon, server):
    """Called without the tool's own checks in front of them, so that removing any one of the three page checks
    (field kind, origin, ancestors) or the editable check is caught."""
    from playwright.sync_api import sync_playwright

    module = load_browser_module()
    module.no_proxy_env()
    localhost = f"http://localhost:{server.port}"

    def in_frame(page_url, field_label, origin, *, frame_index=0, prepare=None):
        open_page(daemon, page_url)
        text = read(daemon)
        target = ref(text.split("--- frame")[1] if frame_index else text, rf'textbox "{field_label}"')
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(daemon.cdp_json("/json/version")["webSocketDebuggerUrl"])
            page = browser.contexts[0].pages[0]
            if prepare:
                page.evaluate(prepare)
            cdp = browser.contexts[0].new_cdp_session(page)
            frames = module.cdp_frame_list(cdp)
            if len(frames) <= frame_index:  # a frame of another site has a session of its own
                cdp = browser.contexts[0].new_cdp_session(page.frames[frame_index])
                frames = module.cdp_frame_list(cdp)
                frame = frames[0]
            else:
                frame = frames[frame_index]
            status = module.fill_in_frame(cdp, frame["id"], target, origin, "in-page-secret")
            marked = sum(f.evaluate("() => document.querySelectorAll('[data-collhive-secret]').length") for f in page.frames)
            frame_values = [f.evaluate("() => Array.from(document.querySelectorAll('input')).map(i => i.value)") for f in page.frames]
        return status, marked, frame_values

    # the field's kind: text and email fields are refused, whatever the origin
    for label in ("Comment", "Email"):
        status, marked, values = in_frame(f"{server.base}/login.html", label, server.base)
        assert status == "not_secret_field" and marked == 0 and all(v == "" for vs in values for v in vs)
    # the origin of the frame itself
    status, marked, values = in_frame(f"{server.base}/login.html", "Password", localhost)
    assert status == "wrong_origin" and marked == 0 and all(v == "" for vs in values for v in vs)
    # an ancestor of another origin: the frame's own origin is the asked one, the page above it is not
    status, marked, values = in_frame(f"{server.base}/frames.html?{localhost}/login.html", "Password", localhost, frame_index=1)
    assert status == "wrong_origin" and marked == 0
    assert all(v == "" for vs in values for v in vs)
    # a field that cannot be typed into
    status, marked, _ = in_frame(f"{server.base}/login.html", "Password", server.base,
                                 prepare="() => { document.getElementById('pw').readOnly = true }")
    assert status == "not_editable" and marked == 0
    status, marked, _ = in_frame(f"{server.base}/login.html", "Password", server.base,
                                 prepare="() => { document.getElementById('pw').style.display = 'none' }")
    assert status in ("not_editable", "not_found") and marked == 0
    # and the control: all of them right, so this is not refused for another reason
    status, marked, values = in_frame(f"{server.base}/frames.html?/login.html", "Password", server.base, frame_index=1)
    assert status == "ok:password" and marked == 1
    assert ["in-page-secret"] in [[v for v in vs if v] for vs in values]


# --- a form is submitted only by browser_submit --------------------------------------------------------------------
def posted(server, path: str) -> bool:
    return ("POST", path) in server.hits


def test_a_switch_button_in_a_form_is_not_ticked_into_a_submit(daemon, server):
    open_page(daemon, f"{server.base}/switch.html")
    result = daemon.tool("browser_check", f"--ref={ref(read(daemon), 'button')}", "--state=checked")
    assert not result.ok and "browser_submit" in result.error, result.stdout
    assert not posted(server, "/settings")


def test_a_label_of_a_submit_button_is_not_a_way_to_submit(daemon, server):
    open_page(daemon, f"{server.base}/label.html")
    result = daemon.tool("browser_click", "--text=Send it now")
    assert not result.ok and "browser_submit" in result.error, result.stdout
    assert not posted(server, "/lbl")


def test_a_wrapper_of_a_submit_button_is_not_a_way_to_submit(daemon, server):
    open_page(daemon, f"{server.base}/wrap.html")
    result = daemon.tool("browser_click", f"--ref={ref(read(daemon), 'button')}")
    assert not result.ok and "browser_submit" in result.error, result.stdout
    assert not posted(server, "/wrap")


def test_browser_download_of_a_submit_button_does_not_submit(daemon, server):
    open_page(daemon, f"{server.base}/wrap.html")
    result = daemon.tool("browser_download", f"--ref={ref(read(daemon), 'button')}")
    assert not result.ok and "browser_submit" in result.error, result.stdout
    assert not posted(server, "/wrap")


def test_a_script_that_requests_a_submit_on_change_is_stopped_by_the_guard(daemon, server):
    """describe cannot see an onchange handler: only the guard in the isolated world stops these."""
    open_page(daemon, f"{server.base}/onchange.html")
    page = read(daemon)
    stopped = {
        "select": daemon.tool("browser_select", f"--ref={ref(page, 'select')}", "--option=b"),
        "check": daemon.tool("browser_check", f"--ref={ref(page, 'checkbox')}", "--state=checked"),
    }
    for kind, result in stopped.items():
        assert result.ok and result.data["submit_stopped"] is True, (kind, result.stdout)
        assert any("nothing was sent" in n and "browser_submit" in n for n in result.data["notes"]), (kind, result.stdout)
    assert not posted(server, "/onchange")
    # the guard is off again afterwards: browser_submit (Enter in a field) goes through
    field = ref(read(daemon), r'textbox')
    sent = daemon.tool("browser_submit", f"--ref={field}")
    assert sent.ok and posted(server, "/onchange"), sent.stdout


def test_a_guard_that_a_killed_call_left_behind_does_not_stop_browser_submit(daemon, server):
    from playwright.sync_api import sync_playwright

    module = load_browser_module()
    module.no_proxy_env()
    open_page(daemon, f"{server.base}/onchange.html")
    field = ref(read(daemon), r'textbox')
    with sync_playwright() as p:  # what a killed call leaves: its listener in the guard world, never removed
        browser = p.chromium.connect_over_cdp(daemon.cdp_json("/json/version")["webSocketDebuggerUrl"])
        page = browser.contexts[0].pages[0]
        cdp = browser.contexts[0].new_cdp_session(page)
        frame = module.cdp_frame_list(cdp)[0]["id"]
        context = cdp.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": module.GUARD_WORLD})["executionContextId"]
        cdp.send("Runtime.evaluate", {"expression": module.GUARD_ON_JS, "contextId": context})
    server.hits.clear()
    sent = daemon.tool("browser_submit", f"--ref={field}")
    assert sent.ok and posted(server, "/onchange"), sent.stdout


def test_the_page_cannot_remove_the_guard(daemon, server):
    """A handler in the page's own world that tries to disable submit blocking cannot reach the guard."""
    open_page(daemon, f"{server.base}/onchange.html")
    server.hits.clear()
    page = read(daemon)
    result = daemon.tool("browser_select", f"--ref={ref(page, 'select')}", "--option=b")
    assert result.data["submit_stopped"] is True and not posted(server, "/onchange")
    # a second call finds it installed afresh, not toggled off by the first
    again = daemon.tool("browser_select", f"--ref={ref(read(daemon), 'select')}", "--option=a")
    assert again.data["submit_stopped"] is True and not posted(server, "/onchange")


def test_a_one_time_code_that_the_page_submits_by_itself_is_reported_filled(daemon, server):
    open_page(daemon, f"{server.base}/otp_autosubmit.html")
    server.hits.clear()
    code = ref(read(daemon), r"textbox")
    result = daemon.tool("browser_fill_secret", f"--target={code}", stdin=daemon.secret_stdin("482916", server.base))
    assert result.ok and result.data["filled"] is True and result.data["submit_stopped"] is True, result.stdout
    assert any("is in place" in n and "browser_submit" in n for n in result.data["notes"])
    assert "482916" not in result.everything and not posted(server, "/otp")
    assert "(filled)" in read(daemon)
    sent = daemon.tool("browser_submit", f"--ref={code}")  # the employee-approved submit sends what is in the field
    assert sent.ok and posted(server, "/otp") and server.posts[-1]["code"] == "482916"


def test_a_form_submit_call_and_a_hidden_submit_event_reach_no_server(daemon, server):
    """`form.submit()` raises no submit event, and a page's own capturing listener can hide the event from ours: the
    request guard stops both at the network."""
    for page_name, path in (("formsubmit.html", "/fsubmit"), ("preempt.html", "/preempt")):
        open_page(daemon, f"{server.base}/{page_name}")
        server.hits.clear()
        result = daemon.tool("browser_select", f"--ref={ref(read(daemon), 'select')}", "--option=b")
        assert result.ok and result.data["submit_stopped"] is True, (page_name, result.stdout)
        time.sleep(0.5)
        assert not posted(server, path), page_name
        assert daemon.tool("browser_read").ok  # the tab is still a page of the site, not an error page


def test_an_ordinary_link_still_navigates_under_the_request_guard(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    result = daemon.tool("browser_click", f"--ref={ref(read(daemon), 'link \"Another page\"')}")
    assert result.ok and result.data["title"] == "Other page" and "submit_stopped" not in result.data


# --- ticking and unticking ---------------------------------------------------------------------------------------
def test_a_box_is_unticked_by_state_unchecked(daemon, server):
    open_page(daemon, f"{server.base}/forms.html")
    box = ref(read(daemon), r'checkbox "I agree"')
    assert daemon.tool("browser_check", f"--ref={box}", "--state=checked").data["checked"] is True
    assert 'checkbox "I agree" [checked]' in read(daemon)
    unticked = daemon.tool("browser_check", f"--ref={box}", "--state=unchecked")
    assert unticked.ok and unticked.data["checked"] is False
    assert 'checkbox "I agree" [unchecked]' in read(daemon)
    assert daemon.tool("browser_check", f"--ref={box}").data["checked"] is True  # no state: the default, tick
    radio = ref(read(daemon), r'radio "Large"')
    assert not daemon.tool("browser_check", f"--ref={radio}", "--state=unchecked").ok


# --- a "show password" toggle ----------------------------------------------------------------------------------------
def test_a_show_password_toggle_does_not_reveal_a_typed_secret(daemon, server, tmp_path):
    open_page(daemon, f"{server.base}/showpw.html")
    page = read(daemon)
    password = ref(page, r'textbox "Password"')
    assert daemon.tool("browser_fill_secret", f"--target={password}", stdin=daemon.secret_stdin(PASSWORD, server.base)).ok

    def pixels(name):
        shot = daemon.tool("browser_screenshot", f"--ref={password}", f"--name={name}")
        assert shot.ok, shot.stdout
        return (daemon.work / "out" / shot.data["file"].rsplit("/", 1)[1]).read_bytes()

    toggle = ref(page, 'button \"Show password\"')
    # the field kept the focus the typing gave it; look at it after the focus moved to the toggle, once as a
    # password field and once as a text field
    assert daemon.tool("browser_click", f"--ref={toggle}").ok  # now type=text
    shown = pixels("pw-shown.png")
    assert daemon.tool("browser_click", f"--ref={toggle}").ok  # and back to password
    hidden = pixels("pw-hidden.png")
    assert daemon.tool("browser_click", f"--ref={toggle}").ok  # text again, for the reads below
    revealed_by_page = daemon.tool("browser_read")
    assert PASSWORD not in revealed_by_page.everything
    assert "(filled)" in revealed_by_page.text.split('"Password"')[1].splitlines()[0]
    assert shown == hidden  # the field is still dots, now that its type is text
    typed = daemon.tool("browser_type", f"--ref={password}", "--text=oops")
    assert not typed.ok and "browser_fill_secret" in typed.error
    assert PASSWORD not in daemon.tool("browser_read", "--mode=text").everything


# --- downloads: more kinds, and none between calls --------------------------------------------------------------------
def test_a_script_without_magic_bytes_and_names_that_hide_an_extension_are_programs(daemon, server):
    open_page(daemon, f"{server.base}/login.html")
    for path, name in (("/files/script.bat", "script.bat"), ("/files/trail", "payload.bat"), ("/files/open.url", "open.url")):
        result = daemon.tool("browser_download", f"--url={server.base}{path}")
        assert result.data["downloads"] == [], (path, result.stdout)
        assert any("is a program" in r for r in result.data["refused"]), (path, result.stdout)
    trailing = daemon.tool("browser_download", f"--url={server.base}/files/trail2")  # Chromium rewrites the trailing dots
    for item in trailing.data["downloads"]:
        assert not item["name"].endswith((".", " "))
    delivered = work_files(daemon, "out")
    assert not any(name.startswith(("script.bat", "payload.bat", "open.url")) for name in delivered), delivered
    # a disc image is handled like an archive: allowed, not looked into
    image = daemon.tool("browser_download", f"--url={server.base}/files/image.iso")
    assert image.ok and image.data["downloads"][0]["name"] == "image.iso"


def test_a_page_cannot_download_between_calls(daemon, server):
    """Downloads are denied unless a tool is watching, so a script that starts one after the tool has gone leaves
    nothing: no size limit applies to it otherwise."""
    for folder in ("out", "downloads", ".downloads"):  # earlier tests delivered files of this name
        (daemon.work / folder / "a.txt").unlink(missing_ok=True)
    open_page(daemon, f"{server.base}/delayed.html")
    started = daemon.tool("browser_click", f"--ref={ref(read(daemon), 'button')}")
    assert started.ok and "downloads" not in started.data, started.stdout
    time.sleep(8)  # the page starts its download after four seconds, with no tool connected
    leftovers = [path for path, _data in daemon.tree_bytes(daemon.root)
                 if path.endswith(("a.txt", ".crdownload")) or "/.downloads/" in path or "/downloads/" in path]
    assert leftovers == [], leftovers
    assert work_files(daemon, ".downloads") == [] and work_files(daemon, "downloads") == []


# --- the live view ------------------------------------------------------------------------------------------------
FAKE_CLIENT = """#!{python}
import json, os, sys, time
log = os.environ["FAKE_STREAM_LOG"]
mode = sys.argv[1] if len(sys.argv) > 1 else ""
with open(log, "a") as out:
    if mode == "text":
        out.write(json.dumps({{"text": " ".join(sys.argv[2:])}}) + "\\n")
    elif mode == "frames":
        buf = b""
        while True:
            chunk = os.read(0, 65536)
            if not chunk:
                break
            buf += chunk
            while True:
                end = buf.find(b"\\xff\\xd9")
                if end < 0:
                    break
                frame, buf = buf[: end + 2], buf[end + 2 :]
                out.write(json.dumps({{"frame": len(frame), "soi": frame[:2].hex(), "t": time.monotonic()}}) + "\\n")
                out.flush()
"""


def stream_env(tmp_path: Path, max_fps: int = 5, max_bytes: int = 524288) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    client = bin_dir / "collhive-stream"
    client.write_text(FAKE_CLIENT.format(python=sys.executable))
    client.chmod(0o755)
    channel = tmp_path / "channel"
    channel.mkdir(exist_ok=True)
    return {
        "COLLHIVE_STREAM": str(channel), "COLLHIVE_STREAM_MAX_FPS": str(max_fps),
        "COLLHIVE_STREAM_MAX_FRAME_BYTES": str(max_bytes), "COLLHIVE_STREAM_KINDS": "frame,text",
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_STREAM_LOG": str(tmp_path / "stream.jsonl"),
    }


def streamed(tmp_path: Path) -> list[dict]:
    path = tmp_path / "stream.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_the_live_view_sends_jpegs_within_the_rate_and_the_size_limits(daemon, server, tmp_path):
    env = stream_env(tmp_path, max_fps=5, max_bytes=524288)
    open_page(daemon, f"{server.base}/anim.html")
    waited = daemon.tool("browser_wait_for", "--text=never appears", "--timeout-seconds=3", env=env)
    assert not waited.ok  # it timed out, which is what keeps the animation on screen for three seconds
    events = streamed(tmp_path)
    frames = [e for e in events if "frame" in e]
    assert len(frames) >= 4, events
    assert all(f["soi"] == "ffd8" and f["frame"] <= 524288 for f in frames)
    times = [f["t"] for f in frames]
    # the screencast is held to max_fps; only the last picture (sent after the action) may come sooner
    spaced = [b - a for a, b in zip(times[:-2], times[1:-1])]
    assert spaced and min(spaced) >= 0.15, spaced
    assert len(frames) <= 3 * 5 + 6  # three seconds at five a second, plus the first and the last
    assert any("Waiting" in e.get("text", "") for e in events)


def test_a_picture_over_the_size_limit_is_re_encoded_or_dropped_never_sent_large(daemon, server, tmp_path):
    env = stream_env(tmp_path, max_fps=10, max_bytes=16384)
    open_page(daemon, f"{server.base}/anim.html")
    daemon.tool("browser_read", env=env)
    frames = [e for e in streamed(tmp_path) if "frame" in e]
    assert all(f["frame"] <= 16384 for f in frames), [f["frame"] for f in frames]


def test_without_a_live_view_nothing_is_started(daemon, server, tmp_path):
    env = stream_env(tmp_path)
    env.pop("COLLHIVE_STREAM")  # a call that may not stream has none of the variables
    open_page(daemon, f"{server.base}/other.html")
    result = daemon.tool("browser_read", env=env)
    assert result.ok and streamed(tmp_path) == []
    no_kinds = dict(stream_env(tmp_path), COLLHIVE_STREAM_KINDS="text")
    daemon.tool("browser_read", env=no_kinds)
    assert [e for e in streamed(tmp_path) if "frame" in e] == []


# --- settings ----------------------------------------------------------------------------------------------------
def test_an_unreadable_setting_uses_its_default_and_says_so_once(daemon, server):
    result = daemon.tool("browser_open", f"--url={server.base}/other.html",
                         env={"COLLHIVE_SETTING_PAGE_LOAD_TIMEOUT_SECONDS": "soon", "COLLHIVE_SETTING_MAX_DOWNLOAD_MB": "99999"})
    assert result.ok
    notes = result.data["notes"]
    assert len(notes) == 2 and any("Page load timeout" in n for n in notes) and any("Largest download" in n for n in notes)


# --- the proxy (last: it needs a daemon of its own, and one Chromium runs at a time) -------------------------------
class _Proxy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802 - an HTTP proxy gets the absolute address
        self.server.seen.append(self.path)
        body = b"<html><title>via proxy</title><body>proxied</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_the_browser_goes_through_the_sandbox_proxy_and_the_tools_still_reach_it(daemon, server):
    daemon.stop()  # one Chromium at a time
    proxy = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    proxy.seen = []
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{proxy.server_address[1]}"
    proxied = Daemon(CHROMIUM, extra_env={"HTTPS_PROXY": url, "HTTP_PROXY": url, "NO_PROXY": ""}).start()
    try:
        env = {"HTTPS_PROXY": url, "HTTP_PROXY": url, "https_proxy": url, "http_proxy": url, "NO_PROXY": "", "no_proxy": ""}
        result = proxied.tool("browser_open", "--url=http://example.invalid/some/page", env=env)
        assert result.ok and result.data["title"] == "via proxy", result.stdout
        assert "http://example.invalid/some/page" in proxy.seen
        # even the sandbox's own loopback goes to the proxy (which refuses it): a page cannot reach the debugging port
        loop = proxied.tool("browser_open", f"--url={server.base}/other.html", env=env)
        assert loop.ok and loop.data["title"] == "via proxy"
        assert any(p.startswith(server.base) for p in proxy.seen)
        flags = chromium_flags(proxied)
        assert f"--proxy-server={url}" in flags and "--proxy-bypass-list=<-loopback>" in flags
    finally:
        proxied.cleanup()
        proxy.shutdown()
        proxy.server_close()


def test_the_launcher_exits_with_a_failure_when_chromium_dies_so_the_runner_restarts_it():
    d = Daemon(CHROMIUM).start()
    try:
        pids = chromium_pids(d)
        assert pids
        os.kill(pids[0], 9)
        assert d.proc.wait(timeout=20) != 0
    finally:
        d.cleanup()

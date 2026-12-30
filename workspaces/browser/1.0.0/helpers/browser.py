"""The tools of the browser workspace: one script, one tool per call.

CollHive runs `python3 /opt/collhive/definition/browser.py <tool> --name=value ...` for a declared tool,
as the sandbox user, never through a shell. The browser itself is the workspace's daemon
(`browser_daemon.py`: Debian's Chromium, headless, its debugging port on 127.0.0.1). Every call connects to
it with Playwright's `connect_over_cdp`, acts on the current tab, and disconnects without closing
anything, so tabs, cookies and logins last for the session.

What a call prints: ONE line of JSON (`ok`, the page's `url`, `origin`, `title`, `tab`, and whatever the tool
found), then, where it helps, a block of text for the model to read. A refusal is one sentence that says
what to do instead, printed the same way with `"ok": false`, and the exit code is 1.

Secrets: only `browser_fill_secret` takes one. It reads the value from stdin (CollHive's secret input
document), types it into a password or one-time-code field of a page whose origin equals the secret's
origin exactly, and never prints it: not in its result, a log or an error. Exceptions are not printed at
all while a secret is held; a fixed sentence is. See `fill_secret`.

Settings (definition settings, read from `COLLHIVE_SETTING_<NAME>`) bound the downloads and the waits;
a missing or unreadable value uses the default and the result says so once.
"""

import base64
import json
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

# --- where things are ---------------------------------------------------------------------------------
DEFAULT_PORT = 9222
WORK_DIR = "/work"
MAX_TABS = 4  # the daemon's process budget (it counts threads) holds about four tabs of distinct sites
UPLOAD_MAX_BYTES = 25 * 1024 * 1024  # a file reaches the page as base64 through the debugging protocol
SNAPSHOT_FRAME_CHARS = 400_000
DEFAULT_READ_CHARS = 12000
MIN_READ_CHARS, MAX_READ_CHARS = 500, 60000


def work_dir() -> str:
    return os.environ.get("BROWSER_WORK_DIR") or WORK_DIR


def cdp_port() -> int:
    try:
        value = int(os.environ.get("BROWSER_CDP_PORT") or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT
    return value if 1 <= value <= 65535 else DEFAULT_PORT


def path_in(name: str, *more: str) -> str:
    return os.path.join(work_dir(), name, *more)


STAGING = ".downloads"  # where Chromium saves (the daemon makes it, shared through /work's group)
DOWNLOADS = "downloads"  # checked files, when they are not delivered automatically
OUT = "out"  # CollHive delivers what is here after the call
INBOX = "in"  # the employee's attachments (`import_attachment`)
STATE = ".browser"


# --- errors -------------------------------------------------------------------------------------------
class Refusal(Exception):
    """A sentence for the model: what was refused and what to do instead."""


FIXED_FAILURE = "The browser could not do that ({kind}). Try browser_read to see the page, then try again."

# --- settings -----------------------------------------------------------------------------------------
# name -> (type, default, minimum, maximum, label); the same list as definition.yaml.
SETTINGS = {
    "ALLOW_EXECUTABLE_DOWNLOADS": ("bool", False, None, None, "Allow executable downloads"),
    "MAX_DOWNLOAD_MB": ("int", 50, 1, 2000, "Largest download (MB)"),
    "MAX_DOWNLOADS_PER_CALL": ("int", 10, 1, 100, "Most downloads per call"),
    "PAGE_LOAD_TIMEOUT_SECONDS": ("int", 30, 5, 300, "Page load timeout (seconds)"),
    "ACTION_TIMEOUT_SECONDS": ("int", 15, 1, 120, "Action timeout (seconds)"),
    "DELIVER_DOWNLOADS": ("bool", True, None, None, "Deliver downloads automatically"),
}


def read_settings(environ=None) -> tuple[dict, list[str]]:
    """The settings from `COLLHIVE_SETTING_<NAME>`: the default for a missing one (an older CollHive sets
    none); the default and one note for a value that does not parse or is out of its range."""
    environ = os.environ if environ is None else environ
    values, notes = {}, []
    for name, (kind, default, low, high, label) in SETTINGS.items():
        raw = environ.get(f"COLLHIVE_SETTING_{name}")
        values[name] = default
        if raw is None or not raw.strip():
            continue
        raw = raw.strip()
        value = None
        if kind == "bool" and raw.lower() in ("true", "false"):
            value = raw.lower() == "true"
        elif kind == "int" and re.fullmatch(r"[+-]?\d{1,12}", raw) and low <= int(raw) <= high:
            value = int(raw)
        if value is None:
            shown = "yes" if default is True else "no" if default is False else default
            notes.append(f"The setting «{label}» has a value that cannot be read, so its default ({shown}) is used.")
        else:
            values[name] = value
    return values, notes


# --- pure helpers -------------------------------------------------------------------------------------
EXECUTABLE_EXTENSIONS = frozenset(
    "exe msi msp msix appx dll com scr cpl bat cmd ps1 psm1 vbs vbe js jse wsf wsh hta lnk reg sh bash zsh "
    "run bin appimage deb rpm apk dmg pkg mpkg jar url msc chm application pif scf gadget workflow".split()
)
# `MZ` (Windows), ELF, Mach-O (both byte orders, 32 and 64 bits, and the universal binary) and `#!` scripts.
EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe",
                    b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"#!")
NAME_MAX = 120


def is_executable(name: str, head: bytes) -> bool:
    """A program by its extension or by its first bytes: renaming one does not get around either."""
    # Windows drops trailing dots and spaces from a name: `payload.bat.` is payload.bat there
    name = name.strip().rstrip(". ")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name.strip(".") else ""
    return ext in EXECUTABLE_EXTENSIONS or head.startswith(EXECUTABLE_MAGIC)


def sanitise_name(name: str, fallback: str = "download") -> str:
    """A file name from a site, made safe: no path separators, control characters or leading dots, at most
    NAME_MAX characters (the extension is kept)."""
    name = re.sub(r"[\x00-\x1f\x7f/\\]", "_", name or "")
    name = name.replace("\u202e", "_").strip().lstrip(".").strip().rstrip(". ")
    if len(name) > NAME_MAX:
        stem, dot, ext = name.rpartition(".")
        if dot and 0 < len(ext) <= 16 and stem:
            name = stem[: NAME_MAX - len(ext) - 1] + "." + ext
        else:
            name = name[:NAME_MAX]
    return name or fallback


def unique_name(folder: str, name: str) -> str:
    """*name*, or `stem (2).ext` and so on, so that nothing in *folder* is overwritten."""
    if not os.path.lexists(os.path.join(folder, name)):
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        stem, ext = name, ""
    n = 2
    while True:
        tail = f".{ext}" if ext else ""
        suffix = f" ({n})"
        candidate = stem[: max(1, NAME_MAX - len(suffix) - len(tail))] + suffix + tail
        if not os.path.lexists(os.path.join(folder, candidate)):
            return candidate
        n += 1


def origin_of(url: str) -> str | None:
    """`scheme://host[:port]` of an http(s) address (default ports left out, the host in lower case), else None."""
    try:
        parts = urlsplit(url or "")
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    host = f"[{host}]" if ":" in host else host
    default = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


def check_url(url) -> str:
    url = (url or "").strip() if isinstance(url, str) else ""
    if not url or len(url) > 2048:
        raise Refusal("url must be a web address of up to 2048 characters.")
    if any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise Refusal("url must not contain spaces or control characters; percent-encode them.")
    if not url.lower().startswith(("http://", "https://")):
        raise Refusal("Only http:// and https:// addresses can be opened.")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise Refusal("url is not a valid web address.") from None
    if not host:
        raise Refusal("url has no host name.")
    if parts.username is not None or parts.password is not None:
        raise Refusal("url must not contain a user name or password; use browser_fill_secret on the page's login form.")
    return url


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} bytes"
    for unit in ("KB", "MB", "GB"):
        n /= 1024
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
    return f"{n:.1f} GB"


REF_RE = re.compile(r"^e[0-9]{1,6}$")


def check_ref(value) -> str:
    if not isinstance(value, str) or not REF_RE.fullmatch(value):
        raise Refusal("ref must be a reference like e12 from browser_read.")
    return value


# --- the page's side: scripts run in the page ---------------------------------------------------------
# Each takes the element (or nothing) and one argument, and returns plain data.
MASK_JS = """() => {
  // a field that took a secret stays masked whatever its type becomes (a "show password" toggle)
  const sel = "input[autocomplete~='one-time-code' i],input[data-collhive-secret]";
  const css = sel + "{-webkit-text-security:disc !important;}";
  try {
    if (!document.__collhiveMask) {
      const sheet = new CSSStyleSheet(); sheet.replaceSync(css);
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet]; document.__collhiveMask = true;
    }
  } catch (e) {}
  document.querySelectorAll(sel).forEach(
    el => el.style.setProperty('-webkit-text-security', 'disc', 'important'));
}"""

DESCRIBE_JS = """(el) => {
  const tag = el.tagName.toLowerCase();
  const type = tag === 'input' ? (el.type || 'text').toLowerCase() : '';
  const ac = (el.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/).filter(Boolean);
  // does a click on this element submit a form? Through a label (its control), a wrapper (the element under the
  // click point) or the element itself.
  const submitter = (n) => {
    let c = n && n.closest ? n.closest('button, input, label') : null;
    if (c && c.tagName.toLowerCase() === 'label') c = c.control;
    if (!c) return false;
    const ct = c.tagName.toLowerCase();
    if (ct === 'button') return c.type === 'submit' && (c.form !== null || c.hasAttribute('form'));
    return ct === 'input' && (c.type === 'submit' || c.type === 'image');
  };
  let hit = null;
  try { const r = el.getBoundingClientRect(); hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2); } catch (e) {}
  const submits = submitter(el) || (!!hit && hit !== el && submitter(hit));
  const cs = getComputedStyle(el);
  const textual = tag === 'textarea' || el.isContentEditable ||
    (tag === 'input' && !['button','submit','reset','image','checkbox','radio','file','range','color','hidden'].includes(type));
  return {
    tag, type, role: el.getAttribute('role') || '',
    password: type === 'password', otp: ac.includes('one-time-code'),
    sensitive: type === 'password' || el.hasAttribute('data-collhive-secret') || ac.some(t => t === 'one-time-code' || t.endsWith('-password') || t.startsWith('cc-')),
    submits, inForm: el.form !== undefined && el.form !== null,
    field: ['input', 'textarea', 'select'].includes(tag) && type !== 'hidden',
    textual, select: tag === 'select', file: type === 'file', multiple: !!el.multiple,
    checkable: type === 'checkbox' || type === 'radio' || ['checkbox','radio','switch'].includes(el.getAttribute('role') || ''),
    checked: !!el.checked || el.getAttribute('aria-checked') === 'true',
    disabled: !!el.disabled, readonly: !!el.readOnly,
    visible: el.getClientRects().length > 0 && cs.visibility !== 'hidden' && cs.display !== 'none',
    href: tag === 'a' ? el.href : '', hasDownload: el.hasAttribute('download'),
    frameOrigin: location.origin, ancestors: location.ancestorOrigins ? Array.from(location.ancestorOrigins) : [],
    label: ((el.getAttribute('aria-label') || (el.labels && el.labels[0] && el.labels[0].textContent) ||
             el.placeholder || el.name || el.id || '') + '').replace(/\\s+/g, ' ').trim().slice(0, 80),
  };
}"""

# The one place a secret is typed. It runs in an ISOLATED WORLD of the frame (Page.createIsolatedWorld): the page's
# own scripts have their own copies of every built-in, so nothing the page overrode (Array.prototype.push, a setter
# on Object.prototype) runs while the value is passed in or set. The checks run here, in the same step as the
# typing, so nothing can navigate between the check and the value. Result: a status word.
FILL_SECRET_FN = """function(a) {
  const el = this;
  if (el.tagName.toLowerCase() !== 'input') return 'not_secret_field';
  const type = (el.type || 'text').toLowerCase();
  const ac = (el.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/);
  const isCode = ac.includes('one-time-code');
  if (!(type === 'password' || isCode)) return 'not_secret_field';
  if (location.origin !== a.origin) return 'wrong_origin';
  const ancestors = location.ancestorOrigins ? Array.from(location.ancestorOrigins) : [];
  if (ancestors.some(o => o !== a.origin)) return 'wrong_origin';
  const cs = getComputedStyle(el);
  if (!el.isConnected || el.disabled || el.readOnly || !el.getClientRects().length ||
      cs.visibility === 'hidden' || cs.display === 'none') return 'not_editable';
  el.setAttribute('data-collhive-secret', '1');
  el.style.setProperty('-webkit-text-security', 'disc', 'important');
  el.focus();
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, a.value);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return type === 'password' ? 'ok:password' : 'ok:one-time code';
}"""

# While an action runs (a click, typing, a download), every frame refuses to submit a form: this listener lives in an
# isolated world, so the page cannot remove it. The world is reused by name, so a later call can clear a listener that
# a killed call left behind.
GUARD_ON_JS = """(() => {
  const old = window.__collhiveGuard; if (old) old.off();
  const g = {blocked: 0};
  const h = (e) => { e.preventDefault(); e.stopImmediatePropagation(); g.blocked++; };
  g.off = () => window.removeEventListener('submit', h, true);
  window.addEventListener('submit', h, true);
  window.__collhiveGuard = g;
  return true;
})()"""
GUARD_OFF_JS = """(() => {
  const g = window.__collhiveGuard; if (!g) return 0;
  g.off(); window.__collhiveGuard = null; return g.blocked;
})()"""

UPLOAD_JS = """(el, a) => {
  if (el.tagName.toLowerCase() !== 'input' || el.type !== 'file') return 'not_file_input';
  const bin = atob(a.data); const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const dt = new DataTransfer(); dt.items.add(new File([bytes], a.name, {type: a.type}));
  el.files = dt.files;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return 'ok';
}"""

# The accessibility snapshot of one frame: text blocks and the elements to act on, each with a ref.
SNAPSHOT_JS = """(a) => {
  const start = a.start, limit = a.limit;
  document.querySelectorAll('[data-collhive-ref]').forEach(e => e.removeAttribute('data-collhive-ref'));
  let n = start, total = 0, cut = false, buf = [];
  const lines = [];
  const INTERACTIVE = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=checkbox],' +
    '[role=radio],[role=tab],[role=menuitem],[role=switch],[role=combobox],[role=textbox],[role=option],' +
    '[contenteditable=""],[contenteditable=true]';
  const BLOCK = new Set(['block','flex','grid','list-item','table','table-row','table-cell','flow-root',
    'table-row-group','table-header-group','table-footer-group','table-caption']);
  const clean = s => (s || '').replace(/\\s+/g, ' ').trim();
  const q = s => JSON.stringify(s);
  const push = (s) => { total += s.length + 1; if (total > limit) { cut = true; return; } lines.push(s); };
  const flush = (prefix) => { const t = clean(buf.join(' ')); buf = []; if (t) push((prefix || '') + t); };
  const nameOf = (el) => {
    const al = clean(el.getAttribute('aria-label')); if (al) return al;
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = clean(lb.split(/\\s+/).map(id => { const x = document.getElementById(id); return x ? x.textContent : ''; }).join(' ')); if (t) return t; }
    if (el.labels && el.labels.length) { const t = clean(Array.from(el.labels).map(l => l.textContent).join(' ')); if (t) return t.slice(0, 100); }
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && ['button', 'submit', 'reset'].includes(el.type)) return clean(el.value) || (el.type === 'submit' ? 'Submit' : '');
    if (tag === 'input' && el.type === 'image') return clean(el.alt) || clean(el.value);
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return clean(el.placeholder) || clean(el.title) || clean(el.name);
    const t = clean(el.innerText || el.textContent); if (t) return t.slice(0, 100);
    const img = el.querySelector('img[alt]');
    return clean(el.title) || (img ? clean(img.alt) : '');
  };
  const line = (el, ref) => {
    const tag = el.tagName.toLowerCase(); const name = nameOf(el); const type = tag === 'input' ? (el.type || 'text').toLowerCase() : '';
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/);
    const sensitive = type === 'password' || el.hasAttribute('data-collhive-secret') || ac.some(t => t === 'one-time-code' || t.endsWith('-password') || t.startsWith('cc-'));
    const flags = [];
    if (el.disabled) flags.push('disabled'); if (el.required) flags.push('required'); if (el.readOnly) flags.push('readonly');
    const f = flags.length ? ' (' + flags.join(', ') + ')' : '';
    const head = '[' + ref + '] ';
    if (tag === 'a') return head + 'link ' + q(name) + ' -> ' + (el.href || '').slice(0, 160) + f;
    if (tag === 'select') {
      const opts = Array.from(el.options).slice(0, 25).map(o => (o.selected ? '*' : '') + clean(o.text).slice(0, 60));
      return head + 'select ' + q(name) + ' options: ' + opts.join(' | ') + (el.options.length > 25 ? ' | ...' : '') + f;
    }
    if (tag === 'textarea') return head + 'textbox ' + q(name) + (el.value ? ' value=' + q(el.value.slice(0, 200)) : ' (empty)') + f;
    if (tag === 'input') {
      if (type === 'checkbox' || type === 'radio') return head + type + ' ' + q(name) + (el.checked ? ' [checked]' : ' [unchecked]') + f;
      if (['button', 'submit', 'reset', 'image'].includes(type)) return head + 'button ' + q(name) + (type === 'submit' || type === 'image' ? ' (submits a form)' : '') + f;
      if (type === 'file') return head + 'file input ' + q(name) + (el.getClientRects().length ? '' : ' (hidden)') + f;
      if (sensitive) return head + 'textbox ' + q(name) + ' (' + (type === 'password' ? 'password' : 'one-time code or card field') + ') ' + (el.value ? '(filled)' : '(empty)') + f;
      return head + 'textbox ' + q(name) + ' type=' + type + (el.value ? ' value=' + q(el.value.slice(0, 200)) : ' (empty)') + f;
    }
    if (tag === 'button') return head + 'button ' + q(name) + (el.type === 'submit' && (el.form !== null || el.hasAttribute('form')) ? ' (submits a form)' : '') + f;
    const role = el.getAttribute('role') || (el.isContentEditable ? 'textbox' : tag);
    return head + role + ' ' + q(name) + f;
  };
  const walk = (node) => {
    if (cut) return;
    if (node.nodeType === 3) { buf.push(node.nodeValue); return; }
    if (node.nodeType !== 1) return;
    const el = node, tag = el.tagName.toLowerCase();
    if (['script', 'style', 'noscript', 'template', 'head', 'svg', 'canvas', 'option'].includes(tag)) return;
    if (el.hidden) return;
    const cs = getComputedStyle(el);
    const isFile = tag === 'input' && el.type === 'file';
    if (cs.display === 'none' && !isFile) return;
    if (el.matches(INTERACTIVE) && !(tag === 'input' && el.type === 'hidden')) {
      if (!isFile && (cs.visibility === 'hidden' || !el.getClientRects().length)) return;
      flush(); const ref = 'e' + (n++); el.setAttribute('data-collhive-ref', ref); push(line(el, ref)); return;
    }
    const heading = /^h[1-6]$/.test(tag) ? '#'.repeat(Number(tag[1])) + ' ' : null;
    const block = BLOCK.has(cs.display) || tag === 'br' || tag === 'hr';
    if (block || heading) flush();
    if (tag === 'img' && clean(el.alt)) buf.push('[image: ' + clean(el.alt) + ']');
    if (tag === 'iframe' || tag === 'frame') { flush(); push('[frame ' + q((el.getAttribute('title') || el.getAttribute('name') || el.getAttribute('src') || '').slice(0, 100)) + ']'); return; }
    if (el.shadowRoot) { for (const c of el.shadowRoot.childNodes) walk(c); }
    else if (tag === 'slot') { const a2 = el.assignedNodes({flatten: true}); (a2.length ? a2 : el.childNodes).forEach(walk); }
    else for (const c of el.childNodes) walk(c);
    if (block || heading) flush(heading || '');
  };
  if (document.body) walk(document.body);
  flush();
  return {lines, count: n - start, cut};
}"""

TEXT_JS = "() => (document.body ? document.body.innerText : '')"


# --- the browser ---------------------------------------------------------------------------------------
def no_proxy_env() -> None:
    """The debugging port is on loopback: no proxy variable may send Playwright's own connection to it elsewhere."""
    for name in ("NO_PROXY", "no_proxy"):
        current = os.environ.get(name, "")
        extra = "127.0.0.1,localhost,::1"
        os.environ[name] = f"{current},{extra}" if current else extra


def debugger_url(port: int) -> str:
    """The browser's websocket address, asked of the daemon without any proxy."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=DEBUGGER_FETCH_SECONDS) as response:
            return json.loads(response.read(65536))["webSocketDebuggerUrl"]
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        raise Refusal(
            "The browser is not running. It restarts by itself within a minute; try again, and say so if it keeps "
            "failing."
        ) from None


class Session:
    """One call's connection to the daemon's browser: its tabs, the current one, and what must outlast the call."""

    def __init__(self, playwright, browser):
        self.playwright, self.browser = playwright, browser
        self.context = browser.contexts[0] if browser.contexts else browser.new_context()
        self._ids: dict[int, str] = {}
        self._state_path = path_in(STATE, "state.json")
        self._state = self._load()

    # state shared between calls: the tabs' order and the current one (by the browser's own target ids)
    def _load(self) -> dict:
        try:
            with open(self._state_path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("tabs"), list):
                return {"tabs": [t for t in data["tabs"] if isinstance(t, str)], "current": data.get("current")}
        except (OSError, ValueError):
            pass
        return {"tabs": [], "current": None}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._state_path), mode=0o770, exist_ok=True)
            tmp = f"{self._state_path}.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self._state, handle)
            os.replace(tmp, self._state_path)
        except OSError:
            pass  # the first page is then the current one: never a failure of the tool

    def target_id(self, page) -> str:
        key = id(page)
        if key not in self._ids:
            cdp = self.context.new_cdp_session(page)
            try:
                self._ids[key] = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
            finally:
                try:
                    cdp.detach()
                except Exception:  # noqa: BLE001 - already gone
                    pass
        return self._ids[key]

    def pages(self) -> list:
        """The open tabs, in the order they were first seen."""
        pages = list(self.context.pages)
        if not pages:
            pages = [self.context.new_page()]
        by_id = {self.target_id(p): p for p in pages}
        order = [t for t in self._state["tabs"] if t in by_id] + [t for t in by_id if t not in self._state["tabs"]]
        if order != self._state["tabs"]:
            self._state["tabs"] = order
            self._save()
        return [by_id[t] for t in order]

    def current(self):
        pages = self.pages()
        wanted = self._state.get("current")
        for page in pages:
            if self.target_id(page) == wanted:
                return page
        return pages[0]

    def make_current(self, page) -> None:
        tid = self.target_id(page)
        if self._state.get("current") != tid:
            self._state["current"] = tid
            self._save()

    def number(self, page) -> int:
        return self.pages().index(page) + 1

    def close(self) -> None:
        # Leaving the `with sync_playwright()` block disconnects; nothing is closed in the browser.
        self._save()


class Call:
    """What a tool gets: the settings, the session and the live view."""

    def __init__(self, session, settings, notes, live, stdin_reader=None):
        self.session, self.settings, self.notes, self.live = session, settings, notes, live
        self.read_stdin = stdin_reader or (lambda: sys.stdin.read())
        self.submit_stopped = False

    @property
    def action_ms(self) -> int:
        return self.settings["ACTION_TIMEOUT_SECONDS"] * 1000

    @property
    def load_ms(self) -> int:
        return self.settings["PAGE_LOAD_TIMEOUT_SECONDS"] * 1000

    def page(self):
        page = self.session.current()
        page.set_default_timeout(self.action_ms)
        page.set_default_navigation_timeout(self.load_ms)
        return page

    def status(self, line: str) -> None:
        self.live.text(line)


def page_facts(call: Call, page) -> dict:
    try:
        title = page.title()
    except Exception:  # noqa: BLE001 - mid-navigation
        title = ""
    url = page.url
    facts = {"url": url, "origin": origin_of(url), "title": (title or "")[:200], "tab": call.session.number(page)}
    return facts


def mask_all(page) -> None:
    """Mask one-time-code fields on the page and in every frame, so neither a screenshot nor the live view shows one."""
    for frame in page.frames:
        try:
            frame.evaluate(MASK_JS)
        except Exception:  # noqa: BLE001 - a frame that is gone or not ready
            pass


def settle(call: Call, page) -> None:
    """After an action: let a navigation it started reach the point where the page can be read."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=min(call.load_ms, 10000))
    except Exception:  # noqa: BLE001 - slow pages are read as they are
        pass
    mask_all(page)


def track_new_tabs(call: Call, before: set[str]) -> str | None:
    """A tab the action opened (a link with a new target) becomes the current one; says so."""
    # the new tab is announced a moment after the click returns
    for attempt in range(7):
        pages = call.session.pages()
        new = [p for p in pages if call.session.target_id(p) not in before]
        if new or attempt == 6:
            break
        pages[0].wait_for_timeout(50)
    if not new:
        return None
    if len(pages) > MAX_TABS:
        for page in new:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
        call.session.pages()
        return f"A new tab opened and was closed again: at most {MAX_TABS} tabs can be open."
    call.session.make_current(new[-1])
    return f"A new tab opened and is now the current tab (tab {call.session.number(new[-1])})."


def tab_ids(call: Call) -> set[str]:
    return {call.session.target_id(p) for p in call.session.pages()}


# --- finding elements ----------------------------------------------------------------------------------
ROLES = ("button", "link", "checkbox", "radio", "tab", "menuitem", "option", "switch", "combobox", "textbox")


def find_ref(page, ref: str):
    """(frame, element handle) of a ref from the last browser_read, in any frame of the page."""
    check_ref(ref)
    for frame in page.frames:
        try:
            handle = frame.query_selector(f'[data-collhive-ref="{ref}"]')
        except Exception:  # noqa: BLE001 - a frame that went away
            continue
        if handle is not None:
            return frame, handle
    raise Refusal(f"{ref} is not on the page any more. Call browser_read again for fresh refs (they last until the next read).")


def find_by_text(page, text: str, role: str | None):
    matches = []
    for frame in page.frames:
        try:
            locator = frame.get_by_role(role, name=text) if role else frame.get_by_text(text)
            for index in range(min(locator.count(), 6)):
                item = locator.nth(index)
                if item.is_visible():
                    matches.append((frame, item.element_handle()))
        except Exception:  # noqa: BLE001
            continue
    if not matches:
        raise Refusal(f"No visible element matches {text!r}. Call browser_read to see what is on the page.")
    if len(matches) > 1:
        raise Refusal(f"{len(matches)} elements match {text!r}. Call browser_read and use the ref of the one you mean.")
    return matches[0]


def resolve(call: Call, page, args: dict):
    """(frame, handle) for `ref`, or for `text` (and `role`): exactly one of them."""
    ref, text = args.get("ref"), args.get("text")
    if bool(ref) == bool(text):
        raise Refusal("Give either ref (from browser_read) or text, not both and not neither.")
    if ref:
        return find_ref(page, ref)
    role = args.get("role") or None
    if role and role not in ROLES:
        raise Refusal(f"role must be one of: {', '.join(ROLES)}.")
    return find_by_text(page, text, role)


def describe(handle) -> dict:
    return handle.evaluate(DESCRIBE_JS)


SUBMIT_REFUSAL = (
    "That control submits a form, which needs the employee's approval first. Use browser_submit on it instead."
)
SUBMIT_STOPPED_NOTE = (
    "The page tried to submit a form during this action. The browser stopped it and nothing was sent; what you did "
    "is in place (a value you typed is in its field). Use browser_submit on the form's submit button to send it."
)

# What the fixed parts of a call may take at most; CALL_OVERHEAD_SECONDS is computed from them.
DEBUGGER_FETCH_SECONDS = 5  # asking the daemon for the browser's address
FIRST_MASK_SECONDS = 5
FINAL_QUALITIES = (70, 55, 40, 25)  # live view: the last picture is re-encoded until it fits
FINAL_TRY_SECONDS = 5
LIVE_STOP_SECONDS = 10  # the writer thread's join (5) plus the client's exit (5)
LIVE_TEXT_LINES = 3
LIVE_TEXT_SECONDS = 3
CALL_OVERHEAD_SECONDS = (DEBUGGER_FETCH_SECONDS + FIRST_MASK_SECONDS + len(FINAL_QUALITIES) * FINAL_TRY_SECONDS
                         + LIVE_STOP_SECONDS + LIVE_TEXT_LINES * LIVE_TEXT_SECONDS)

SECRET_WORLD = "collhive-secret"
GUARD_WORLD = "collhive-guard"
WATCH_MAX_SECONDS = 60  # what a click or submit waits for a download it started
GUARD_SECONDS = 10  # what installing and removing the guard may take at most


# --- frames, from the browser's own record (never from a page's script) --------------------------------
def frame_chain_on_origin(frame, origin: str) -> bool:
    """True when this Playwright frame and every frame above it is, by its address, exactly *origin*. An
    about:blank, srcdoc or data: frame has no such address and fails."""
    seen = 0
    while frame is not None:
        if origin_of(getattr(frame, "url", "")) != origin:
            return False
        frame = frame.parent_frame
        seen += 1
        if seen > 64:
            return False
    return True


def cdp_frame_list(cdp) -> list[dict]:
    """Every frame of a CDP session's page, as {id, parent, url, origin}."""
    out: list[dict] = []

    def walk(node, parent):
        frame = node["frame"]
        out.append({"id": frame["id"], "parent": parent, "url": frame.get("url", ""), "origin": frame.get("securityOrigin", "")})
        for child in node.get("childFrames") or []:
            walk(child, frame["id"])

    walk(cdp.send("Page.getFrameTree")["frameTree"], None)
    return out


def frames_on_origin(frames: list[dict], origin: str) -> list[dict]:
    """The frames whose own address and security origin, and every ancestor's, are exactly *origin*."""
    by_id = {f["id"]: f for f in frames}
    good = []
    for frame in frames:
        node, ok, hops = frame, True, 0
        while node is not None:
            if origin_of(node["url"]) != origin or node["origin"] != origin:
                ok = False
                break
            node = by_id.get(node["parent"]) if node["parent"] else None
            hops += 1
            if hops > 64:
                ok = False
                break
        if ok:
            good.append(frame)
    return good


def fill_in_frame(cdp, frame_id: str, ref: str, origin: str, value: str) -> str | None:
    """In an isolated world of this frame: find the field with this ref and run FILL_SECRET_FN on it (which checks the
    field's kind, the frame's origin and every ancestor's, and that the field can be typed into, then types).
    The status word it returns, or None when the frame holds no such element."""
    selector = f'[data-collhive-ref="{ref}"]'
    context = cdp.send("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": SECRET_WORLD})["executionContextId"]
    found = cdp.send("Runtime.evaluate", {"expression": f"document.querySelector({json.dumps(selector)})", "contextId": context})
    object_id = (found.get("result") or {}).get("objectId")
    if not object_id:
        return None
    done = cdp.send("Runtime.callFunctionOn", {
        "objectId": object_id, "functionDeclaration": FILL_SECRET_FN, "returnByValue": True, "silent": True,
        "arguments": [{"value": {"origin": origin, "value": value}}],
    })
    return (done.get("result") or {}).get("value") or "failed"


def secret_in_world(cdp, ref: str, origin: str, value: str) -> str:
    """Put *value* into the field with this ref, in a frame that is on *origin* with all its ancestors, going by the
    browser's own list of frames. The value goes to no other frame and runs through no function of the page. Returns
    FILL_SECRET_FN's status word, or `not_found`."""
    for frame in frames_on_origin(cdp_frame_list(cdp), origin):
        status = fill_in_frame(cdp, frame["id"], ref, origin, value)
        if status is not None:
            return status
    return "not_found"


class SubmitGuard:
    """For the length of an action, a form is not sent, two ways: every frame refuses a `submit` event (see
    GUARD_ON_JS, in an isolated world), and every session fails a request for a document that is not a GET
    (`Fetch`), which also catches `form.submit()` and a page that hid the event from the listener. A GET document
    request (a link) and everything else (fetch, XHR, images) go through. When one was stopped the action's own
    effect stays, and the call says so (SUBMIT_STOPPED_NOTE)."""

    def __init__(self, call, page, requests: bool = True):
        self.call, self.page, self.requests = call, page, requests
        self.blocked_requests = 0
        self.targets: list[tuple] = []  # (session, execution context id)
        self.sessions: list = []

    def _sessions(self):
        context = self.call.session.context
        yield context.new_cdp_session(self.page)
        for frame in self.page.frames[1:]:
            try:
                yield context.new_cdp_session(frame)  # only a frame of its own process has a session of its own
            except Exception:  # noqa: BLE001
                continue

    def __enter__(self):
        done: set[str] = set()
        for cdp in self._sessions():
            self.sessions.append(cdp)
            if self.requests:
                cdp.on("Fetch.requestPaused", self._paused(cdp))
                cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})
            for frame in cdp_frame_list(cdp):
                if frame["id"] in done:
                    continue
                try:
                    context = cdp.send("Page.createIsolatedWorld", {"frameId": frame["id"], "worldName": GUARD_WORLD})["executionContextId"]
                    cdp.send("Runtime.evaluate", {"expression": GUARD_ON_JS, "contextId": context})
                except Exception:  # noqa: BLE001 - a frame of another process: its own session installs it
                    continue
                done.add(frame["id"])
                self.targets.append((cdp, context))
        return self

    def _paused(self, cdp):
        def handler(event):
            try:
                if event["request"]["method"] != "GET":
                    self.blocked_requests += 1
                    cdp.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})
                else:
                    cdp.send("Fetch.continueRequest", {"requestId": event["requestId"]})
            except Exception:  # noqa: BLE001 - the request is gone already
                pass

        return handler

    def release(self) -> int:
        blocked = self.blocked_requests
        for cdp, context in self.targets:
            try:
                answer = cdp.send("Runtime.evaluate", {"expression": GUARD_OFF_JS, "contextId": context, "returnByValue": True})
                blocked += int((answer.get("result") or {}).get("value") or 0)
            except Exception:  # noqa: BLE001 - the page navigated away: its guard went with it
                continue
        for cdp in self.sessions:
            if self.requests:
                try:
                    cdp.send("Fetch.disable")
                except Exception:  # noqa: BLE001
                    pass
            try:
                cdp.detach()
            except Exception:  # noqa: BLE001
                pass
        self.targets, self.sessions = [], []
        return blocked

    def __exit__(self, exc_type, exc, tb):
        if self.requests:
            try:
                self.page.wait_for_timeout(150)  # a request paused just now is handled while the browser is pumped
            except Exception:  # noqa: BLE001
                pass
        if self.release():
            self.call.submit_stopped = True
            if SUBMIT_STOPPED_NOTE not in self.call.notes:
                self.call.notes.append(SUBMIT_STOPPED_NOTE)
        return False


def clear_guards(call, page) -> None:
    """Remove a guard that a killed call left behind (browser_submit starts with this)."""
    guard = SubmitGuard(call, page, requests=False)
    try:
        guard.__enter__()  # installing replaces any old listener...
    finally:
        guard.release()  # ...and releasing removes the new one


# --- the live view -------------------------------------------------------------------------------------
class LiveView:
    """Chromium's screencast, sent to the employee through `collhive-stream` while a tool acts.

    Nothing at all is started when the call has no live view (no COLLHIVE_STREAM). Pictures go to one
    `collhive-stream frames` process through a small queue and a writer thread, so a slow reader never
    stalls Playwright; at most max_fps pictures a second, none over max_frame_bytes."""

    def __init__(self, environ=None):
        environ = os.environ if environ is None else environ
        self.enabled = False
        self.client = None
        self._cdp = None
        self._page = None
        self._queue: queue.Queue = queue.Queue(maxsize=2)
        self._thread = None
        self._last = 0.0
        self.sent = 0
        self.dropped = 0
        directory = environ.get("COLLHIVE_STREAM")
        if not directory:
            return
        self.directory = directory
        self.max_fps = self._int(environ.get("COLLHIVE_STREAM_MAX_FPS"), 5, 1, 30)
        self.max_bytes = self._int(environ.get("COLLHIVE_STREAM_MAX_FRAME_BYTES"), 524288, 16384, 2097152)
        kinds = environ.get("COLLHIVE_STREAM_KINDS")
        self.frames_on = kinds is None or "frame" in kinds.split(",")
        self.text_on = kinds is None or "text" in kinds.split(",")
        self.client = self._client(environ)
        self.enabled = self.client is not None

    @staticmethod
    def _int(raw, default, low, high) -> int:
        try:
            return max(low, min(high, int(raw)))
        except (TypeError, ValueError):
            return default

    def _client(self, environ) -> str | None:
        found = shutil.which("collhive-stream", path=environ.get("PATH"))
        if found:
            return found
        candidate = os.path.join(self.directory, "bin", "collhive-stream")
        return candidate if os.access(candidate, os.X_OK) else None

    def text(self, line: str) -> None:
        if not (self.enabled and self.text_on):
            return
        try:
            subprocess.run([self.client, "text", line[:300]], timeout=LIVE_TEXT_SECONDS, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except (OSError, subprocess.SubprocessError):
            pass

    def start(self, page, context) -> None:
        if not (self.enabled and self.frames_on):
            return
        if self._thread is None:
            try:
                self._proc = subprocess.Popen([self.client, "frames"], stdin=subprocess.PIPE,
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self.enabled = False
                return
            self._thread = threading.Thread(target=self._write, daemon=True)
            self._thread.start()
        self.follow(page, context)

    def follow(self, page, context) -> None:
        """Screencast *page* (stops the one before it)."""
        if not (self.enabled and self.frames_on) or page is self._page:
            return
        self._stop_cast()
        try:
            self._cdp = context.new_cdp_session(page)
            self._page = page
            self._cdp.on("Page.screencastFrame", self._frame)
            self._cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 55, "maxWidth": 1024,
                                                    "maxHeight": 768, "everyNthFrame": 4})
        except Exception:  # noqa: BLE001 - the live view is best effort
            self._cdp = None
            self._page = None

    def _frame(self, params) -> None:
        cdp = self._cdp
        try:
            if cdp is not None:
                cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
        except Exception:  # noqa: BLE001
            pass
        now = time.monotonic()
        if now - self._last < 1.0 / self.max_fps:
            return
        self._last = now
        try:
            self.offer(base64.b64decode(params["data"]))
        except (KeyError, ValueError):
            pass

    def offer(self, jpeg: bytes) -> bool:
        """Queue one picture; the newest replaces the one waiting. A picture over the limit is not sent."""
        if not self.enabled or not jpeg.startswith(b"\xff\xd8") or len(jpeg) > self.max_bytes:
            self.dropped += 1
            return False
        while True:
            try:
                self._queue.put_nowait(jpeg)
                return True
            except queue.Full:
                try:
                    self._queue.get_nowait()
                    self.dropped += 1
                except queue.Empty:
                    pass

    def _write(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            try:
                self._proc.stdin.write(item)
                self._proc.stdin.flush()
                self.sent += 1
            except (OSError, ValueError):
                return

    def _stop_cast(self) -> None:
        if self._cdp is not None:
            try:
                self._cdp.send("Page.stopScreencast")
            except Exception:  # noqa: BLE001
                pass
            try:
                self._cdp.detach()
            except Exception:  # noqa: BLE001
                pass
        self._cdp = None
        self._page = None

    def final(self, page) -> None:
        """One last picture of the page as it is: JPEG, re-encoded smaller until it fits the limit."""
        if not (self.enabled and self.frames_on) or page is None:
            return
        for quality in FINAL_QUALITIES:
            try:
                data = page.screenshot(type="jpeg", quality=quality, timeout=FINAL_TRY_SECONDS * 1000)
            except Exception:  # noqa: BLE001
                return
            if len(data) <= self.max_bytes:
                self.offer(data)
                return

    def stop(self) -> None:
        self._stop_cast()
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join(timeout=LIVE_STOP_SECONDS / 2)
            try:
                self._proc.stdin.close()
                self._proc.wait(timeout=LIVE_STOP_SECONDS / 2)
            except (OSError, subprocess.SubprocessError):
                try:
                    self._proc.kill()
                except OSError:
                    pass
            self._thread = None


# --- tools ---------------------------------------------------------------------------------------------
def tool_open(call: Call, args: dict) -> dict:
    url = check_url(args.get("url"))
    call.status(f"Opening {url[:120]}")
    session = call.session
    if args.get("new_tab"):
        if len(session.pages()) >= MAX_TABS:
            raise Refusal(f"{MAX_TABS} tabs are open, the most there can be. Close one with browser_tabs first, or open the page in this tab.")
        page = session.context.new_page()
        session.make_current(page)
    else:
        page = call.page()
    page.set_default_navigation_timeout(call.load_ms)
    call.live.follow(page, session.context)
    timed_out = False
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=call.load_ms)
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if name == "TimeoutError":
            timed_out = True
        elif "ERR_ABORTED" in str(exc) or "Download is starting" in str(exc):
            raise Refusal("That address is a file download, not a page. Use browser_download with this url instead.") from None
        else:
            raise Refusal(f"The page could not be opened: {first_line(str(exc))}") from None
    try:
        page.wait_for_load_state("load", timeout=min(call.load_ms, 10000))
    except Exception:  # noqa: BLE001
        pass
    mask_all(page)
    result = page_facts(call, page)
    if timed_out:
        result["timed_out"] = True
        call.notes.append(f"The page had not finished loading after {call.load_ms // 1000} seconds; what has loaded is there to read.")
    return result


def first_line(text: str) -> str:
    # Playwright's errors continue with a call log; the first line says what happened.
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else "an unknown error"
    line = re.sub(r"^[A-Za-z_.]+:\s*", "", line)
    return line[:200]


def tool_read(call: Call, args: dict) -> tuple[dict, str]:
    mode = args.get("mode") or "snapshot"
    if mode not in ("snapshot", "text"):
        raise Refusal("mode must be snapshot or text.")
    max_chars = int_arg(args, "max_chars", DEFAULT_READ_CHARS, MIN_READ_CHARS, MAX_READ_CHARS)
    offset = int_arg(args, "offset", 0, 0, 10_000_000)
    page = call.page()
    call.live.follow(page, call.session.context)
    call.status("Reading the page")
    try:
        page.wait_for_load_state("domcontentloaded", timeout=call.action_ms)
    except Exception:  # noqa: BLE001
        pass
    mask_all(page)
    parts: list[str] = []
    refs = 0
    for index, frame in enumerate(page.frames):
        try:
            if mode == "text":
                text = frame.evaluate(TEXT_JS).strip()
                chunk = text
            else:
                data = frame.evaluate(SNAPSHOT_JS, {"start": refs + 1, "limit": SNAPSHOT_FRAME_CHARS})
                refs += data["count"]
                chunk = "\n".join(data["lines"]) + ("\n[the page is longer than this reader shows]" if data["cut"] else "")
        except Exception:  # noqa: BLE001 - a frame that cannot be read
            continue
        if not chunk.strip():
            continue
        if index:
            where = origin_of(frame.url) or frame.url[:80]
            chunk = f"--- frame {where} ---\n{chunk}"
        parts.append(chunk)
    full = "\n".join(parts)
    shown = full[offset:offset + max_chars]
    result = page_facts(call, page)
    result.update({"mode": mode, "chars": len(full), "offset": offset, "refs": refs})
    if offset + max_chars < len(full):
        result["truncated"] = True
        call.notes.append(
            f"Showing characters {offset} to {offset + len(shown)} of {len(full)}. Call browser_read again with "
            f"offset={offset + len(shown)} for the rest."
        )
    elif offset >= len(full) and offset:
        call.notes.append("The offset is past the end of the page.")
    return result, shown


def int_arg(args: dict, name: str, default: int, low: int, high: int) -> int:
    value = args.get(name)
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise Refusal(f"{name} must be a whole number from {low} to {high}.") from None
    if not low <= number <= high:
        raise Refusal(f"{name} must be a whole number from {low} to {high}.")
    return number


def unique_file(folder: str, wanted: str) -> tuple[str, str]:
    os.makedirs(folder, mode=0o2770, exist_ok=True)
    name = unique_name(folder, sanitise_name(wanted, "download"))
    return name, os.path.join(folder, name)


def tool_screenshot(call: Call, args: dict) -> dict:
    name = sanitise_name(args.get("name") or "screenshot.png", "screenshot.png")
    if not name.lower().endswith(".png"):
        name += ".png"
    page = call.page()
    call.live.follow(page, call.session.context)
    call.status("Taking a screenshot")
    mask_all(page)
    ref = args.get("ref")
    if ref:
        _frame, handle = find_ref(page, ref)
        data = handle.screenshot(type="png")
    else:
        data = page.screenshot(type="png", full_page=bool(args.get("full_page")))
    name, path = unique_file(path_in(OUT), name)
    with open(path, "wb") as handle:
        handle.write(data)
    result = page_facts(call, page)
    result.update({"file": f"/work/{OUT}/{name}", "bytes": len(data)})
    call.notes.append("The picture is saved for the employee; it is sent with your answer.")
    return result


def tool_click(call: Call, args: dict) -> dict:
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    _frame, handle = resolve(call, page, args)
    facts = describe(handle)
    if facts["submits"]:
        raise Refusal(SUBMIT_REFUSAL)
    if facts["disabled"]:
        raise Refusal("That element is disabled and cannot be clicked.")
    call.status(f"Clicking {facts['label'] or facts['tag']}")
    before = tab_ids(call)
    with SubmitGuard(call, page):
        report = watched(call, page, handle.click)
        settle(call, page)
    note = track_new_tabs(call, before)
    if note:
        call.notes.append(note)
        page = call.session.current()
        call.live.follow(page, call.session.context)
        settle(call, page)
    result = page_facts(call, page)
    add_downloads(call, result, report)
    return result


def tool_type(call: Call, args: dict) -> dict:
    text = args.get("text")
    if not isinstance(text, str):
        raise Refusal("text must be the text to type.")
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    _frame, handle = find_ref(page, args.get("ref"))
    facts = describe(handle)
    if facts["sensitive"]:
        raise Refusal("That is a password, one-time code or card field. It can only be filled with browser_fill_secret, which asks the employee for the value.")
    if not facts["textual"]:
        raise Refusal("That element is not a text field. Use browser_select for a list, browser_check for a checkbox, or browser_click.")
    if facts["disabled"] or facts["readonly"]:
        raise Refusal("That field is disabled or read-only.")
    call.status(f"Typing into {facts['label'] or 'a field'}")
    if args.get("append"):
        current = handle.evaluate("el => el.isContentEditable ? el.innerText : (el.value || '')")
        text = (current or "") + text
    with SubmitGuard(call, page):
        handle.fill(text)  # never presses a key, so never Enter
    return page_facts(call, page)


def tool_select(call: Call, args: dict) -> dict:
    option = args.get("option")
    if not isinstance(option, str) or not option:
        raise Refusal("option must be the value or the visible label of the option to choose.")
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    _frame, handle = find_ref(page, args.get("ref"))
    if not describe(handle)["select"]:
        raise Refusal("That element is not a select list. Use browser_click for a custom menu.")
    call.status("Choosing an option")
    try:
        with SubmitGuard(call, page):
            chosen = handle.select_option(value=option)
            if not chosen:
                chosen = handle.select_option(label=option)
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ == "TimeoutError":
            raise Refusal(f"No option has the value or label {option!r}. Call browser_read to see the options.") from None
        raise
    result = page_facts(call, page)
    result["selected"] = chosen
    return result


def tool_check(call: Call, args: dict) -> dict:
    state = args.get("state") or "checked"
    if state not in ("checked", "unchecked"):
        raise Refusal("state must be checked or unchecked.")
    wanted = state == "checked"
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    _frame, handle = find_ref(page, args.get("ref"))
    facts = describe(handle)
    if facts["submits"]:
        raise Refusal(SUBMIT_REFUSAL)
    if not facts["checkable"]:
        raise Refusal("That element is not a checkbox or radio button.")
    if facts["disabled"]:
        raise Refusal("That element is disabled.")
    if facts["type"] == "radio" and not wanted:
        raise Refusal("A radio button cannot be unticked; tick another one of its group instead.")
    call.status("Ticking a box" if wanted else "Unticking a box")
    with SubmitGuard(call, page):
        handle.set_checked(wanted)
    result = page_facts(call, page)
    result["checked"] = wanted
    return result


def tool_submit(call: Call, args: dict) -> dict:
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    _frame, handle = find_ref(page, args.get("ref"))
    facts = describe(handle)
    before = tab_ids(call)
    clear_guards(call, page)  # a guard a killed call left behind would stop this very submit
    if facts["submits"]:
        call.status("Submitting the form")
        act = handle.click
    elif facts["field"] and facts["inForm"]:
        call.status("Submitting the form (Enter)")

        def act():
            handle.focus()
            page.keyboard.press("Enter")
    else:
        raise Refusal("That element is neither a submit button nor a field inside a form. Use the ref of the form's submit button.")
    report = watched(call, page, act)
    settle(call, page)
    note = track_new_tabs(call, before)
    if note:
        call.notes.append(note)
        page = call.session.current()
        call.live.follow(page, call.session.context)
        settle(call, page)
    result = page_facts(call, page)
    add_downloads(call, result, report)
    return result


SECRET_REFUSALS = {
    "not_secret_field": "This field is not a password or one-time code field, so no secret was typed.",
    "wrong_origin": "This page is not on the site the secret was asked for, so no secret was typed. Open the site's own page and ask again with its origin.",
    "not_editable": "This field cannot be typed into (it is hidden, disabled or read-only), so no secret was typed.",
    "not_found": "This field is not on the page any more, so no secret was typed. Call browser_read and try again.",
}


def read_secret(call: Call) -> tuple[str, str]:
    """(value, origin) from the stdin document CollHive writes; nothing else is read."""
    try:
        document = json.loads(call.read_stdin() or "")
        entry = document["inputs"]["secret"]
        value, origin = entry["value"], entry.get("origin")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Refusal("No secret was given. Ask the employee with ask_user (secret) and pass the placeholder it returns as secret.") from None
    if not isinstance(value, str) or not value:
        raise Refusal("The secret is empty. Ask the employee again.")
    if not isinstance(origin, str) or not origin_of(origin) or origin_of(origin) != origin:
        raise Refusal(
            "The secret was asked without a site. Ask again with ask_user and secret.origin set to the origin that "
            "browser_read or browser_open reported for the page, for example https://example.com."
        )
    return value, origin


def tool_fill_secret(call: Call, args: dict) -> dict:
    ref = check_ref(args.get("target"))
    value, origin = read_secret(call)
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    frame, _handle = find_ref(page, ref)
    # The origin is checked from the browser's own record of the frames, before the value goes anywhere. Nothing a
    # page reports about itself (describe, its scripts) decides anything here.
    if not frame_chain_on_origin(frame, origin):
        raise Refusal(SECRET_REFUSALS["wrong_origin"])
    call.status("Typing a secret into a field")
    try:
        with SubmitGuard(call, page):
            cdp = call.session.context.new_cdp_session(page)
            try:
                status = secret_in_world(cdp, ref, origin, value)
            finally:
                try:
                    cdp.detach()
                except Exception:  # noqa: BLE001
                    pass
    except Refusal:
        raise
    except Exception as exc:  # noqa: BLE001 - its message could hold the value
        raise Refusal(FIXED_FAILURE.format(kind=type(exc).__name__)) from None
    if not status.startswith("ok:"):
        raise Refusal(SECRET_REFUSALS.get(status, FIXED_FAILURE.format(kind=status if status in ("not_found", "failed") else "refused")))
    result = page_facts(call, page)
    result.update({"filled": True, "field": status[3:]})
    return result


def tool_wait_for(call: Call, args: dict) -> dict:
    text, ref, idle = args.get("text"), args.get("ref"), bool(args.get("idle"))
    if not (text or ref or idle):
        raise Refusal("Say what to wait for: text that appears, a ref that becomes visible, or idle=true for a quiet page.")
    seconds = int_arg(args, "timeout_seconds", call.settings["ACTION_TIMEOUT_SECONDS"], 1, 120)
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    call.status("Waiting")
    deadline = time.monotonic() + seconds

    def left() -> int:  # the three waits share one deadline
        return max(1, int((deadline - time.monotonic()) * 1000))

    waited = []
    try:
        if text:
            page.wait_for_function("t => document.body && document.body.innerText.includes(t)", arg=text, timeout=left())
            waited.append("text")
        if ref:
            _frame, handle = find_ref(page, ref)
            handle.wait_for_element_state("visible", timeout=left())
            waited.append("element")
        if idle:
            page.wait_for_load_state("networkidle", timeout=left())
            waited.append("idle")
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ != "TimeoutError":
            raise
        mask_all(page)
        result = page_facts(call, page)
        result.update({"ok": False, "timed_out": True})
        call.notes.append(f"Still not there after {seconds} seconds. Call browser_read to see what the page shows now.")
        return result
    mask_all(page)
    result = page_facts(call, page)
    result["waited_for"] = waited
    return result


def tool_tabs(call: Call, args: dict) -> dict:
    action = args.get("action") or "list"
    if action not in ("list", "switch", "close"):
        raise Refusal("action must be list, switch or close.")
    session = call.session
    pages = session.pages()
    current = session.current()
    if action != "list":
        number = int_arg(args, "tab", 0, 0, 1000)
        if not 1 <= number <= len(pages):
            raise Refusal(f"tab must be a number from 1 to {len(pages)}: the tab numbers are in the list.")
        target = pages[number - 1]
        if action == "switch":
            session.make_current(target)
            call.live.follow(target, session.context)
            mask_all(target)
        else:
            if len(pages) == 1:
                raise Refusal("That is the only tab. Open another page in it with browser_open instead of closing it.")
            target.close()
            remaining = session.pages()
            if target is current:
                session.make_current(remaining[-1])
    pages = session.pages()
    current = session.current()
    rows = []
    for index, page in enumerate(pages, 1):
        try:
            title = page.title()
        except Exception:  # noqa: BLE001
            title = ""
        rows.append({"tab": index, "url": page.url, "title": title[:100], "current": page is current})
    result = page_facts(call, current)
    result["tabs"] = rows
    return result


def tool_back(call: Call, args: dict) -> dict:
    direction = args.get("direction") or "back"
    if direction not in ("back", "forward"):
        raise Refusal("direction must be back or forward.")
    page = call.page()
    call.live.follow(page, call.session.context)
    call.status("Going " + direction)
    # "commit", not "domcontentloaded": a page restored from the back/forward cache fires no load event, and the wait
    # would run into the timeout although the page is already shown. Such a restore also returns no response, so
    # whether the tab moved is read from its address.
    before = page.url
    page.go_back(wait_until="commit") if direction == "back" else page.go_forward(wait_until="commit")
    # not wait_for_load_state: for a restored page it can wait for ever, whatever its timeout
    page.wait_for_timeout(500)
    moved = page.url != before
    mask_all(page)
    result = page_facts(call, page)
    result["moved"] = moved
    if not moved:
        call.notes.append(f"There is nothing to go {direction} to in this tab's history.")
    return result


# --- downloads -----------------------------------------------------------------------------------------
class Downloads:
    """What happened to downloads during one call: which began, how far they got, and the files Chromium staged."""

    def __init__(self):
        self.begun: dict[str, dict] = {}  # guid -> {name, state, received, total}

    def on_begin(self, params) -> None:
        self.begun[params["guid"]] = {"name": params.get("suggestedFilename") or "download", "state": "inProgress",
                                      "received": 0, "total": 0, "url": params.get("url", "")}

    def on_progress(self, params) -> None:
        entry = self.begun.get(params.get("guid"))
        if entry is not None:
            entry["state"] = params.get("state", entry["state"])
            entry["received"] = int(params.get("receivedBytes") or 0)
            entry["total"] = int(params.get("totalBytes") or 0)

    def pending(self) -> bool:
        return any(e["state"] == "inProgress" for e in self.begun.values())


def staged_files() -> list[str]:
    """Complete files Chromium left in the staging folder by itself (a click that started a download)."""
    folder = path_in(STAGING)
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    return sorted(n for n in names if not n.endswith(".crdownload") and os.path.isfile(os.path.join(folder, n)))


def read_head(path: str, tries: int = 12, pause: float = 0.1) -> bytes:
    """The first bytes of a staged file. Chromium creates it 0600 and the daemon's permission thread opens it to
    the group a moment later, so a PermissionError is retried for about a second."""
    for attempt in range(tries):
        try:
            with open(path, "rb") as handle:
                return handle.read(16)
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(pause)
    return b""


def finish_file(call: Call, source: str, wanted_name: str, report: dict) -> None:
    """Check one staged file and move it: delete it with a sentence when it is too big or a program,
    else put it in /work/out (delivered after the call) or /work/downloads."""
    settings = call.settings
    name = sanitise_name(wanted_name)
    try:
        size = os.path.getsize(source)
        head = read_head(source)
    except OSError:
        report["refused"].append(f"{name}: the file could not be read, so it was dropped.")
        return
    limit = settings["MAX_DOWNLOAD_MB"] * 1024 * 1024
    if size > limit:
        remove_quietly(source)
        report["refused"].append(
            f"{name} is {human_size(size)}, over the {settings['MAX_DOWNLOAD_MB']} MB limit, so it was deleted. "
            "An administrator can raise the limit in Studio."
        )
        return
    if is_executable(name, head) and not settings["ALLOW_EXECUTABLE_DOWNLOADS"]:
        remove_quietly(source)
        report["refused"].append(
            f"That download is a program ({name}), and this workspace does not deliver programs. "
            "An administrator can allow it in Studio."
        )
        return
    deliver = settings["DELIVER_DOWNLOADS"]
    folder = path_in(OUT if deliver else DOWNLOADS)
    final_name, final_path = unique_file(folder, name)
    try:
        os.replace(source, final_path)
    except OSError:
        try:
            shutil.copyfile(source, final_path)
            remove_quietly(source)
        except OSError:
            report["refused"].append(f"{name}: the file could not be saved, so it was dropped.")
            return
    try:
        os.chmod(final_path, 0o660)
    except OSError:
        pass  # the daemon owns it; the group can already read it
    report["files"].append({"name": final_name, "bytes": size, "path": f"/work/{OUT if deliver else DOWNLOADS}/{final_name}"})


def remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class DownloadWatch:
    """Watches the downloads of one action. Chromium cancels a download when the program that started it
    disconnects, so every tool that can start one (a click, a submit, opening an address) stays connected until
    the file is complete, and then checks it like browser_download does.

    While the watch is open files are named by their id (`allowAndName`), so a name chosen by a site never decides
    a path; `collect` moves each into /work/out or /work/downloads under a cleaned name."""

    def __init__(self, call: Call):
        self.call = call
        self.staging = path_in(STAGING)
        self.tracker = Downloads()
        self.cdp = None
        self.report: dict = {"files": [], "refused": []}
        self.leftovers: list[str] = []
        self.limit = call.settings["MAX_DOWNLOAD_MB"] * 1024 * 1024

    def start(self) -> "DownloadWatch":
        os.makedirs(self.staging, mode=0o2770, exist_ok=True)
        self.leftovers = staged_files()
        self.cdp = self.call.session.browser.new_browser_cdp_session()
        self.cdp.on("Browser.downloadWillBegin", self.tracker.on_begin)
        self.cdp.on("Browser.downloadProgress", self.tracker.on_progress)
        self.cdp.send("Browser.setDownloadBehavior", {"behavior": "allowAndName", "downloadPath": self.staging, "eventsEnabled": True})
        return self

    def _cancel(self, guid: str) -> None:
        try:
            self.cdp.send("Browser.cancelDownload", {"guid": guid})
        except Exception:  # noqa: BLE001
            pass

    def wait(self, page, begin_wait: float, total: float, moved_wait: float | None = None, started: float | None = None) -> None:
        """Until every download that began is over. With none begun after `begin_wait` seconds (`moved_wait` when the
        page went to another address: that was a navigation) there is nothing to wait for."""
        started = time.monotonic() if started is None else started
        url_before = page.url
        while True:
            page.wait_for_timeout(100)
            for guid, entry in self.tracker.begun.items():
                if entry["state"] == "inProgress" and (entry["received"] > self.limit or entry["total"] > self.limit):
                    self._cancel(guid)
                    entry["state"] = "canceled"
                    entry["too_big"] = max(entry["received"], entry["total"])
            elapsed = time.monotonic() - started
            if self.tracker.begun and not self.tracker.pending():
                break
            if not self.tracker.begun:
                limit_wait = begin_wait
                if moved_wait is not None and page.url != url_before:
                    limit_wait = moved_wait
                if elapsed > limit_wait:
                    break
            if elapsed > total:
                break
        if self.tracker.pending():
            for guid, entry in self.tracker.begun.items():
                if entry["state"] == "inProgress":
                    self._cancel(guid)
            self.report["refused"].append("A download did not finish in time and was cancelled.")

    def collect(self, with_leftovers: bool = False) -> dict:
        settings = self.call.settings
        report = self.report
        gathered = []
        for guid, entry in self.tracker.begun.items():
            source = os.path.join(self.staging, guid)
            if entry.get("too_big"):
                remove_quietly(source)
                report["refused"].append(
                    f"{sanitise_name(entry['name'])} is {human_size(entry['too_big'])}, over the {settings['MAX_DOWNLOAD_MB']} MB "
                    "limit, so it was cancelled. An administrator can raise the limit in Studio."
                )
            elif entry["state"] == "completed" and os.path.isfile(source):
                gathered.append((source, entry["name"]))
            else:
                remove_quietly(source)
        if with_leftovers:
            gathered += [(os.path.join(self.staging, n), n) for n in self.leftovers if os.path.isfile(os.path.join(self.staging, n))]
        most = settings["MAX_DOWNLOADS_PER_CALL"]
        for source, name in gathered[most:]:
            remove_quietly(source)
            report["refused"].append(f"{sanitise_name(name)}: more than {most} downloads in one call, so it was deleted.")
        for source, name in gathered[:most]:
            finish_file(self.call, source, name, report)
        return report

    def close(self) -> None:
        if self.cdp is None:
            return
        try:
            self.cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
        except Exception:  # noqa: BLE001
            pass
        try:
            self.cdp.detach()
        except Exception:  # noqa: BLE001
            pass
        self.cdp = None


def add_downloads(call: Call, result: dict, report: dict) -> None:
    """Put the downloads of an action into its answer, and tell the model what happened to them."""
    if not report["files"] and not report["refused"]:
        return
    result["downloads"] = report["files"]
    result["refused"] = report["refused"]
    call.notes.extend(report["refused"])
    if report["files"]:
        where = "sent to the employee with your answer" if call.settings["DELIVER_DOWNLOADS"] else "kept in /work/downloads (browser_deliver sends one to the employee)"
        call.notes.append("Downloaded: " + ", ".join(f"{f['name']} ({human_size(f['bytes'])})" for f in report["files"]) + f"; {where}.")


def watch_seconds(load_seconds: float) -> float:
    """How long a click or submit follows a download it started: at most a minute (browser_download waits longer)."""
    return min(load_seconds * 2, WATCH_MAX_SECONDS)


def watched(call: Call, page, act) -> dict:
    """Run `act` (a click, a submit) with the downloads it starts followed to their end; returns their report."""
    watch = DownloadWatch(call).start()
    try:
        act()
        watch.wait(page, begin_wait=0.4, total=watch_seconds(call.load_ms / 1000.0))
        return watch.collect()
    finally:
        watch.close()


def tool_download(call: Call, args: dict) -> dict:
    ref, url = args.get("ref"), args.get("url")
    if ref and url:
        raise Refusal("Give either ref or url, not both. With neither, files that a click already started are collected.")
    if url:
        url = check_url(url)
    settings = call.settings
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    watch = DownloadWatch(call).start()
    temp_page = None
    opened_as_page = False
    try:
        before_tabs = tab_ids(call)
        started = time.monotonic()  # the whole call, the page's own load included, stays within twice the load timeout
        if ref:
            _frame, handle = find_ref(page, ref)
            facts = describe(handle)
            if facts["submits"]:
                raise Refusal(SUBMIT_REFUSAL)
            call.status("Downloading")
            with SubmitGuard(call, page):
                handle.click()
        elif url:
            if len(call.session.pages()) >= MAX_TABS:
                raise Refusal(f"{MAX_TABS} tabs are open. Close one with browser_tabs first.")
            call.status(f"Downloading {url[:100]}")
            temp_page = call.session.context.new_page()
            try:
                temp_page.goto(url, wait_until="commit", timeout=call.load_ms)
                opened_as_page = True
            except Exception:  # noqa: BLE001 - a download makes the navigation "fail"
                pass
        else:
            call.status("Collecting downloads")
        wait_start = call.load_ms / 1000.0
        if url and opened_as_page:
            begin_wait = 1.0  # the address was a page, so no download will follow
        else:
            begin_wait = wait_start if (ref or url) else 0.3
        watch.wait(page, begin_wait=begin_wait, total=wait_start * 2, moved_wait=2.0 if ref else None, started=started)
        report = watch.collect(with_leftovers=True)
    finally:
        watch.close()
        if temp_page is not None:
            try:
                temp_page.close()
            except Exception:  # noqa: BLE001
                pass
    note = track_new_tabs(call, before_tabs)
    if note:
        call.notes.append(note)
    result = page_facts(call, call.session.current())
    result.update({"downloads": report["files"], "refused": report["refused"]})
    if report["refused"]:
        call.notes.extend(report["refused"])
    if not report["files"] and not report["refused"]:
        call.notes.append(
            "No file was downloaded. The address may be a page and not a file, or the click did not start a download; "
            "call browser_read to see where the browser is."
        )
        result["ok"] = False
    elif report["files"]:
        where = "sent to the employee with your answer" if settings["DELIVER_DOWNLOADS"] else "kept in /work/downloads (browser_deliver sends one to the employee)"
        call.notes.append("Downloaded: " + ", ".join(f"{f['name']} ({human_size(f['bytes'])})" for f in report["files"]) + f"; {where}.")
    return result


def tool_deliver(call: Call, args: dict) -> dict:
    name = args.get("name")
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name.startswith("."):
        raise Refusal("name must be the name of a file in /work/downloads, without a folder.")
    source = path_in(DOWNLOADS, name)
    if not os.path.isfile(source) or os.path.islink(source):
        raise Refusal(f"There is no downloaded file named {name!r}. The files in /work/downloads are the ones to deliver.")
    final_name, final_path = unique_file(path_in(OUT), name)
    os.replace(source, final_path)
    size = os.path.getsize(final_path)
    call.notes.append(f"{final_name} ({human_size(size)}) is sent to the employee with your answer.")
    return {"delivered": final_name, "bytes": size}


def inbox_file(path) -> str:
    """The real path of a file under /work/in; a refusal for anything else (another folder, a link out)."""
    if not isinstance(path, str) or not path.strip():
        raise Refusal("path must be a file in /work/in: an attachment the employee sent, brought in with import_attachment.")
    inbox = os.path.realpath(path_in(INBOX))
    real = os.path.realpath(path if os.path.isabs(path) else os.path.join(inbox, path))
    prefix = inbox + os.sep
    if not real.startswith(prefix) or not os.path.isfile(real):
        raise Refusal("Only a file in /work/in can be uploaded, and that is not one. Bring the employee's attachment there with import_attachment first.")
    return real


def tool_upload(call: Call, args: dict) -> dict:
    real = inbox_file(args.get("path"))
    size = os.path.getsize(real)
    if size > UPLOAD_MAX_BYTES:
        raise Refusal(f"That file is {human_size(size)}; at most {human_size(UPLOAD_MAX_BYTES)} can be uploaded.")
    page = call.page()
    call.live.follow(page, call.session.context)
    mask_all(page)
    _frame, handle = find_ref(page, args.get("ref"))
    if not describe(handle)["file"]:
        raise Refusal("That element is not a file input. Look for one in browser_read (a 'file input' line).")
    with open(real, "rb") as handle_file:
        data = base64.b64encode(handle_file.read()).decode("ascii")
    name = sanitise_name(os.path.basename(real))
    call.status(f"Attaching {name}")
    kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with SubmitGuard(call, page):
        status = handle.evaluate(UPLOAD_JS, {"name": name, "type": kind, "data": data})
    if status != "ok":
        raise Refusal("That element is not a file input.")
    result = page_facts(call, page)
    result.update({"attached": name, "bytes": size})
    return result


# name -> (function, has live view, does it return a text block)
TOOLS = {
    "browser_open": tool_open, "browser_read": tool_read, "browser_screenshot": tool_screenshot,
    "browser_click": tool_click, "browser_type": tool_type, "browser_select": tool_select,
    "browser_check": tool_check, "browser_submit": tool_submit, "browser_fill_secret": tool_fill_secret,
    "browser_wait_for": tool_wait_for, "browser_tabs": tool_tabs, "browser_back": tool_back,
    "browser_download": tool_download, "browser_upload": tool_upload, "browser_deliver": tool_deliver,
}


def worst_case_seconds(tool: str, settings: dict) -> float:
    """The longest a tool can take with these settings when every browser step runs into its timeout. The definition's
    `timeout_seconds` of each tool must not be below this at the settings' largest values (a test checks it), or
    CollHive would kill a call that is still doing what it was asked."""
    a = settings["ACTION_TIMEOUT_SECONDS"]
    load = settings["PAGE_LOAD_TIMEOUT_SECONDS"]
    base = CALL_OVERHEAD_SECONDS
    settle_twice = 2 * min(load, 10)
    acting = base + GUARD_SECONDS
    table = {
        "browser_open": base + load + min(load, 10) + a,
        "browser_read": base + 3 * a,
        "browser_screenshot": base + 3 * a,
        "browser_click": acting + 4 * a + watch_seconds(load) + settle_twice,
        "browser_type": acting + 4 * a,
        "browser_select": acting + 5 * a,
        "browser_check": acting + 4 * a,
        "browser_submit": acting + GUARD_SECONDS + 4 * a + watch_seconds(load) + settle_twice,
        "browser_fill_secret": acting + 4 * a,
        "browser_wait_for": base + 120 + 2 * a,
        "browser_tabs": base + 3 * a,
        "browser_back": base + load + 1 + a,
        "browser_download": acting + 2 * a + 2 * load + a,
        "browser_upload": acting + 4 * a,
        "browser_deliver": 30,
    }
    return table[tool]


NO_BROWSER = {"browser_deliver"}  # these never touch the page, so they never connect to it
NO_LIVE_VIEW = {"browser_deliver"}

# --- arguments and output ------------------------------------------------------------------------------
BOOLEAN_FLAGS = {"new-tab": "new_tab", "full-page": "full_page", "append": "append", "idle": "idle"}
VALUE_FLAGS = {"url", "mode", "max-chars", "offset", "ref", "name", "text", "role", "option", "target", "path",
               "action", "tab", "direction", "timeout-seconds", "state"}


def parse_args(argv: list[str]) -> dict:
    """`--name=value` and bare `--flag` items, each one argv entry (CollHive writes the tool's inputs this way)."""
    args: dict = {}
    for item in argv:
        if not item.startswith("--"):
            raise Refusal("The tool was called with an argument it does not know.")
        key, equals, value = item[2:].partition("=")
        if key in BOOLEAN_FLAGS and not equals:
            args[BOOLEAN_FLAGS[key]] = True
        elif key in VALUE_FLAGS and equals:
            args[key.replace("-", "_")] = value
        else:
            raise Refusal(f"The tool has no input named {key}.")
    return args


def emit(result: dict, text: str | None = None, notes=None, code: int = 0) -> int:
    result = {"ok": True, **result}
    if notes:
        result["notes"] = list(notes)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    if text:
        sys.stdout.write(text + "\n")
    sys.stdout.flush()
    return code


def run(argv: list[str], environ=None) -> int:
    environ = os.environ if environ is None else environ
    if not argv or argv[0] not in TOOLS:
        return emit({"ok": False, "error": "Unknown tool."}, code=2)
    name = argv[0]
    holds_secret = name == "browser_fill_secret"
    settings, notes = read_settings(environ)
    live = LiveView(environ) if name not in NO_LIVE_VIEW else LiveView({})
    try:
        args = parse_args(argv[1:])
        if name in NO_BROWSER:
            result = TOOLS[name](Call(None, settings, notes, live), args)
            return emit(result, notes=notes)
        no_proxy_env()
        from playwright.sync_api import sync_playwright  # imported late: the unit tests mock this boundary

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(debugger_url(cdp_port()))
            session = Session(playwright, browser)
            call = Call(session, settings, notes, live)
            try:
                mask_all(call.page())
                live.start(call.page(), session.context)
                outcome = TOOLS[name](call, args)
                text = None
                if isinstance(outcome, tuple):
                    outcome, text = outcome
                if call.submit_stopped:
                    outcome["submit_stopped"] = True
                live.final(session.current())
            finally:
                live.stop()
                session.close()
        ok = outcome.get("ok", True)
        return emit(outcome, text, notes, 0 if ok else 1)
    except Refusal as refusal:
        live.stop()
        return emit({"ok": False, "error": str(refusal)}, notes=notes, code=1)
    except BaseException as exc:  # noqa: BLE001
        live.stop()
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        # While a secret is held an exception's message could carry it: only its kind is printed.
        detail = "" if holds_secret else " " + first_line(str(exc))
        return emit({"ok": False, "error": FIXED_FAILURE.format(kind=type(exc).__name__) + detail}, notes=notes, code=1)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))

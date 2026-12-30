"""The browser daemon of the browser workspace: starts Chromium and keeps it up.

CollHive runs this as the workspace's daemon (its own user, its own private TMPDIR, restarted when it
exits). `python3 browser_daemon.py` starts Chromium and waits for it; `python3 browser_daemon.py --ready`
is the ready check: exit 0 when Chromium's debugging endpoint answers.

What it sets up, before the first page:

* the profile, in a new folder under this daemon's TMPDIR (only this user can read it, and it is made
  anew at every start): Preferences that turn off saving passwords, addresses and cards, and that
  send downloads to a staging folder in /work;
* Chromium's flags: headless, the debugging port on 127.0.0.1 only, no extensions, sync, crash
  upload or first-run page, the password store off, and the egress proxy of the sandbox when it has one;
* a small thread that makes the files Chromium downloads readable by the tools. Chromium creates a
  download with mode 0600 whatever the umask is, and the tools run as another user (one that shares
  /work through a group): without this they could delete a download but not read it.

Nothing here reads anything from /work except the downloads folder it creates itself.
"""

import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

CHROMIUM = "/usr/bin/chromium"
DEFAULT_PORT = 9222
WORK_DIR = "/work"
DOWNLOADS_DIRNAME = ".downloads"
WINDOW_SIZE = "1280,900"
DISK_CACHE_BYTES = 16 * 1024 * 1024  # /tmp is memory-backed and small
PERMISSION_INTERVAL_SECONDS = 0.1
DOWNLOADS_MODE = 0o2770  # the group of /work (setgid) reads and writes, nobody else

# The ones fetch-page-js uses, minus what a long-lived browser needs for itself.
FLAGS = [
    "--headless=new",
    "--no-sandbox",  # the container is the sandbox; Chromium's own cannot start without privileges
    "--disable-gpu",
    "--disable-dev-shm-usage",  # /dev/shm is small in a sandbox: use /tmp
    "--disable-background-networking",
    "--mute-audio",
    # Not OptimizationHints, which fetch-page-js turns off too: it makes Chromium 151 crash at start.
    "--disable-features=OptimizationGuideModelDownloading,Translate,MediaRouter,SpareRendererForSitePerProcess,"
    "AutofillServerCommunication,CertificateTransparencyComponentUpdater,SafeBrowsing,"
    "PrivacySandboxSettings4,PasswordLeakDetection,PasswordManagerOnboarding,"
    # a page restored from the back/forward cache has no script context for Playwright: reading it then hangs
    "BackForwardCache",
    "--disable-component-update",
    "--disable-sync",
    "--no-pings",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--safebrowsing-disable-auto-update",
    "--disable-default-apps",
    "--disable-extensions",
    "--disable-breakpad",  # no crash upload
    "--disable-crash-reporter",
    "--disable-save-password-bubble",
    "--log-level=3",  # the runner keeps only the last 64 KiB of a daemon's output
    "--no-zygote",  # fewer processes and threads (the sandbox is the container)
    "--no-first-run",
    "--no-default-browser-check",
    "--metrics-recording-only",
    "--password-store=basic",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--renderer-process-limit=4",  # a thread budget: the daemon's process limit counts threads
    f"--window-size={WINDOW_SIZE}",
    f"--disk-cache-size={DISK_CACHE_BYTES}",
]

# What Chromium must never save, and where downloads go. Written before the first start, so no
# page is ever loaded with the password manager on.
def preferences(downloads_dir: str) -> dict:
    return {
        "credentials_enable_service": False,
        "credentials_enable_autosignin": False,
        "profile": {"password_manager_enabled": False, "password_manager_leak_detection": False},
        "autofill": {"profile_enabled": False, "credit_card_enabled": False},
        "payments": {"can_make_payment_enabled": False},
        "download": {"default_directory": downloads_dir, "prompt_for_download": False, "directory_upgrade": True},
        "savefile": {"default_directory": downloads_dir},
        "download_restrictions": 3,
        "safebrowsing": {"enabled": False},
        "translate": {"enabled": False},
        "search": {"suggest_enabled": False},
        "alternate_error_pages": {"enabled": False},
    }


def port() -> int:
    try:
        value = int(os.environ.get("BROWSER_CDP_PORT") or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT
    return value if 1 <= value <= 65535 else DEFAULT_PORT


def work_dir() -> str:
    return os.environ.get("BROWSER_WORK_DIR") or WORK_DIR


def proxy_server(environ=None) -> str | None:
    """The sandbox's egress proxy as `http://host:port`, from the variables CollHive sets when the
    workspace has internet access; None when it has none (or the value is not a plain http proxy)."""
    environ = os.environ if environ is None else environ
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = (environ.get(name) or "").strip()
        if not value:
            continue
        try:
            parts = urlsplit(value)
            host, proxy_port = parts.hostname, parts.port
        except ValueError:
            continue
        if parts.scheme == "http" and host and proxy_port and not parts.username and not parts.path.strip("/"):
            return f"http://{host}:{proxy_port}"
    return None


def chromium_args(profile: str, environ=None) -> list[str]:
    args = [*FLAGS, f"--user-data-dir={profile}", "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port()}"]
    proxy = proxy_server(environ)
    if proxy:
        # `<-loopback>` sends even localhost through the proxy, which refuses it: a page cannot reach
        # this browser's own debugging port, or anything else inside the sandbox.
        args += [f"--proxy-server={proxy}", "--proxy-bypass-list=<-loopback>"]
    return args


def prepare_profile(tmp: str, downloads_dir: str) -> str:
    """A new profile under *tmp* (the daemon's private TMPDIR) with Preferences written."""
    profile = os.path.join(tmp, "profile")
    default = os.path.join(profile, "Default")
    os.makedirs(default, mode=0o700, exist_ok=True)
    os.chmod(profile, 0o700)
    with open(os.path.join(default, "Preferences"), "w", encoding="utf-8") as handle:
        json.dump(preferences(downloads_dir), handle)
    return profile


def make_downloads_dir(path: str) -> bool:
    """The staging folder, shared with the tools through /work's group."""
    try:
        os.makedirs(path, exist_ok=True)
        os.chmod(path, DOWNLOADS_MODE)
        return True
    except OSError as exc:
        print(f"browser daemon: cannot use {path}: {exc.strerror}", file=sys.stderr, flush=True)
        return False


def share_downloads(path: str, stop: threading.Event) -> None:
    """Keep every file in *path* readable and writable by the group, as often as Chromium makes new ones."""
    want = stat.S_IRGRP | stat.S_IWGRP
    while not stop.is_set():
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        mode = entry.stat(follow_symlinks=False).st_mode
                        if stat.S_ISREG(mode) and mode & want != want:
                            os.chmod(entry.path, stat.S_IMODE(mode) | want, follow_symlinks=False)
                    except OSError:
                        pass  # gone already (a download finished and was renamed)
        except OSError:
            pass
        stop.wait(PERMISSION_INTERVAL_SECONDS)


def ready() -> int:
    """Exit 0 when Chromium's debugging endpoint answers (without any proxy: it is on loopback)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port()}/json/version", timeout=3) as response:
            return 0 if response.status == 200 and b"webSocketDebuggerUrl" in response.read(65536) else 1
    except (urllib.error.URLError, OSError, ValueError):
        return 1


def run() -> int:
    tmp = tempfile.gettempdir()
    downloads = os.path.join(work_dir(), DOWNLOADS_DIRNAME)
    shared = make_downloads_dir(downloads)
    profile = prepare_profile(tmp, downloads)
    stop = threading.Event()
    if shared:
        threading.Thread(target=share_downloads, args=(downloads, stop), daemon=True).start()
    binary = os.environ.get("BROWSER_CHROMIUM") or CHROMIUM
    child = subprocess.Popen([binary, *chromium_args(profile)], stdin=subprocess.DEVNULL, start_new_session=False)

    def forward(signum, _frame):
        stop.set()
        try:
            child.send_signal(signum)
        except OSError:
            pass

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    code = child.wait()
    stop.set()
    # Chromium going away is always a failure of the daemon: the runner restarts it.
    return code if code else 1


def main(argv: list[str]) -> int:
    if argv[1:] == ["--ready"]:
        return ready()
    return run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))

"""Runs the browser workspace's real code against a real Chromium, the way CollHive would.

* `find_chromium()` looks for a Chromium (BROWSER_TEST_CHROMIUM, Playwright's own cache, then the system's).
* `Daemon` starts the workspace's real launch script (helpers/browser_daemon.py) with a private TMPDIR, a
  work folder and a free debugging port, as the runner starts the daemon.
* `Daemon.tool(...)` runs `python browser.py <tool> --name=value ...` as a subprocess, with the settings as
  `COLLHIVE_SETTING_*` variables and a secret on stdin, and returns the printed JSON and text.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION = HERE.parent / "workspaces" / "browser" / "1.0.0"
HELPERS = VERSION / "helpers"


def find_chromium() -> str | None:
    wanted = os.environ.get("BROWSER_TEST_CHROMIUM")
    if wanted:
        return wanted if os.access(wanted, os.X_OK) else None
    cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.expanduser("~/.cache/ms-playwright")
    found = sorted(glob.glob(os.path.join(cache, "chromium-*", "chrome-linux*", "chrome")))
    if found and os.access(found[-1], os.X_OK):
        return found[-1]
    for name in ("chromium", "chromium-browser", "google-chrome"):
        path = shutil.which(name)
        if path:
            return path
    return None


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Result:
    def __init__(self, completed: subprocess.CompletedProcess):
        self.code = completed.returncode
        self.stdout = completed.stdout
        self.stderr = completed.stderr
        first, _, rest = self.stdout.partition("\n")
        try:
            self.data = json.loads(first)
        except ValueError:
            self.data = {}
        self.text = rest

    @property
    def ok(self) -> bool:
        return self.code == 0 and self.data.get("ok") is True

    @property
    def error(self) -> str:
        return self.data.get("error", "")

    @property
    def everything(self) -> str:
        return self.stdout + self.stderr


class Daemon:
    """The real daemon (Chromium under helpers/browser_daemon.py) and its work folder."""

    def __init__(self, chromium: str, *, umask: int = 0o002, extra_env: dict | None = None, port: int | None = None):
        self.chromium = chromium
        self.root = Path(tempfile.mkdtemp(prefix="browser-ws-"))
        self.tmp = self.root / "daemon-tmp"
        self.work = self.root / "work"
        self.tmp.mkdir()
        self.work.mkdir()
        (self.work / "in").mkdir()
        self.port = port or free_port()
        self.umask = umask
        self.extra_env = extra_env or {}
        self.proc: subprocess.Popen | None = None
        self.log_path = self.root / "daemon.log"

    # --- the daemon -------------------------------------------------------------------------------------
    def env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
        env.update(
            TMPDIR=str(self.tmp), HOME=str(self.tmp), BROWSER_WORK_DIR=str(self.work),
            BROWSER_CHROMIUM=self.chromium, BROWSER_CDP_PORT=str(self.port), PYTHONDONTWRITEBYTECODE="1",
        )
        env.update(self.extra_env)
        return env

    def start(self, timeout: float = 45) -> "Daemon":
        log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [sys.executable, str(HELPERS / "browser_daemon.py")], env=self.env(), stdout=log, stderr=log,
            stdin=subprocess.DEVNULL, preexec_fn=lambda: os.umask(self.umask),
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"the daemon exited with {self.proc.returncode}: {self.log()[-2000:]}")
            if self.ready_code() == 0:
                return self
            time.sleep(0.25)
        raise RuntimeError("the daemon was not ready in time: " + self.log()[-2000:])

    def ready_code(self) -> int:
        return subprocess.run([sys.executable, str(HELPERS / "browser_daemon.py"), "--ready"], env=self.env(),
                              capture_output=True, timeout=30).returncode

    def log(self) -> str:
        try:
            return self.log_path.read_text(errors="replace")
        except OSError:
            return ""

    def stop(self) -> None:
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self.proc = None

    def cleanup(self) -> None:
        self.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def cdp_json(self, path: str):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{self.port}{path}", timeout=5) as response:
            return json.loads(response.read())

    @property
    def profile(self) -> Path:
        return self.tmp / "profile"

    # --- the tools ----------------------------------------------------------------------------------------
    def tool(self, name: str, *flags: str, settings: dict | None = None, stdin: str | None = None,
             env: dict | None = None, timeout: float = 120) -> Result:
        """Run one tool as CollHive does: argv entries `--name=value`, settings in the environment, a secret on stdin."""
        run_env = self.env()
        run_env.pop("TMPDIR", None)
        run_env.pop("HOME", None)
        for key, value in (settings or {}).items():
            run_env[f"COLLHIVE_SETTING_{key}"] = str(value).lower() if isinstance(value, bool) else str(value)
        run_env.update(env or {})
        completed = subprocess.run(
            [sys.executable, str(HELPERS / "browser.py"), name, *flags], env=run_env, input=stdin or "",
            capture_output=True, text=True, timeout=timeout,
        )
        return Result(completed)

    @staticmethod
    def secret_stdin(value: str, origin: str) -> str:
        return json.dumps({"collhive_stdin": 1, "inputs": {"secret": {"value": value, "origin": origin}}})

    def tree_bytes(self, *roots: Path) -> list[tuple[str, bytes]]:
        out = []
        for root in roots:
            for path in sorted(Path(root).rglob("*")):
                if path.is_file() and not path.is_symlink():
                    try:
                        out.append((str(path), path.read_bytes()))
                    except OSError:
                        pass
        return out

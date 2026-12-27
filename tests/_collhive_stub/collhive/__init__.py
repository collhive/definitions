"""A minimal stand-in for CollHive's `collhive` Python shim, for the unit tests only.

The real shim lives in CollHive's backend and is not available to this repository's CI. It offers
the same names and decorator signatures as used by service definitions: `tool` (usable as `@tool`
and `@tool(read_only=..., destructive=...)`), `forget_user` and `ToolError`.
"""


import time  # noqa: E402  (for RecordingContext's rate)


class ToolError(Exception):
    """A failure the model should see and may act on."""


def tool(fn=None, *, read_only=False, destructive=False):
    def mark(target):
        target.__collhive_tool__ = (read_only, destructive)
        return target

    return mark(fn) if fn is not None else mark


def forget_user(fn):
    fn.__collhive_hook__ = "forget_user"
    return fn


class RecordingContext:
    """A stand-in for the `context` a tool receives, with the live view (context API 4) recorded.

    `streaming=False` is a call with no live view: like the real shim, `stream_frame` and `stream_text`
    then do nothing, and `streaming` (and the private `_stream.enabled`) is false. With it on, the same checks as the shim's own are
    applied (a frame must be a JPEG and within `max_frame_bytes`; a rate is not simulated), and what
    would have been sent is kept in `frames` and `texts`; what the shim would drop is kept in `dropped`.
    """

    def __init__(self, streaming=True, max_frame_bytes=524288, min_interval=0.0):
        self.frames: list[bytes] = []
        self.texts: list[str] = []
        self.dropped: list[str] = []
        self.max_frame_bytes = max_frame_bytes
        self.min_interval = min_interval  # 1 / max_fps: a frame sooner than this after the last kept one is dropped
        self._last_frame = float("-inf")
        self._stream = type("Stream", (), {"enabled": streaming})()  # the private flag, which 1.2.0 of fetch-page-js reads
        self.streaming = streaming  # the public, read-only flag (context API 5); `del context.streaming` is a CollHive that predates it

    def stream_frame(self, data):
        if not self._stream.enabled:
            return
        if not isinstance(data, (bytes, bytearray, memoryview)) or not bytes(data).startswith(b"\xff\xd8\xff"):
            self.dropped.append("not a JPEG")
        elif len(data) > self.max_frame_bytes:
            self.dropped.append("too large")
        elif time.monotonic() - self._last_frame < self.min_interval:
            self.dropped.append("over the rate")
        else:
            self._last_frame = time.monotonic()
            self.frames.append(bytes(data))

    def stream_text(self, text):
        if not self._stream.enabled:
            return
        if isinstance(text, str):
            self.texts.append(text[:300])
        else:
            self.dropped.append("not a string")

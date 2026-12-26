"""workspaces/blender/1.2.0: the streaming wrapper in front of Blender, run against a fake `blender` and a fake
`collhive-stream` (there is no Blender here). What is checked: Blender's stdout, stderr and exit code pass through
unchanged, with and without a live view; progress lines become status lines; the finished render is sent as a JPEG
within the frame limit; a failing or killed Blender is reported as before; and the two tools carry the same wrapper.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

FOLDER = Path(__file__).resolve().parent.parent / "workspaces" / "blender" / "1.2.0"
DEFINITION = yaml.safe_load((FOLDER / "definition.yaml").read_text())
TOOLS = {t["name"]: t for t in DEFINITION["tools"]}

CYCLES = [
    "Fra:1 Mem:34.12M (Peak 40.00M) | Time:00:00.50 | Mem:0.00M, Peak:0.00M | Scene, ViewLayer | Updating Scene",
    "Fra:1 Mem:34.12M (Peak 40.00M) | Time:00:01.20 | Remaining:00:09.80 | Mem:5.34M, Peak:5.34M | Scene, ViewLayer | Sample 3/32",
    "Fra:1 Mem:34.12M (Peak 40.00M) | Time:00:05.00 | Remaining:00:00.10 | Mem:5.34M, Peak:5.34M | Scene, ViewLayer | Sample 31/32",
]


def wrapper(tool="blender_render") -> str:
    argv = TOOLS[tool]["argv_template"]
    assert argv[:3] == ["/opt/collhive/python/bin/python3", "-I", "-c"]
    return argv[3]


FAKE_BLENDER = textwrap.dedent(
    """
    import json, os, signal, sys, time
    mode = sys.argv[1]
    out = sys.stdout
    if mode == "render":
        for line in %r:
            out.write(line + "\\r\\n"); out.flush(); time.sleep(0.6)
        out.write("BLENDER_RENDER " + json.dumps(dict(file=sys.argv[2], bytes=1, engine="CYCLES", seconds=1.0)) + "\\n")
        out.write("Blender quit\\n")
        sys.stderr.write("a warning on stderr\\n")
    elif mode == "script":
        for i in range(30):
            out.write("script line %%d\\n" %% i)
        out.write("-- a line that starts with a dash\\n")
        out.flush()
    elif mode == "tail":
        out.write("first line\\n"); out.flush(); time.sleep(0.2); out.write("final line\\n"); out.flush()
    elif mode == "fail":
        out.write("partial\\n"); out.flush(); sys.stderr.write("Error: boom\\n"); sys.exit(3)
    elif mode == "killed":
        out.write("working\\n"); out.flush(); os.kill(os.getpid(), signal.SIGKILL)
    """
) % (CYCLES,)

FAKE_STREAM = """#!/bin/sh
echo "$1|$2" >> "$STREAM_LOG"
if [ "$1" = frame ]; then cp "$2" "$STREAM_LOG.jpg"; fi
"""


@pytest.fixture
def bench(tmp_path):
    (tmp_path / "blender.py").write_text(FAKE_BLENDER)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tool = bindir / "collhive-stream"
    tool.write_text(FAKE_STREAM)
    tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "stream.log"

    def run(mode, *extra, streaming=True, kinds="frame,text", limit=None, tool="blender_render"):
        env = {k: v for k, v in os.environ.items() if not k.startswith("COLLHIVE_")}
        env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
        env["STREAM_LOG"] = str(log)
        if streaming:
            env.update(COLLHIVE_STREAM=str(tmp_path / "chan"), COLLHIVE_STREAM_KINDS=kinds)
            if limit:
                env["COLLHIVE_STREAM_MAX_FRAME_BYTES"] = str(limit)
        done = subprocess.run(
            [sys.executable, "-I", "-c", wrapper(tool), sys.executable, str(tmp_path / "blender.py"), mode, *extra],
            capture_output=True, text=True, env=env, timeout=60,
        )
        sent = log.read_text().splitlines() if log.exists() else []
        if log.exists():
            log.unlink()
        return done, sent

    run.dir = tmp_path
    return run


def render_png(path: Path, size=(1920, 1080), mode="RGB"):
    from PIL import Image
    import random

    random.seed(1)
    image = Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode)))  # noise: a worst case for JPEG size
    image.save(path)


def test_the_render_passes_through_unchanged_and_is_streamed(bench):
    png = bench.dir / "render.png"
    render_png(png)
    done, sent = bench("render", str(png), limit=262144)
    assert done.returncode == 0
    assert done.stdout.splitlines()[:3] == CYCLES[:3] or done.stdout.replace("\r\n", "\n").splitlines()[:3] == CYCLES
    assert done.stdout.endswith("\n") and "BLENDER_RENDER " in done.stdout
    assert done.stderr == "a warning on stderr\n"
    texts = [s for s in sent if s.startswith("text|")]
    assert texts and all(s.startswith("text|Frame 1") or s == "text|Rendered render.png" for s in texts)
    assert any("Sample" in t and "left" in t and "elapsed" in t for t in texts)
    assert sent[-1].startswith("frame|")
    jpeg = (bench.dir / "stream.log.jpg").read_bytes()
    assert jpeg.startswith(b"\xff\xd8\xff") and len(jpeg) <= 262144
    assert not list(Path("/tmp").glob("collhive-preview-*.jpg"))


def test_the_same_output_with_the_live_view_off(bench):
    png = bench.dir / "render.png"
    render_png(png, (320, 180))
    on, sent_on = bench("render", str(png))
    off, sent_off = bench("render", str(png), streaming=False)
    assert (on.returncode, on.stdout, on.stderr) == (off.returncode, off.stdout, off.stderr)
    assert sent_on and sent_off == []  # nothing is spawned when there is no channel


def test_only_the_asked_kinds_are_sent(bench):
    png = bench.dir / "render.png"
    render_png(png, (320, 180))
    _, sent = bench("render", str(png), kinds="text")
    assert sent and all(s.startswith("text|") for s in sent)
    _, sent = bench("render", str(png), kinds="frame")
    assert [s.split("|")[0] for s in sent] == ["frame"]


def test_an_unreadable_image_costs_nothing(bench):
    done, sent = bench("render", str(bench.dir / "missing.exr"))
    assert done.returncode == 0 and "BLENDER_RENDER" in done.stdout
    assert not any(s.startswith("frame|") for s in sent)


def test_script_output_becomes_status_lines_and_the_last_one_is_announced(bench):
    done, sent = bench("script", tool="blender_run_script")
    assert done.returncode == 0 and done.stdout.count("script line") == 30
    texts = [s.split("|", 1)[1] for s in sent]
    assert texts[-1] == "a line that starts with a dash"  # the final line, whatever the timing, minus its dash
    assert len(texts) <= 4  # rate-limited, not one per line


def test_a_failing_blender_keeps_its_exit_code_output_and_error(bench):
    done, _ = bench("fail")
    assert done.returncode == 3 and done.stdout == "partial\n" and done.stderr == "Error: boom\n"
    off, _ = bench("fail", streaming=False)
    assert (off.returncode, off.stdout, off.stderr) == (3, "partial\n", "Error: boom\n")


def test_a_killed_blender_reports_137_like_an_out_of_memory_kill(bench):
    done, _ = bench("killed")
    assert done.returncode == 137 and done.stdout == "working\n"


def test_a_missing_program_is_reported(tmp_path):
    done = subprocess.run([sys.executable, "-I", "-c", wrapper(), str(tmp_path / "no-such-blender")], capture_output=True, text=True)
    assert done.returncode == 127 and "could not start" in done.stderr


def test_a_broken_collhive_stream_changes_nothing(bench):
    (bench.dir / "bin" / "collhive-stream").write_text("#!/bin/sh\nexit 9\n")
    done, _ = bench("script")
    assert done.returncode == 0 and done.stdout.count("script line") == 30


def test_the_wrapper_has_no_braces_and_is_the_same_in_both_tools():
    code = wrapper()
    assert "{" not in code and "}" not in code  # argv tokens treat braces as placeholders
    other = wrapper("blender_run_script")
    assert other == code.replace("PICTURE = True", "PICTURE = False", 1).replace("blender_render only: send the finished render as a picture", "blender_run_script: no picture")


def test_the_definition_declares_the_live_view():
    assert DEFINITION["version"] == "1.2.0" and DEFINITION["requires"]["definition_schema"] == 2
    assert {n for n, t in TOOLS.items() if t.get("live_view")} == {"blender_render", "blender_run_script"}
    assert DEFINITION["stream"] == {"max_fps": 2, "max_frame_bytes": 524288}


def test_blender_follows_the_wrapper_with_its_original_arguments():
    old = yaml.safe_load((FOLDER.parent / "1.1.0" / "definition.yaml").read_text())
    for new_tool in DEFINITION["tools"]:
        old_tool = next(t for t in old["tools"] if t["name"] == new_tool["name"])
        argv = new_tool["argv_template"]
        tail = argv[argv.index("/opt/blender/blender"):] if new_tool["name"] != "blender_info" else argv
        assert tail == old_tool["argv_template"]
        assert new_tool["input_schema"] == old_tool["input_schema"] and new_tool["timeout_seconds"] == old_tool["timeout_seconds"]


def test_the_last_line_is_announced_even_when_it_comes_soon_after_another(bench):
    done, sent = bench("tail", tool="blender_run_script")
    assert [s.split("|", 1)[1] for s in sent] == ["first line", "final line"]


def test_the_raw_result_line_and_the_closing_banner_are_not_status_lines(bench):
    png = bench.dir / "render.png"
    render_png(png, (64, 36))
    _, sent = bench("render", str(png))
    texts = [s for s in sent if s.startswith("text|")]
    assert texts[-1] == "text|Rendered render.png"
    assert not any("BLENDER_RENDER" in t or "quit" in t for t in texts)


def test_run_script_sends_no_picture_even_if_it_prints_a_render_line(bench):
    png = bench.dir / "render.png"
    render_png(png, (64, 36))
    done, sent = bench("render", str(png), tool="blender_run_script")
    assert done.returncode == 0 and "BLENDER_RENDER" in done.stdout
    assert not any(s.startswith("frame|") for s in sent)


def test_a_transparent_render_goes_over_grey_not_black(bench):
    from PIL import Image

    png = bench.dir / "render.png"
    Image.new("RGBA", (64, 36), (255, 0, 0, 0)).save(png)  # fully transparent
    _, sent = bench("render", str(png))
    assert sent[-1].startswith("frame|")
    pixel = Image.open(bench.dir / "stream.log.jpg").getpixel((10, 10))
    assert all(abs(c - 128) < 8 for c in pixel)

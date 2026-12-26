# Blender rendering workspace

The official blender.org release of Blender (5.2.3 LTS) running headless in a CollHive execution
environment, with USD and Alembic, nine extensions from extensions.blender.org already installed, and
Python 3.13 with numpy, pillow, scipy and trimesh. A session keeps `/work` between calls, so a scene is
built, rendered and refined over several turns. Files written to `/work/out` are sent to the employee.

**What changed in 1.2.0:** `blender_render` and `blender_run_script` show the employee a live view (see "Live view" below). Nothing else changes: the tools' arguments, results and limits are those of 1.1.0.

**What changed from 1.0.0** (Debian's Blender 4.3):

- Blender is the official Linux x64 build, fetched at image build time as a pinned file (see
  `files` in `definition.yaml`: the URL and sha256 are the ones blender.org publishes, unpacked with
  `strip_components: 1`). Debian's package
  had no USD and no Alembic; this build has both, a newer Blender, and OpenImageDenoise.
- Nine extensions are installed (below). The tools enable them for you.
- The Blender program is `/opt/blender/blender`, no longer `blender` on `PATH`. The
  tools use the full path; use it too in the exec tool.
- `blender_render` gains `denoise`. EEVEE is named `BLENDER_EEVEE` in Blender 5.
- The image is bigger: about 2.1 GB against 1.6 GB (measured on a plain Docker build of both).
- Requires a CollHive that supports `files` in a definition; `schema/definition.v1.json`
  here must be the version that carries `files`.

## Limits (measured in a sandbox like CollHive's: 1 CPU, 2 GiB, read-only root, no network, uid 65534)

| What | Result |
|---|---|
| Starting Blender and reading a file | about 4 to 5 s |
| `blender_run_script`: start plus enabling the nine extensions | about 8 to 12 s |
| Cycles (CPU), 640x360, 32 samples, simple scene | about 32 s |
| Same with denoise on | about 42 s, 0.6 GiB |
| Cycles (CPU), 1920x1080, 32 samples, same scene | about 6 minutes |
| Workbench, 640x360 | about 5 s |
| EEVEE (software OpenGL), 640x360, 16 samples (not in `blender_render`) | about 80 s, about 2 GiB |

- **CPU only.** No GPU, and the GPU back ends (CUDA, HIP, oneAPI) are not available. Keep scenes and
  samples small and preview first.
- **Denoising** (OpenImageDenoise, CPU) needs about 1 GiB of memory per megapixel on top of the render:
  1280x720 peaked at 1.1 GiB, 1600x900 at 1.6 GiB, 1920x1080 at 2.1 GiB, and 2560x1440 was killed.
  `blender_render` therefore refuses `denoise: on` above 1 million pixels.
- **EEVEE** works through Mesa's software OpenGL but its first render compiles shaders on the CPU and
  fills the memory, so `blender_render` offers Cycles and Workbench only.
- **Memory.** `/work` and `/tmp` are memory-backed and count against the same 2 GiB; delivered files
  stay in `/work/out/.delivered`. Renders are capped at 4096 per side and 8.4 megapixels.
- **Formats:** USD (`.usd`, `.usda`, `.usdc`, `.usdz`, import and export, with animation; the `pxr`
  Python API imports), Alembic (import and export), glTF, FBX, OBJ, STL, PLY, BVH, SVG.
- **Python libraries:** Blender runs its own Python 3.13 with its own numpy (2.3.4). The workspace's
  pillow, scipy and trimesh live in the CollHive venv, which a Blender started by the tool does not see by
  itself: `blender_run_script` adds the venv's `site-packages` to the END of `sys.path`, so Blender's numpy
  stays the one used and `import scipy`, `import trimesh` and `import PIL` work. A script run any other
  way (for example `blender -b --python x.py` from the exec tool) must add
  `/opt/collhive/python/lib/python3.13/site-packages` to `sys.path` itself.
- **Extensions need no network and no writable folder.** They are unpacked read-only into
  `/opt/blender/5.2/extensions/system/<id>/`, Blender's own system extensions repository, which Blender
  finds with no setting. The tools enable them in memory at the start of each script. A script run any
  other way calls `addon_utils.enable("bl_ext.system.<id>", default_set=True, persistent=False)`.

## Extensions

All are pure Python, GPL licensed, and pinned by the sha256 of the archive that extensions.blender.org
serves. Each was checked headless: it loads, and an operator runs.

| Extension | Version | Licence | What it adds |
|---|---|---|---|
| LoopTools | 4.7.7 | GPL-2.0-or-later | Mesh tools: circle, flatten, relax, space, curve, bridge, gstretch |
| Bool Tool | 2.1.0 | GPL-3.0-or-later | Boolean difference, union, intersect and slice on selected objects, brush and auto modes |
| Extra Mesh Objects | 0.4.1 | GPL-3.0-or-later | About 30 more mesh primitives: gear, diamond, rock, Menger sponge, beam, honeycomb |
| Extra Curve Objects | 0.2.0 | GPL-3.0-or-later | More curves: spirals, torus knot, celtic links, braid, catenary |
| Tissue | 0.3.76 | GPL-3.0-or-later | Computational design: tessellate, dual mesh, reaction diffusion, weights from curvature |
| Sun Position | 4.4.0 | GPL-3.0-or-later | Where the sun is for a place, date and time; sun and sky set-up; analemma and surface objects |
| Archimesh | 1.2.5 | GPL-2.0-or-later | Rooms, doors, windows, columns, stairs, shelves, kitchens, roofs |
| Cell Fracture | 0.2.1 | GPL-3.0-or-later | Breaks an object into cells |
| Add Camera Rigs | 1.9.2 | GPL-3.0-or-later | Dolly and crane camera rigs |

Not installed, because they cannot work in a sandbox: F2 (reads the mouse position in a 3D view), 3D
Print Toolbox (writes a cache file into its own read-only folder when it loads), MeasureIt (draws in the
viewport). Other extensions can be added in a new version of this definition.

## Live view

`blender_render` and `blender_run_script` have `live_view: true`, and the definition has a `stream` block
(`max_fps: 2`, `max_frame_bytes: 524288`). It needs a CollHive with the live view (`requires.definition_schema: 2`;
an older CollHive says it needs a newer version). An admin can switch it off per tool. The model is not told.

- **How.** The two tools start Blender through a short Python program in their `argv_template` (the
  workspace's own `/opt/collhive/python/bin/python3`). It runs Blender with exactly the arguments the
  1.1.0 tools used, passes its stdout and stderr through as they were, returns its exit code (a Blender killed by a signal
  as `128 + signal`, so an out-of-memory kill is still 137), asks it to stop with the parent, and
  copies what Blender prints to `collhive-stream text`. When there is no live view it only passes things
  on and starts nothing. A failure of the live view is swallowed; it cannot change the result.
- **Status lines**, at most two a second, newest first: Cycles' own progress line, for example
  `Frame 1: Sample 3/32 (00:01.20 elapsed, 00:09.80 left)`, with the phase it is in
  (`Updating Scene`, `Loading render kernels`, `Denoising`, ...). For `blender_run_script`, every line the
  script prints (Blender buffers its output when it is not a terminal, so a script should `print(..., flush=True)` the lines meant to show while it runs; `blender_run_script`'s description says so). The raw `BLENDER_RENDER {...}` line and `Blender quit` are not shown as status; after a render the last line is `Rendered <file>`. The last line is always announced.
- **Pictures.** The finished render is sent as a JPEG (the `file` of the `BLENDER_RENDER` line, scaled to fit 1280x720
  and shrunk until it is under the call's frame limit) with `collhive-stream frame` (a transparent render is composited over mid-grey first), so the last picture kept
  with the answer is the render. `.exr` renders, which a picture library cannot read, send none.
  **Previews while the render builds up are not sent**, because headless Blender gives no cheap way to get them:
  Cycles reports no sample or tile callback to Python in background mode (`bpy.app.handlers` has
  `render_pre`, `render_post`, `render_stats` and the like, none that hands over the partial image), reading
  the "Render Result" image from another thread while Cycles writes it is not safe, and the one
  dependable way, rendering again at growing sample counts, costs at least twice the CPU time on a sandbox
  with one CPU. `blender_run_script` sends no picture (the wrapper only looks for `BLENDER_RENDER` in `blender_render`; what a script produces is its own business).
- **Not verified.** This definition was tested against a fake Blender that prints Cycles-style progress
  lines (`tests/test_blender_live_view.py`), not against Blender 5.2.3 itself. The progress parser follows the
  format `Fra:1 Mem:... | Time:... | Remaining:... | ... | Sample 3/32`; a line in another shape is shown as it is
  (cut at 200 characters). It also relies on Blender flushing its progress to a pipe as it prints it; if it
  does not, the lines arrive late and in groups, and the render is unaffected.

## Tools

- `blender_info(blend)`: scenes, cameras, lights, objects, materials as one line of JSON (read-only).
- `blender_render(blend, frame, engine, samples, width, height, output, denoise)`: one frame with Cycles or Workbench, up to an hour.
- `blender_run_script(script_path, blend, save)`: a bpy script with the extensions enabled, up to an hour, optionally saving the file afterwards (`BLENDER_SAVED <path>` confirms it; a script that calls `sys.exit()` is not saved).

The exec tool stays on for quick commands (it stops after 5 minutes). Animations and other long work
belong in `blender_run_script`.

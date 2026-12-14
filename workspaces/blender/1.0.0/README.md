# Blender rendering workspace

Debian trixie's `blender` package (4.3.2) running headless in a CollHive execution environment, with
Python 3.13 and numpy, pillow, scipy and trimesh. A session keeps `/work` between calls, so a scene is
built, rendered and refined over several turns. Files written to `/work/out` are sent to the employee.

## Limits (measured in a real CollHive sandbox: 1 CPU, 2 GiB, read-only root, no network)

| What | Result |
|---|---|
| Cycles (CPU), 640x360, 32 samples, simple scene | about 26 s |
| Cycles (CPU), 1280x720, 64 samples, same scene | about 190 s |
| Workbench, 640x360 | about 6 s |
| EEVEE (software OpenGL), 640x360, 16 samples (not in `blender_render`) | about 85 s, nearly all of it shader compilation; about 1.9 GiB |

- **CPU only.** Cycles runs on the one CPU; keep scenes and samples small and preview first.
- **No denoising.** Debian's build has no OpenImageDenoise, so the render tools turn it off.
- **EEVEE** works through Mesa's software OpenGL (`libegl1`, `libgl1-mesa-dri`, `libglx-mesa0`) but its
  first render in a session compiles shaders on the CPU, takes 2 minutes or more and about 1.9 GiB, the
  whole memory (a render with files in `/work` was killed, exit code 137). So `blender_render` offers
  Cycles and Workbench only; EEVEE stays reachable from `blender_run_script` for simple scenes.
- **Memory.** `/work` and `/tmp` are memory-backed and count against the same 2 GiB; delivered files stay
  in `/work/out/.delivered`. Renders are capped at 4096 per side and 8.4 megapixels (3840x2160).
- **Add-ons:** only what the package ships (glTF, FBX, BVH, SVG, UV layout, pose library, enabled;
  rigify, node_wrangler and copy_global_transform, off). USD and Alembic are not in this build.
  Extensions from extensions.blender.org are not installed.
- **Python libraries:** Blender finds the CollHive venv (`/opt/collhive/python`) through `python3` on the
  sandbox `PATH`, so `import trimesh` works in `blender -b --python ...` with no extra setup. A command that
  runs with a `PATH` lacking the venv would not see them.

## Tools

- `blender_info(blend)`: scenes, cameras, lights, objects, materials as one line of JSON (read-only).
- `blender_render(blend, frame, engine, samples, width, height, output)`: one frame with Cycles or Workbench, up to an hour.
- `blender_run_script(script_path, blend, save)`: a bpy script, up to an hour, optionally saving the file afterwards (`BLENDER_SAVED <path>` confirms it; a script that calls `sys.exit()` is not saved).

The exec tool stays on for quick commands (it stops after 5 minutes). Animations and other long work
belong in `blender_run_script`.

---
name: cloud-render
description: Edit locally, push to GitHub, render on a free Colab T4 — never render heavy jobs on the weak local PC.
---

# Cloud Render Workflow

Applies whenever the task involves Remotion, Three.js/WebGL captures,
FFmpeg encodes, Blender, or any render heavier than a still preview.

## Rules

1. **Local machine = code only.** Edit files and run cheap checks
   (lint, unit tests, `tsc --noEmit`) locally. Never run a full render
   locally if `LOCAL_SAFE_MODE` / `BLOCKED_NO_GPU` is reported.
2. **Push before rendering.** Use the `git_sync` plugin
   (`git_push_changes`) so Colab renders the exact committed code —
   include a clear commit message describing the scene change.
3. **Prepare the Colab job.** Use the `colab_offload` plugin
   (`prepare_colab_render`) with the entry file, composition id and
   output name; it writes `render_colab.ipynb` and prints the exact
   one-line command rendering to
   `/content/drive/MyDrive/roblox-renders/`.
4. **In Colab**, open `render_colab.ipynb` on a **T4 GPU runtime**,
   run all cells (Drive is mounted automatically), and let
   `nvidia-smi` unlock `--gl=angle` rendering there.
5. **Report back** the comp id, output file name in Drive, and the
   commit hash that was rendered, so renders are reproducible.

## Priority

This skill overrides any impulse to "just render it here quickly".
If no GPU is present, the safety guard will block the command anyway —
follow steps 2–3 instead of retrying locally.

---
name: roblox-qa
description: QA every Roblox/3D scene change with a 30-frame low-res preview and frame extraction before any full 1080p render.
---

# Roblox QA Gate

Applies to Roblox scenes, Three.js/WebGL stages, and any 3D animation
change (camera, lighting, materials, character/rig, Blender exports
consumed by the scene).

## Required checks before a full render

1. **30-frame smoke preview first** (in Colab T4 / `CLOUD_GPU_MODE`):

   ```bash
   npx remotion render <entry> <composition> preview.mp4 \
     --frames=0-30 --gl=angle --scale=0.5
   ```

   Never start with a full-length, full-res render.

2. **Extract and inspect frames** with FFmpeg:

   ```bash
   ffmpeg -i preview.mp4 -vf "select='eq(n\,0)+eq(n\,15)+eq(n\,29)'" \
     -vsync vfr qa_frame_%02d.png
   ```

   Visually check the extracted frames: framing/camera, inverted or
   missing geometry, black frames, lighting blow-out, z-fighting,
   T-poses / broken rigs, clipped text/UI overlays.

3. **Only then** approve the full 1080p render via the
   `cloud-render` skill (git push → Colab T4 → Drive output).

4. **Report QA results** in the reply: frames checked, defects found,
   and whether the full render was approved or sent back for fixes.
   A failed QA gate means fix-and-re-preview, not render-anyway.

---
name: blender-roblox
description: Inspect .blend scenes, convert them to FBX/GLB/OBJ for Roblox Studio, and validate meshes before import — conversion is cheap local work; rendering is not.
---

# Blender → Roblox Asset Pipeline

Applies whenever the task touches Blender scenes, Roblox meshes,
MeshParts, or 3D asset import (`.blend`, `.fbx`, `.obj`, `.glb`).

## Workflow (use the `blender_roblox` plugin tools)

1. **Inspect before converting.** `inspect_blend_file` what objects,
   materials, modifiers and actions a `.blend` contains — never guess
   scene contents. Apply destructive modifiers in Blender first if the
   export must match the viewport exactly.
2. **Convert headlessly.** `convert_blend_file` exports without ever
   rendering (rendering stays blocked locally by the safety guard):
   - `fbx` (default) — Roblox Studio MeshPart / Import 3D target.
   - `obj` — plain triangle mesh; follow with
     `convert_obj_for_roblox` for scaling + guaranteed triangulation.
   - `glb` — Three.js/web pipelines and quick mesh reports.
3. **Validate the output.** `inspect_mesh_file` the result: watch for
   missing UVs/normals, degenerate faces, and excessive triangle
   counts (add a lower-poly LOD for big props rather than importing
   100k+ tris). Fix problems in Blender and re-export — don't hand-edit
   binary meshes.
4. **Import & QA in Roblox.** Import via Studio Asset Manager, then
   follow `roblox-qa`: 30-frame low-res preview + frame extraction
   before any full 1080p render via `cloud-render`.

## Rules

- Conversion/inspection is cheap CPU work and may run locally even
  without a GPU; **renders never do** (Colab T4 only).
- If Blender is not installed, say so plainly, point at
  `BLENDER_PATH` / installing Blender / Colab, and still offer the
  pure-Python tools (`inspect_mesh_file`, `convert_obj_for_roblox`)
  on existing `.obj`/`.glb` files.
- Report triangle counts, materials and dimensions back to the user
  with every conversion so asset budgets stay visible.

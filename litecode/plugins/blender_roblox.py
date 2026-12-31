"""Plugin: Blender → Roblox asset pipeline.

Tools (all stdlib-only at import time; Blender is shelled out to only
when present):

* ``inspect_mesh_file(path)`` — stats for ``.obj`` (vertices, tris,
  UVs/normals, materials, bounds, degenerate faces) and ``.glb``
  (parses the JSON chunk: meshes/nodes/materials/accessors), plus
  basic info for ``.gltf``/``.fbx``.
* ``inspect_blend_file(blend_path)`` — object/material/modifier dump
  via headless Blender when available; header/size fallback + install
  guidance when it is not.
* ``convert_blend_file(blend_path, output_path, model_format)`` —
  headless Blender export to ``glb`` / ``fbx`` / ``obj`` (NO rendering
  is ever invoked, so this is safe, cheap work for a weak laptop —
  unlike the renders the safety guard blocks). Roblox Studio imports
  FBX/OBJ meshes natively; use ``glb`` for web/Three.js pipelines.
* ``convert_obj_for_roblox(input_path, output_path, scale)`` — pure
  Python OBJ cleanup: uniform scale + fan triangulation, preserving
  ``v/vt/vn`` indices, so a quad-heavy Blender OBJ becomes a clean
  triangle mesh Roblox importing accepts.

Set ``BLENDER_PATH`` to override Blender discovery.
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

_FORMATS = {"glb": ".glb", "fbx": ".fbx", "obj": ".obj"}


# --------------------------------------------------------------------------
# Pure-Python mesh inspection
# --------------------------------------------------------------------------
def _face_indices(token: str) -> list[int]:
    """'3/1/2' -> vertex index 3 (handles v, v/vt, v/vt/vn, v//vn)."""
    try:
        return int(token.split("/")[0])
    except ValueError:
        return 0


def inspect_obj(path: Path) -> dict:
    verts: list[tuple[float, float, float]] = []
    texcoords = normals = tris = quads = polys = 0
    poly_sizes: list[int] = []
    degenerate = missing_uv = missing_normals = 0
    materials: set[str] = set()
    objects: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("v "):
            parts = line.split()
            if len(parts) >= 4:
                verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
        elif line.startswith("vt "):
            texcoords += 1
        elif line.startswith("vn "):
            normals += 1
        elif line.startswith("usemtl "):
            materials.add(line.split(None, 1)[1].strip())
        elif line.startswith(("o ", "g ")):
            objects.add(line.split(None, 1)[1].strip())
        elif line.startswith("f "):
            tokens = line.split()[1:]
            if len(tokens) < 3:
                continue
            polys += 1
            poly_sizes.append(len(tokens))
            if len(tokens) == 3:
                tris += 1
            elif len(tokens) == 4:
                quads += 1
            idx = [_face_indices(t) for t in tokens]
            if len(set(idx)) != len(idx):
                degenerate += 1
            for tok in tokens:
                segs = tok.split("/")
                if len(segs) < 2 or not segs[1]:
                    missing_uv += 1
                if len(segs) < 3 or not segs[2]:
                    missing_normals += 1
    # Fan triangulation: an n-gon becomes (n-2) triangles.
    tri_total = sum(max(0, n - 2) for n in poly_sizes)
    if verts:
        mins = [min(v[i] for v in verts) for i in range(3)]
        maxs = [max(v[i] for v in verts) for i in range(3)]
        dims = [round(maxs[i] - mins[i], 4) for i in range(3)]
    else:
        mins = maxs = dims = [0, 0, 0]
    return {
        "format": "obj",
        "vertices": len(verts),
        "texcoords": texcoords,
        "normals": normals,
        "faces": polys,
        "triangles_estimate": tri_total,
        "materials": sorted(materials),
        "objects": sorted(objects),
        "bounds_min": [round(v, 4) for v in mins],
        "bounds_max": [round(v, 4) for v in maxs],
        "dimensions": dims,
        "degenerate_faces": degenerate,
        "face_corners_without_uv": missing_uv,
        "face_corners_without_normals": missing_normals,
    }


def inspect_glb(path: Path) -> dict:
    data = path.read_bytes()
    info: dict = {"format": "glb", "size_bytes": len(data)}
    if len(data) < 20 or data[:4] != b"glTF":
        info["error"] = "not a valid GLB (bad magic)"
        return info
    # GLB: 12-byte header, then chunks of (length u32, type u32, payload).
    chunk_len, chunk_type = struct.unpack_from("<II", data, 12)
    if chunk_type != 0x4E4F534A:  # 'JSON'
        info["error"] = "first GLB chunk is not JSON"
        return info
    try:
        gltf = json.loads(data[20:20 + chunk_len].decode("utf-8"))
    except Exception as exc:
        info["error"] = f"cannot parse GLB JSON chunk: {exc}"
        return info
    accessors = gltf.get("accessors", [])
    positions = [a.get("count", 0) for a in accessors if a.get("type") == "VEC3"]
    info.update({
        "meshes": len(gltf.get("meshes", [])),
        "nodes": len(gltf.get("nodes", [])),
        "materials": len(gltf.get("materials", [])),
        "animations": len(gltf.get("animations", [])),
        "accessor_vertex_counts": positions,
        "asset_version": (gltf.get("asset") or {}).get("version"),
    })
    return info


def inspect_mesh_file(path: str) -> str:
    """Inspect a .obj/.glb/.gltf/.fbx mesh file and return a text report."""
    p = Path(path)
    if not p.is_file():
        return f"ERROR: file not found: {path}"
    suffix = p.suffix.lower()
    try:
        if suffix == ".obj":
            info = inspect_obj(p)
        elif suffix == ".glb":
            info = inspect_glb(p)
        elif suffix in (".gltf", ".fbx"):
            info = {"format": suffix.lstrip("."), "size_bytes": p.stat().st_size,
                    "note": "use inspect_blend_file/convert_blend_file (Blender) "
                            "for a deep report on this format"}
        else:
            return (f"ERROR: unsupported mesh format {suffix!r} for {path}. "
                    "Supported: .obj, .glb (inspect); .blend (convert).")
    except Exception as exc:
        return f"ERROR: cannot inspect {path}: {type(exc).__name__}: {exc}"

    lines = [f"Mesh report for {p} ({info.get('format')}, {p.stat().st_size} bytes):"]
    for key, value in info.items():
        if key == "format":
            continue
        lines.append(f"  {key}: {value}")
    warnings = []
    if info.get("format") == "obj":
        if info["face_corners_without_uv"]:
            warnings.append(f"{info['face_corners_without_uv']} face corners lack UVs "
                            "(Roblox texture import will suffer)")
        if info["face_corners_without_normals"]:
            warnings.append(f"{info['face_corners_without_normals']} face corners lack "
                            "normals (shading may look flat/wrong)")
        if info["degenerate_faces"]:
            warnings.append(f"{info['degenerate_faces']} degenerate face(s) — delete "
                            "loose/duplicate geometry in Blender before importing")
        if info.get("triangles_estimate", 0) > 100_000:
            warnings.append(f"high triangle estimate ({info['triangles_estimate']:,}) — "
                            "consider a lower-poly LOD for Roblox")
    lines.extend(f"  WARNING: {w}" for w in warnings)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Pure-Python OBJ → Roblox-friendly OBJ
# --------------------------------------------------------------------------
def convert_obj_for_roblox(input_path: str, output_path: str, scale: float = 1.0) -> str:
    """Scale an OBJ uniformly and triangulate polygon faces for Roblox import."""
    src, dst = Path(input_path), Path(output_path)
    if not src.is_file():
        return f"ERROR: file not found: {input_path}"
    if src.suffix.lower() != ".obj":
        return f"ERROR: convert_obj_for_roblox expects .obj input, got {src.suffix!r}"
    try:
        scale_f = float(scale)
    except (TypeError, ValueError):
        return f"ERROR: scale must be a number, got {scale!r}"
    if scale_f <= 0:
        return "ERROR: scale must be > 0"
    out_lines: list[str] = []
    n_verts = n_faces_in = n_faces_out = 0
    for line in src.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("v "):
            parts = line.split()
            if len(parts) >= 4:
                x, y, z = (float(parts[1]) * scale_f, float(parts[2]) * scale_f,
                           float(parts[3]) * scale_f)
                out_lines.append(f"v {x:.6g} {y:.6g} {z:.6g}")
                n_verts += 1
            else:
                out_lines.append(line)
        elif line.startswith("f "):
            tokens = line.split()[1:]
            if len(tokens) >= 3:
                n_faces_in += 1
                for i in range(1, len(tokens) - 1):  # fan triangulation
                    out_lines.append(f"f {tokens[0]} {tokens[i]} {tokens[i + 1]}")
                    n_faces_out += 1
            else:
                out_lines.append(line)
        else:
            out_lines.append(line)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    except OSError as exc:
        return f"ERROR: cannot write {output_path}: {exc}"
    return (f"Converted {src} -> {dst} (scale={scale_f:g}, {n_verts} vertices, "
            f"{n_faces_in} faces triangulated to {n_faces_out} triangles).\n"
            f"Import {dst.name} into Roblox Studio via the Asset Manager / "
            "Avatar ▸ Import 3D, or upload as a MeshPart.")


# --------------------------------------------------------------------------
# Blender (headless, no rendering)
# --------------------------------------------------------------------------
def _find_blender() -> str | None:
    import os
    return os.environ.get("BLENDER_PATH") or shutil.which("blender")


def _run_blender_script(blend_path: Path, script: str, extra_args: list[str],
                        timeout: int = 300) -> tuple[int, str]:
    blender = _find_blender()
    if not blender:
        return 127, ("Blender not found. Install Blender (blender.org) or set "
                     "BLENDER_PATH, or run this step inside Google Colab where "
                     "you can `apt-get install blender`. Pure-Python tools "
                     "(inspect_mesh_file / convert_obj_for_roblox) still work.")
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False,
                                     encoding="utf-8") as fh:
        fh.write(script)
        script_path = fh.name
    try:
        proc = subprocess.run(
            [blender, "-b", str(blend_path), "--python", script_path, "--",
             *extra_args],
            capture_output=True, text=True, timeout=timeout)
        return proc.returncode, (proc.stdout + proc.stderr)[-8000:]
    except subprocess.TimeoutExpired:
        return 124, f"Blender timed out after {timeout}s"
    except Exception as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    finally:
        Path(script_path).unlink(missing_ok=True)


_INSPECT_SCRIPT = r'''
import bpy, json
report = {"objects": [], "materials": set(), "actions": set(), "meshes": 0}
for obj in bpy.data.objects:
    entry = {"name": obj.name, "type": obj.type,
             "dimensions": [round(float(d), 4) for d in obj.dimensions],
             "parent": obj.parent.name if obj.parent else None,
             "modifiers": [m.type for m in obj.modifiers]}
    if obj.type == "MESH":
        report["meshes"] += 1
        mats = [s.material.name if s.material else None for s in obj.material_slots]
        entry["materials"] = mats
        entry["vertices"] = len(obj.data.vertices)
        entry["polygons"] = len(obj.data.polygons)
        report["materials"].update(m for m in mats if m)
    if obj.animation_data and obj.animation_data.action:
        report["actions"].add(obj.animation_data.action.name)
    report["objects"].append(entry)
report["materials"] = sorted(report["materials"])
report["actions"] = sorted(report["actions"])
print("LITECODE_BLEND_REPORT=" + json.dumps(report))
'''


def inspect_blend_file(blend_path: str) -> str:
    """Report objects/materials/modifiers/actions/animation in a .blend file."""
    p = Path(blend_path)
    if not p.is_file():
        return f"ERROR: file not found: {blend_path}"
    if p.suffix.lower() != ".blend":
        return f"ERROR: inspect_blend_file expects .blend, got {p.suffix!r}"
    lines = [f"Blend report for {p} ({p.stat().st_size} bytes):"]
    try:
        header = p.read_bytes()[:12]
        if header.startswith(b"BLENDER"):
            lines.append(f"  blender file version: {header[7:10].decode(errors='replace')}")
    except OSError:
        pass
    if not _find_blender():
        lines.append("  deep inspection unavailable: " + _run_blender_script(p, "", [])[1])
        return "\n".join(lines)
    rc, out = _run_blender_script(p, _INSPECT_SCRIPT, [])
    marker = "LITECODE_BLEND_REPORT="
    if rc != 0 or marker not in out:
        lines.append(f"  ERROR: Blender inspection failed (rc={rc}):\n{out[-1500:]}")
        return "\n".join(lines)
    report = json.loads(out[out.index(marker) + len(marker):].splitlines()[0])
    lines.append(f"  objects: {len(report['objects'])} (meshes: {report['meshes']})")
    lines.append(f"  materials: {', '.join(report['materials']) or '(none)'}")
    lines.append(f"  actions: {', '.join(report['actions']) or '(none)'}")
    for obj in report["objects"][:50]:
        extra = ""
        if obj["type"] == "MESH":
            extra = (f" verts={obj.get('vertices')} polys={obj.get('polygons')}"
                     f" mats={obj.get('materials')}")
        mods = f" modifiers={obj['modifiers']}" if obj["modifiers"] else ""
        lines.append(f"  - {obj['name']} [{obj['type']}] dims={obj['dimensions']}{extra}{mods}")
    if len(report["objects"]) > 50:
        lines.append(f"  … ({len(report['objects']) - 50} more objects)")
    return "\n".join(lines)


_EXPORT_SCRIPT = r'''
import bpy, sys
argv = sys.argv[sys.argv.index("--") + 1:]
filepath, fmt = argv[0], argv[1]
if fmt == "glb":
    bpy.ops.export_scene.gltf(filepath=filepath, export_format="GLB")
elif fmt == "fbx":
    bpy.ops.export_scene.fbx(filepath=filepath, use_selection=False,
                             global_scale=1.0, apply_scale_options="FBX_SCALE_UNITS",
                             axis_forward="-Z", axis_up="Y", bake_anim=False)
elif fmt == "obj":
    try:
        bpy.ops.wm.obj_export(filepath=filepath, export_selected_objects=False,
                              apply_modifiers=True)
    except Exception:
        bpy.ops.export_scene.obj(filepath=filepath, use_selection=False,
                                 use_mesh_modifiers=True)
print("LITECODE_EXPORT_OK " + filepath)
'''


def convert_blend_file(blend_path: str, output_path: str,
                       model_format: str = "fbx") -> str:
    """Export a .blend to glb/fbx/obj headlessly (no rendering involved).

    Default ``fbx``: Roblox Studio imports FBX meshes directly.
    Use ``glb`` for Three.js/web, ``obj`` for a plain triangle mesh.
    """
    src = Path(blend_path)
    if not src.is_file():
        return f"ERROR: file not found: {blend_path}"
    if src.suffix.lower() != ".blend":
        return f"ERROR: convert_blend_file expects .blend input, got {src.suffix!r}"
    fmt = (model_format or "fbx").lower().lstrip(".")
    if fmt not in _FORMATS:
        return f"ERROR: model_format must be one of {sorted(_FORMATS)}, got {model_format!r}"
    dst = Path(output_path)
    if dst.suffix.lower() != _FORMATS[fmt]:
        dst = dst.with_suffix(_FORMATS[fmt])
    if not _find_blender():
        return ("ERROR: " + _run_blender_script(src, "", [])[1]
                + " Tip: inspect_mesh_file/convert_obj_for_roblox work on an "
                  "exported .obj/.glb without Blender.")
    rc, out = _run_blender_script(src, _EXPORT_SCRIPT, [str(dst), fmt])
    if rc != 0 or not dst.is_file() or dst.stat().st_size == 0:
        return f"ERROR: Blender export failed (rc={rc}):\n{out[-1500:]}"
    summary = (f"Exported {src.name} -> {dst} ({fmt}, "
               f"{dst.stat().st_size} bytes) via headless Blender (no render).\n")
    if fmt in ("obj", "glb"):
        summary += inspect_mesh_file(str(dst))
    else:
        summary += ("Next: import this .fbx in Roblox Studio "
                    "(Asset Manager ▸ Import 3D / MeshPart), then run the "
                    "30-frame roblox-qa preview before any full render.")
    return summary


def register_tools():
    return [inspect_mesh_file, inspect_blend_file, convert_blend_file,
            convert_obj_for_roblox]

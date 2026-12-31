"""Git-independent checkpoints — snapshot files before the agent changes them.

Each checkpoint lives at ``<workspace>/.litecode/checkpoints/<id>/``
with a ``manifest.json`` plus copies of the affected files under
``files/``. Restoring copies them back (and deletes files that did
not exist when the checkpoint was taken). Paths are always confined
to the workspace.
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path


def checkpoints_dir(workspace: str | Path) -> Path:
    return Path(workspace) / ".litecode" / "checkpoints"


def _safe_rel(workspace: Path, rel: str | Path) -> Path | None:
    root = Path(workspace).resolve()
    candidate = Path(rel)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def create_checkpoint(workspace: str | Path, rel_paths, label: str = "pre-change") -> dict | None:
    """Snapshot the given workspace-relative (or absolute-in-workspace) files."""
    root = Path(workspace).resolve()
    files = []
    targets: list[tuple[Path, str]] = []
    for raw in rel_paths or []:
        if not raw:
            continue
        full = _safe_rel(root, raw)
        if full is None or full == root:
            continue
        rel = full.relative_to(root).as_posix()
        targets.append((full, rel))
    if not targets:
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    ckpt_id = stamp
    dest_root = checkpoints_dir(root) / ckpt_id
    counter = 2
    while dest_root.exists():
        ckpt_id = f"{stamp}-{counter}"
        dest_root = checkpoints_dir(root) / ckpt_id
        counter += 1
    dest_root.mkdir(parents=True, exist_ok=True)
    for full, rel in targets:
        existed = full.is_file()
        backup_rel = ""
        if existed:
            backup = dest_root / "files" / rel
            backup.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(full, backup)
                backup_rel = (Path("files") / rel).as_posix()
            except OSError:
                existed = False
        files.append({"path": rel, "existed": existed, "backup": backup_rel})
    manifest = {
        "id": ckpt_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "label": label,
        "files": files,
    }
    (dest_root / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def list_checkpoints(workspace: str | Path) -> list[dict]:
    root = checkpoints_dir(workspace)
    if not root.is_dir():
        return []
    out = []
    for manifest_path in sorted(root.glob("*/manifest.json"), reverse=True):
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({"id": data.get("id", manifest_path.parent.name),
                    "created_at": data.get("created_at", ""),
                    "label": data.get("label", ""),
                    "files": [f.get("path", "") for f in data.get("files", [])]})
    return out


def restore_checkpoint(workspace: str | Path, checkpoint_id: str) -> dict:
    root = Path(workspace).resolve()
    # Keep the id a single path component (no traversal out of the store).
    safe_id = Path(str(checkpoint_id)).name
    if not safe_id or safe_id in (".", ".."):
        raise ValueError(f"invalid checkpoint id: {checkpoint_id!r}")
    dest_root = checkpoints_dir(root) / safe_id
    manifest_path = dest_root / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"unknown checkpoint: {checkpoint_id!r}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    restored, removed = [], []
    for entry in manifest.get("files", []):
        rel = entry.get("path", "")
        target = _safe_rel(root, rel)
        if target is None:
            continue
        if entry.get("existed") and entry.get("backup"):
            backup = dest_root / entry["backup"]
            if backup.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup, target)
                restored.append(rel)
        elif not entry.get("existed"):
            if target.is_file():
                target.unlink()
                removed.append(rel)
    return {"id": safe_id, "restored": restored, "removed": removed}

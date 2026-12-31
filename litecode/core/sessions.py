"""Session manager store — named, resumable conversations per workspace.

Sessions live in ``<workspace>/.litecode/sessions/<slug>.json``. Each file
stores the display title, enabled metadata, and the full message list
(system prompts are regenerated on load, so provider/skill changes in a
new server process still apply). ``current`` is the autosaved session.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path


def sessions_dir(workspace: str | Path) -> Path:
    return Path(workspace) / ".litecode" / "sessions"


def slugify_session(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")
    return (slug or "session")[:60].strip("-") or "session"


def _file_for(workspace: str | Path, name: str) -> Path:
    return sessions_dir(workspace) / f"{slugify_session(name)}.json"


def save_session(workspace: str | Path, name: str, messages: list,
                 title: str | None = None) -> dict:
    slug = slugify_session(name)
    # Keep JSON-serialisable copies only (tool_calls etc. are dicts already).
    clean = []
    for msg in messages or []:
        if isinstance(msg, dict) and msg.get("role") != "system":
            clean.append(dict(msg))
    existing = load_session(workspace, slug) or {}
    old_title = str(existing.get("title") or "").strip()
    if title and slugify_session(title) != slug:
        eff_title = title.strip()
    elif old_title and old_title != slug:
        eff_title = old_title  # autosave passes the slug; keep a custom title
    else:
        eff_title = (title or slug).strip() or slug
    data = {
        "name": slug,
        "title": eff_title,
        "pinned": bool(existing.get("pinned")),
        "archived": bool(existing.get("archived")),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "messages": clean,
    }
    path = _file_for(workspace, slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")
    return {"name": slug, "title": data["title"],
            "updated_at": data["updated_at"], "messages": len(clean),
            "pinned": data["pinned"], "archived": data["archived"]}


def load_session(workspace: str | Path, name: str) -> dict | None:
    path = _file_for(workspace, name)
    if not path.is_file():
        # Allow passing the slug of an autosaved "current" session too.
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def list_sessions(workspace: str | Path) -> list[dict]:
    root = sessions_dir(workspace)
    if not root.is_dir():
        return []
    out = []
    for path in sorted(root.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.append({
            "name": data.get("name", path.stem),
            "title": data.get("title", path.stem),
            "updated_at": data.get("updated_at", ""),
            "messages": len(data.get("messages") or []),
            "pinned": bool(data.get("pinned")),
            "archived": bool(data.get("archived")),
        })
    out.sort(key=lambda s: s["updated_at"], reverse=True)
    return out


def delete_session(workspace: str | Path, name: str) -> bool:
    path = _file_for(workspace, name)
    if path.is_file():
        path.unlink()
        return True
    return False


def update_session_meta(workspace: str | Path, name: str, title: str | None = None,
                        pinned: bool | None = None, archived: bool | None = None) -> dict | None:
    """Rename / pin / unpin / archive / unarchive without touching messages."""
    path = _file_for(workspace, name)
    data = load_session(workspace, name)
    if data is None:
        return None
    if title is not None and str(title).strip():
        data["title"] = str(title).strip()[:120]
    if pinned is not None:
        data["pinned"] = bool(pinned)
    if archived is not None:
        data["archived"] = bool(archived)
    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    path.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")
    return {"name": data.get("name", path.stem), "title": data.get("title", path.stem),
            "updated_at": data["updated_at"],
            "messages": len(data.get("messages") or []),
            "pinned": bool(data.get("pinned")),
            "archived": bool(data.get("archived"))}

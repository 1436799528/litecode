"""Skill manager plugin — let the agent save portable skills itself.

Tools:
  * ``list_saved_skills``  — skills visible now (workspace + global + bundled)
  * ``save_skill``         — write SKILL.md into this workspace's
    ``.agents/skills/`` (default) or globally (``~/.litecode/skills/``,
    reusable in every workspace). After saving, tell the user it is
    active from the next reload / new workspace.
  * ``export_skill``       — download one skill as a single ``.md`` file
    or a ``.zip`` folder archive into ``.litecode/skill-exports/``.
  * ``import_skill``       — import a ``.md`` file or skill folder from a
    local path into the workspace (or global scope).

The same operations exist in the Web UI drawer (Skills section) and as
CLI slash commands (``/skill save|export|import``).
"""
from __future__ import annotations

from pathlib import Path

from core.skill_portability import (  # noqa: E402
    export_skill as _export_skill,
    import_skill_from_path,
    list_skill_records,
    save_skill as _save_skill,
)


def list_saved_skills() -> str:
    """List skills LiteCode can load in the current directory (workspace, global, bundled)."""
    records = list_skill_records(Path.cwd())
    if not records:
        return "No skills found. Use save_skill to create one."
    lines = [f"{len(records)} skill(s) visible from {Path.cwd()}:"]
    for rec in records:
        lines.append(f"  - {rec['name']} [{rec['scope']}] — {rec['description']}")
        lines.append(f"    {rec['path']}")
    return "\n".join(lines)


def save_skill(name: str, instructions: str, description: str = "",
               scope: str = "workspace") -> str:
    """Save a reusable skill as SKILL.md in this workspace (scope='workspace') or globally for all workspaces (scope='global')."""
    try:
        record = _save_skill(Path.cwd(), name=name, description=description,
                             instructions=instructions, scope=scope)
    except (ValueError, OSError) as exc:
        return f"ERROR: could not save skill {name!r}: {exc}"
    where = ("~/.litecode/skills (every workspace)" if record["scope"] == "global"
             else f"{Path.cwd() / '.agents' / 'skills'} (this workspace)")
    return (f"Saved skill {record['name']!r} to {record['path']} (scope: {where}). "
            f"It loads on the next workspace switch/reload and can be exported "
            f"with export_skill or /skill export {record['name']}.")


def export_skill(name: str, format: str = "file", output_dir: str = "") -> str:
    """Export a skill to a single .md file (format='file') or a .zip folder (format='folder') under .litecode/skill-exports/."""
    try:
        filename, data, _ctype = _export_skill(Path.cwd(), name, fmt=format)
    except (ValueError, OSError) as exc:
        return f"ERROR: could not export skill {name!r}: {exc}"
    dest_dir = Path(output_dir).expanduser() if output_dir else \
        Path.cwd() / ".litecode" / "skill-exports"
    if not dest_dir.is_absolute():
        dest_dir = Path.cwd() / dest_dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    dest.write_bytes(data)
    return f"Exported skill {name!r} → {dest} ({len(data):,} bytes). Import it elsewhere with import_skill."


def import_skill(path: str, scope: str = "workspace") -> str:
    """Import a skill from a local .md file or folder (containing SKILL.md / skill subfolders) into this workspace or globally."""
    try:
        records = import_skill_from_path(Path.cwd(), path, scope=scope)
    except (ValueError, OSError) as exc:
        return f"ERROR: could not import skill from {path!r}: {exc}"
    names = ", ".join(r["name"] for r in records)
    return f"Imported skill(s) {names} into scope={scope}: " + \
        "; ".join(r["path"] for r in records)


def register_tools():
    return [list_saved_skills, save_skill, export_skill, import_skill]

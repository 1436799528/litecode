"""Portable skills — save, export, import (reuse a skill in any workspace).

A skill is a ``SKILL.md`` file. Three homes are supported:

* **workspace** — ``<workspace>/.agents/skills/<slug>/SKILL.md``
  (travels with the project; push it to GitHub / sync it via Drive),
* **global** — ``~/.litecode/skills/<slug>/SKILL.md``
  (available in *every* workspace on this PC),
* **file / folder exports** — a single ``<slug>.md`` file, or a
  ``<slug>.zip`` containing ``<slug>/SKILL.md``, that can be carried to
  another PC/workspace and imported back with :func:`import_skill_data`
  or :func:`import_skill_from_path`.
"""
from __future__ import annotations

import io
import os
import re
import zipfile
from pathlib import Path

from core.skill_loader import Skill, _parse, load_skills

_MAX_SKILL_BYTES = 1_000_000
_MAX_ZIP_TOTAL = 5_000_000
_MAX_ZIP_FILES = 50


def litecode_home() -> Path:
    return Path(os.environ.get("LITECODE_HOME") or Path.home() / ".litecode").expanduser()


def global_skills_dir() -> Path:
    return litecode_home() / "skills"


def workspace_skills_dir(workspace: str | Path) -> Path:
    return Path(workspace) / ".agents" / "skills"


def _root_for_scope(workspace: str | Path, scope: str = "workspace") -> Path:
    scope = (scope or "workspace").strip().lower()
    if scope in ("global", "all", "user", "home"):
        return global_skills_dir()
    if scope in ("workspace", "local", "current", "project"):
        return workspace_skills_dir(workspace)
    raise ValueError(f"unknown skill scope {scope!r} (use 'workspace' or 'global')")


def slugify_skill_name(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")
    return (slug or "skill")[:60].strip("-") or "skill"


def parse_skill_text(text: str, fallback: str = "skill") -> tuple[str, str]:
    """Return (name, description) from SKILL.md front-matter."""
    name, description = fallback, ""
    lines = str(text or "").splitlines()
    if lines and lines[0].strip() == "---":
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if ":" in line:
                key, _, val = line.partition(":")
                if key.strip() == "name" and val.strip():
                    name = val.strip()
                elif key.strip() == "description":
                    description = val.strip()
    return name, description


def _strip_frontmatter(text: str) -> str:
    lines = str(text or "").splitlines()
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                return "\n".join(lines[idx + 1:]).strip()
    return str(text or "").strip()


def _first_description(body: str) -> str:
    for line in body.splitlines():
        s = line.strip().lstrip("#").strip()
        if s and ":" not in s:
            return s[:160]
    return ""


def save_skill(workspace: str | Path, name: str = "", description: str = "",
               instructions: str = "", content: str = "",
               scope: str = "workspace") -> dict:
    """Save a skill (workspace folder by default, or global ``~/.litecode``)."""
    raw = str(content or instructions or "").strip()
    if not raw:
        raise ValueError("skill instructions/content are required")
    parsed_name, parsed_desc = parse_skill_text(raw, fallback=name or "skill")
    slug = slugify_skill_name(name or parsed_name)
    body = _strip_frontmatter(raw)
    if not body:
        raise ValueError("skill body is empty after front-matter")
    desc = (description or parsed_desc or _first_description(body)).strip()
    md = f"---\nname: {slug}\ndescription: {desc}\n---\n\n{body}\n"
    path = _root_for_scope(workspace, scope) / slug / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(md, encoding="utf-8")
    return {"name": slug, "slug": slug, "description": desc,
            "path": str(path), "scope": ("global" if _root_for_scope(workspace, scope) == global_skills_dir()
                                          else "workspace"),
            "content": md}


def _scope_for_path(path: Path, workspace: str | Path) -> str:
    try:
        path.resolve().relative_to(global_skills_dir().resolve())
        return "global"
    except ValueError:
        pass
    try:
        path.resolve().relative_to(Path(workspace).resolve() / ".agents" / "skills")
        return "workspace"
    except ValueError:
        return "bundled"


def list_skill_records(workspace: str | Path) -> list[dict]:
    """All loadable skills (workspace overrides global overrides bundled)."""
    records = []
    for skill in load_skills(workspace):
        records.append({
            "name": skill.name,
            "slug": skill.path.parent.name,
            "description": skill.description,
            "path": str(skill.path),
            "scope": _scope_for_path(skill.path, workspace),
            "content": skill.content,
        })
    return sorted(records, key=lambda r: r["name"])


def find_skill(workspace: str | Path, name: str) -> Skill:
    wanted = slugify_skill_name(name)
    for skill in load_skills(workspace):
        if skill.name == name or skill.path.parent.name == wanted \
                or slugify_skill_name(skill.name) == wanted:
            return skill
    for root in (workspace_skills_dir(workspace), global_skills_dir()):
        candidate = root / wanted / "SKILL.md"
        if candidate.is_file():
            return _parse(candidate.read_text(encoding="utf-8"), candidate)
    available = ", ".join(r["name"] for r in list_skill_records(workspace)) or "(none)"
    raise ValueError(f"unknown skill {name!r}; available: {available}")


def export_skill(workspace: str | Path, name: str, fmt: str = "file") -> tuple[str, bytes, str]:
    """Export one skill as a single .md file or a .zip folder archive."""
    skill = find_skill(workspace, name)
    slug = skill.path.parent.name or slugify_skill_name(skill.name)
    fmt = (fmt or "file").strip().lower()
    if fmt in ("file", "md", "single", ".md"):
        return (f"{slug}.md", skill.path.read_bytes(),
                "text/markdown; charset=utf-8")
    if fmt in ("folder", "zip", "dir", "directory"):
        buf = io.BytesIO()
        info = zipfile.ZipInfo(f"{slug}/SKILL.md", date_time=(2024, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(info, skill.path.read_bytes())
        return (f"{slug}.zip", buf.getvalue(), "application/zip")
    raise ValueError("export format must be 'file' or 'folder'")


def import_skill_data(workspace: str | Path, filename: str, data: bytes,
                      scope: str = "workspace") -> list[dict]:
    """Import a skill from an .md/.txt file's bytes or a .zip folder archive."""
    filename = str(filename or "skill.md")
    if filename.lower().endswith(".zip"):
        return _import_zip(workspace, data, scope)
    if len(data) > _MAX_SKILL_BYTES:
        raise ValueError("skill file is larger than 1 MB")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"skill file {filename!r} is not UTF-8 text: {exc}") from exc
    stem = Path(filename).stem
    fallback = stem if stem.lower() != "skill" else "skill"
    parsed_name, _ = parse_skill_text(text, fallback=fallback)
    record = save_skill(workspace, name=parsed_name or fallback,
                        content=text, scope=scope)
    return [record]


def _import_zip(workspace: str | Path, data: bytes, scope: str) -> list[dict]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"not a valid zip archive: {exc}") from exc
    entries = []
    total = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        parts = Path(info.filename).parts
        if ".." in parts or info.filename.startswith(("/", "\\")):
            continue  # never extract outside the skills folder
        lowered = info.filename.lower()
        is_skill_md = parts and parts[-1].lower() == "skill.md"
        is_root_md = len(parts) == 1 and lowered.endswith((".md", ".txt"))
        if not (is_skill_md or is_root_md):
            continue
        if info.file_size > _MAX_SKILL_BYTES:
            raise ValueError(f"zip entry {info.filename!r} is larger than 1 MB")
        total += info.file_size
        entries.append(info)
    if total > _MAX_ZIP_TOTAL or len(entries) > _MAX_ZIP_FILES:
        raise ValueError("zip archive is too large")
    if not entries:
        raise ValueError("zip contains no SKILL.md file")
    records = []
    for info in entries:
        try:
            text = zf.read(info).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"zip entry {info.filename!r} is not UTF-8 text") from exc
        parts = Path(info.filename).parts
        if len(parts) >= 2:
            fallback = parts[-2]
        else:
            fallback = Path(info.filename).stem
        parsed_name, _ = parse_skill_text(text, fallback=fallback)
        records.append(save_skill(workspace, name=fallback or parsed_name,
                                  content=text, scope=scope))
    return records


def _resolve_input(path: str | Path, workspace: str | Path) -> Path:
    candidate = Path(str(path)).expanduser()
    if candidate.is_absolute():
        return candidate
    for base in (Path(workspace), Path.cwd()):
        joined = base / candidate
        if joined.exists():
            return joined
    return Path(workspace) / candidate


def import_skill_from_path(workspace: str | Path, path: str | Path,
                           scope: str = "workspace") -> list[dict]:
    """Import from a local .md file, a skill folder, or a folder of skills."""
    source = _resolve_input(path, workspace)
    if source.is_file():
        fallback_name = source.parent.name if source.name.lower() == "skill.md" \
            else source.stem
        text = source.read_bytes()
        if fallback_name and fallback_name.lower() != "skill":
            # Keep the folder/file-derived name as the slug.
            decoded = text.decode("utf-8", errors="replace")
            return [save_skill(workspace, name=fallback_name,
                               content=decoded, scope=scope)]
        return import_skill_data(workspace, source.name, text, scope=scope)
    if source.is_dir():
        skill_md = source / "SKILL.md"
        if skill_md.is_file():
            return [save_skill(workspace, name=source.name,
                               content=skill_md.read_text(encoding="utf-8"),
                               scope=scope)]
        records = []
        for child_md in sorted(source.glob("*/SKILL.md")):
            records.append(save_skill(
                workspace, name=child_md.parent.name,
                content=child_md.read_text(encoding="utf-8"), scope=scope))
        if records:
            return records
        for md_file in sorted(source.glob("*.md")):
            records.append(save_skill(
                workspace, name=md_file.stem,
                content=md_file.read_text(encoding="utf-8"), scope=scope))
        if records:
            return records
        raise ValueError(f"no SKILL.md or .md skill files found in folder: {source}")
    raise ValueError(f"skill import path does not exist: {source}")

"""Load ``.agents/skills/*/SKILL.md`` into the system prompt.

Skills are plain Markdown workflow rules (Claude Code style). The first
copy of a skill name wins, so a workspace-local skill can shadow a
bundled one. Search order: explicit roots, ``$PWD/.agents/skills``,
the LiteCode project dir, then ``~/.litecode/skills``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Skill:
    name: str
    path: Path
    content: str
    description: str = ""


def _parse(text: str, path: Path) -> Skill:
    name = path.parent.name
    description = ""
    lines = text.splitlines()
    # Minimal front-matter: name:/description: between --- fences.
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
    if not description:
        for line in lines:
            s = line.strip()
            if s and not s.startswith("#") and s != "---" and ":" not in s:
                description = s[:160]
                break
    return Skill(name=name, path=path, content=text.strip(), description=description)


def default_roots(workspace: str | Path | None = None) -> list[Path]:
    roots: list[Path] = []
    if workspace:
        roots.append(Path(workspace) / ".agents" / "skills")
    roots.append(Path.cwd() / ".agents" / "skills")
    project_root = Path(__file__).resolve().parent.parent
    roots.append(project_root / ".agents" / "skills")
    litecode_home = Path(os.environ.get("LITECODE_HOME")
                         or Path.home() / ".litecode").expanduser()
    roots.append(litecode_home / "skills")
    # De-duplicate preserving order.
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        key = str(r.resolve()) if r.exists() else str(r)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def load_skills(
    workspace: str | Path | None = None,
    extra_roots: list[str | Path] | None = None,
) -> list[Skill]:
    roots: list[Path] = []
    for r in extra_roots or []:
        p = Path(r)
        roots.append(p if p.name == "skills" else p / ".agents" / "skills")
    roots += default_roots(workspace)

    skills: dict[str, Skill] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for skill_md in sorted(root.glob("*/SKILL.md")):
            try:
                skill = _parse(skill_md.read_text(encoding="utf-8"), skill_md)
            except OSError:
                continue
            skills.setdefault(skill.name, skill)  # first wins
    return list(skills.values())


# Backwards-friendly alias.
discover_skills = load_skills


def format_skills_for_prompt(skills: list[Skill]) -> str:
    if not skills:
        return ""
    parts = [
        "## Active skills (loaded from .agents/skills/*/SKILL.md)",
        "Skills are standing workflow rules. Follow them unless they "
        "conflict with a direct user instruction or the GPU safety guard.",
        "",
    ]
    for skill in skills:
        parts.append(f"### Skill: {skill.name}")
        if skill.description:
            parts.append(f"_{skill.description}_")
        parts.append(skill.content)
        parts.append("")
    return "\n".join(parts).strip()


def list_skills(skills: list[Skill]) -> str:
    if not skills:
        return "No skills loaded. Add .agents/skills/<name>/SKILL.md"
    lines = [f"Loaded {len(skills)} skill(s):"]
    for s in skills:
        lines.append(f"  - {s.name}" + (f" — {s.description}" if s.description else ""))
    return "\n".join(lines)

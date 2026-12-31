"""Tiny task-list store (Claude Code's TodoWrite, LiteCode-sized).

Stored as ``<workspace>/.litecode/todos.json`` so the CLI, the Web UI
status line, and the ``update_todos`` agent tool all see the same list.
Each item: ``{"content": str, "status": "pending"|"in_progress"|"completed"}``.
"""
from __future__ import annotations

import json
from pathlib import Path

VALID_STATUSES = ("pending", "in_progress", "completed")
_STATUS_ALIASES = {
    "todo": "pending", "pending": "pending", "open": "pending", "": "pending",
    "in_progress": "in_progress", "inprogress": "in_progress",
    "in-progress": "in_progress", "doing": "in_progress", "active": "in_progress",
    "completed": "completed", "complete": "completed", "done": "completed",
    "finished": "completed",
}
MAX_TODOS = 50


def todos_path(workspace: str | Path) -> Path:
    return Path(workspace) / ".litecode" / "todos.json"


def normalize_todos(raw) -> list[dict]:
    """Validate/coerce user- or model-supplied todo data into clean dicts."""
    if isinstance(raw, dict):
        raw = raw.get("todos") or []
    if not isinstance(raw, list):
        raise ValueError("todos must be a list of {content, status} objects")
    out: list[dict] = []
    for item in raw[:MAX_TODOS]:
        if isinstance(item, str):
            content, status = item, "pending"
        elif isinstance(item, dict):
            content = str(item.get("content") or item.get("text") or "").strip()
            status_raw = str(item.get("status") or "pending").strip().lower()
            status = _STATUS_ALIASES.get(status_raw)
            if status is None:
                raise ValueError(
                    f"invalid todo status {status_raw!r} "
                    f"(use pending|in_progress|completed)")
        else:
            raise ValueError("each todo must be an object with content/status")
        if not content:
            continue
        out.append({"content": content[:500], "status": status})
    return out


def load_todos(workspace: str | Path) -> list[dict]:
    path = todos_path(workspace)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    try:
        return normalize_todos(data)
    except ValueError:
        return []


def save_todos(workspace: str | Path, todos) -> list[dict]:
    clean = normalize_todos(todos)
    path = todos_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(clean, indent=2) + "\n", encoding="utf-8")
    return clean


def format_todos(todos: list[dict]) -> str:
    if not todos:
        return "No todos. Add some with update_todos or /todos add <text>."
    icons = {"pending": "☐", "in_progress": "▶", "completed": "☑"}
    lines = []
    for todo in todos:
        mark = icons.get(todo["status"], "☐")
        text = todo["content"]
        if todo["status"] == "completed":
            text = f"~~{text}~~"
        lines.append(f"{mark} {text}  ({todo['status']})")
    done = sum(1 for t in todos if t["status"] == "completed")
    lines.append(f"{done}/{len(todos)} completed")
    return "\n".join(lines)

"""Todo list plugin — Claude Code-style task tracking for the agent.

Tools:
  * ``update_todos`` — replace the task list (JSON list of
    ``{"content": ..., "status": "pending|in_progress|completed"}``).
    Use for any multi-step task: one ``in_progress`` at a time, mark
    items ``completed`` as you finish them.
  * ``list_todos``   — show the current list.

Stored in ``<workspace>/.litecode/todos.json``; the Web UI renders it
as a task card above the prompt and the CLI shows it via ``/todos``.
"""
from __future__ import annotations

import json
from pathlib import Path

from core.todos import format_todos, load_todos, save_todos  # noqa: E402


def update_todos(todos_json: str) -> str:
    """Replace the current task list from a JSON string: [{"content": "...", "status": "pending|in_progress|completed"}]. Keep exactly one in_progress."""
    try:
        raw = json.loads(todos_json or "[]")
        saved = save_todos(Path.cwd(), raw)
    except (ValueError, OSError) as exc:
        return f"ERROR: could not update todos: {exc}"
    return "Todos updated:\n" + format_todos(saved)


def list_todos() -> str:
    """Show the current todo/task list for this workspace."""
    return format_todos(load_todos(Path.cwd()))


def register_tools():
    return [update_todos, list_todos]

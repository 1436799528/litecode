"""Filesystem tools: list / search / read / write / surgical edit.

All stdlib-only so the agent runs anywhere Python does. ``read_file``
returns line-numbered slices and ``search_code`` caps its output, so
large repos cannot blow up the token budget.
"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path

IGNORED_DIRS = {
    "node_modules", ".git", "out", ".remotion", "__pycache__",
    ".venv", "venv", "dist", "build", ".next", ".turbo", ".cache",
}
_BINARY_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".mp4", ".mov", ".zip", ".gz",
    ".pdf", ".woff", ".woff2", ".ttf", ".eot", ".ico", ".so", ".dll",
    ".exe", ".pyc", ".whl",
}
_MAX_SEARCH_RESULTS = 200
_MAX_FILE_BYTES = 2_000_000

# --- Tiny TTL cache: repeat list/search calls inside one agent turn are
# served from memory (invalidated instantly by write_file/edit_file). ---
_CACHE_TTL = 2.0
_CACHE_MAX = 256
_cache: dict = {}
_cache_lock = threading.Lock()


def _cache_get(key):
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        _cache.pop(key, None)
    return None


def _cache_put(key, value) -> None:
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = (time.monotonic() + _CACHE_TTL, value)


def _cache_clear() -> None:
    with _cache_lock:
        _cache.clear()


def _is_binary(path: Path) -> bool:
    return path.suffix.lower() in _BINARY_SUFFIXES


def list_files(dir_path: str = ".", max_depth: int = 3) -> str:
    """Return a compact tree of ``dir_path`` up to ``max_depth`` levels."""
    root = Path(dir_path)
    cache_key = ("list", str(root), int(max_depth))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    if not root.exists():
        return f"ERROR: path does not exist: {dir_path}"
    if root.is_file():
        return str(root)
    lines: list[str] = [f"{root.resolve()}/"]

    def walk(path: Path, depth: int, prefix: str) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except PermissionError:
            return
        for i, entry in enumerate(entries):
            if entry.name in IGNORED_DIRS:
                continue
            last = i == len(entries) - 1
            branch = "└── " if last else "├── "
            lines.append(f"{prefix}{branch}{entry.name}{'/' if entry.is_dir() else ''}")
            if entry.is_dir():
                walk(entry, depth + 1, prefix + ("    " if last else "│   "))

    walk(root, 1, "")
    result = "\n".join(lines)
    _cache_put(cache_key, result)
    return result


def search_code(pattern: str, dir_path: str = ".") -> str:
    """Regex search (grep-style). Returns ``path:line:text`` rows.

    Fast path: iterative ``os.scandir`` walk that never descends into
    ignored dirs, with a 2-second result cache for repeat queries.
    """
    root = Path(dir_path)
    cache_key = ("search", str(root), pattern)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    if not root.exists():
        return f"ERROR: path does not exist: {dir_path}"
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"ERROR: invalid regex {pattern!r}: {exc}"

    def scan_file(path: str, hits: list[str]) -> None:
        suffix = os.path.splitext(path)[1].lower()
        if suffix in _BINARY_SUFFIXES:
            return
        try:
            if os.path.getsize(path) > _MAX_FILE_BYTES:
                return
            with open(path, encoding="utf-8", errors="ignore") as fh:
                for lineno, line in enumerate(fh, start=1):
                    if regex.search(line):
                        hits.append(f"{path}:{lineno}:{line.strip()[:200]}")
                        if len(hits) >= _MAX_SEARCH_RESULTS:
                            return
        except OSError:
            return

    hits: list[str] = []
    if root.is_file():
        scan_file(str(root), hits)
    else:
        stack = [str(root)]
        while stack and len(hits) < _MAX_SEARCH_RESULTS:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    entries = list(it)
            except OSError:
                continue
            for entry in entries:
                if entry.name in IGNORED_DIRS:
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        scan_file(entry.path, hits)
                        if len(hits) >= _MAX_SEARCH_RESULTS:
                            break
                except OSError:
                    continue
    if not hits:
        result = f"No matches for {pattern!r} under {dir_path}"
    else:
        suffix = "" if len(hits) < _MAX_SEARCH_RESULTS else "\n… (truncated at 200 results)"
        result = "\n".join(hits) + suffix
    _cache_put(cache_key, result)
    return result


def read_file(path: str, start_line: int = 1, end_line: int = 300) -> str:
    """Read a line-numbered slice (1-based, inclusive) of a text file."""
    p = Path(path)
    if not p.is_file():
        return f"ERROR: file not found: {path}"
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"ERROR: cannot read {path}: {exc}"
    start = max(1, start_line)
    end = min(len(lines), max(start, end_line))
    body = "\n".join(f"{i:>5}| {lines[i - 1]}" for i in range(start, end + 1))
    total = len(lines)
    return f"{body}\n[lines {start}-{end} of {total}]" if total else "(empty file)"


def write_file(path: str, content: str) -> str:
    """Create/overwrite a file, making parent directories as needed."""
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    except OSError as exc:
        return f"ERROR: cannot write {path}: {exc}"
    _cache_clear()
    return f"Wrote {p} ({len(content.encode('utf-8'))} bytes)"


def edit_file(path: str, target_block: str, replacement_block: str) -> str:
    """Surgical exact search-and-replace. Fails loudly on 0 or >1 matches
    so a wrong edit can never silently corrupt a file."""
    p = Path(path)
    if not p.is_file():
        return f"ERROR: file not found: {path}"
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        return f"ERROR: cannot read {path}: {exc}"
    count = text.count(target_block)
    if count == 0:
        return f"ERROR: target_block not found in {path} (no changes made)"
    if count > 1:
        return f"ERROR: target_block occurs {count} times in {path}; make it unique (no changes made)"
    try:
        p.write_text(text.replace(target_block, replacement_block, 1), encoding="utf-8")
    except OSError as exc:
        return f"ERROR: cannot write {path}: {exc}"
    _cache_clear()
    return f"Edited {p} (1 replacement)"


def get_tool_definitions() -> list[dict]:
    """OpenAI-style function schemas for the LLM router."""
    def fn(name, description, properties, required):
        return {"type": "function", "function": {
            "name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}}}

    s = {"type": "string"}
    return [
        fn("list_files", "List a directory tree (ignores node_modules/.git/out/etc).",
           {"dir_path": {**s, "description": "Directory to list, default '.'"},
            "max_depth": {"type": "integer", "description": "Max tree depth, default 3"}}, []),
        fn("search_code", "Regex-search file contents under a directory (grep-style).",
           {"pattern": {**s, "description": "Regex pattern"}, "dir_path": s}, ["pattern"]),
        fn("read_file", "Read a file as numbered lines; use slices for large files.",
           {"path": s, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, ["path"]),
        fn("write_file", "Create or overwrite a whole file (parent dirs auto-created).",
           {"path": s, "content": s}, ["path", "content"]),
        fn("edit_file", "Replace one exact unique block in a file (surgical edit).",
           {"path": s, "target_block": s, "replacement_block": s},
           ["path", "target_block", "replacement_block"]),
    ]

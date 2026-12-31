"""File & image attachments — Claude-style pick / drag-drop / paste.

Browser uploads arrive as data URLs; files picked on the PC arrive as a
path (the server runs on the user's machine, like Claude Code). Either
way the file is saved into the workspace at ``.litecode/attachments/``
so the agent, its tools — and Colab via a synced Drive/GitHub
workspace — can work with it. Text files also get their content
embedded in the prompt (bounded); images/binaries are referenced by
their saved workspace path.
"""
from __future__ import annotations

import base64
import binascii
import mimetypes
import re
from datetime import datetime
from pathlib import Path

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 25 * 1024 * 1024
MAX_PREVIEW_CHARS = 12_000

TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".rst", ".py", ".js", ".jsx", ".ts",
    ".tsx", ".json", ".html", ".htm", ".css", ".csv", ".tsv", ".log",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".sh", ".rb", ".go",
    ".rs", ".c", ".cpp", ".h", ".java", ".php", ".sql",
}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"}


def safe_filename(name: str, fallback: str = "attachment") -> str:
    base = Path(str(name or "")).name
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip(".-")
    return base[:120] or fallback


def _mime_for(name: str, given: str = "") -> str:
    given = str(given or "").strip()
    if given:
        return given
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def _kind(name: str, mime: str) -> str:
    ext = Path(name).suffix.lower()
    if mime.startswith("image/") or ext in IMAGE_EXTS:
        return "image"
    if mime.startswith("text/") or ext in TEXT_EXTS or mime in (
            "application/json", "application/javascript"):
        return "text"
    return "binary"


def _decode_data_url(value: str) -> bytes:
    text = str(value or "")
    if text.startswith("data:"):
        header, _, payload = text.partition(",")
        if ";base64" in header:
            try:
                return base64.b64decode(payload, validate=False)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"invalid base64 attachment data: {exc}") from exc
        return payload.encode("utf-8")
    try:
        return base64.b64decode(text, validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"invalid base64 attachment data: {exc}") from exc


def _resolve_source(raw: str, workspace: Path) -> Path:
    candidate = Path(str(raw)).expanduser()
    if candidate.is_absolute():
        return candidate
    for base in (workspace, Path.cwd()):
        joined = (base / candidate)
        if joined.exists():
            return joined
    return workspace / candidate


def _bytes_from_item(item: dict, workspace: Path) -> tuple[str, str, bytes, Path | None]:
    """Return (name, mime, bytes, source_path_or_None) for one attachment."""
    source: Path | None = None
    data: bytes
    raw_path = item.get("path") or item.get("file_path")
    if raw_path:
        source = _resolve_source(str(raw_path), workspace)
        if not source.is_file():
            raise ValueError(f"attachment path is not a file: {source}")
        if source.stat().st_size > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"attachment {source.name!r} is larger than 10 MB")
        data = source.read_bytes()
        name = safe_filename(item.get("name") or source.name)
    elif item.get("data_url"):
        data = _decode_data_url(str(item["data_url"]))
        name = safe_filename(item.get("name") or "attachment")
    elif item.get("data_base64") or item.get("content_base64"):
        data = _decode_data_url(str(item.get("data_base64") or item.get("content_base64")))
        name = safe_filename(item.get("name") or "attachment")
    elif item.get("content") is not None or item.get("text") is not None:
        text = item.get("content") if item.get("content") is not None else item.get("text")
        data = str(text).encode("utf-8")
        name = safe_filename(item.get("name") or "attachment.txt")
    else:
        raise ValueError("attachment needs one of: path, data_url, data_base64, content")
    mime = _mime_for(name, str(item.get("mime") or item.get("mime_type") or item.get("type") or ""))
    return name, mime, data, source


def _record(name: str, mime: str, data: bytes, saved_path: Path,
            workspace: Path, source: Path | None = None) -> dict:
    kind = _kind(name, mime)
    preview = ""
    if kind == "text" and data:
        head = data[:8192]
        if b"\x00" not in head:
            try:
                preview = data.decode("utf-8")
            except UnicodeDecodeError:
                preview = data.decode("utf-8", errors="replace")
                kind = "binary"
            else:
                if len(preview) > MAX_PREVIEW_CHARS:
                    preview = preview[:MAX_PREVIEW_CHARS] + "\n…[truncated]"
    try:
        display = str(saved_path.resolve().relative_to(workspace.resolve()))
    except ValueError:
        display = str(saved_path)
    return {
        "name": name,
        "mime": mime,
        "kind": kind,
        "size": len(data),
        "path": str(saved_path),
        "display_path": display,
        "source_path": str(source) if source else "",
        "preview": preview,
    }


def save_attachments(workspace: str | Path, attachments: list) -> list[dict]:
    """Save uploaded/picked attachments into ``<workspace>/.litecode/attachments/``."""
    workspace = Path(workspace)
    out_dir = workspace / ".litecode" / "attachments"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    records: list[dict] = []
    total = 0
    for idx, item in enumerate(attachments or [], start=1):
        if not isinstance(item, dict):
            raise ValueError("each attachment must be an object")
        name, mime, data, source = _bytes_from_item(item, workspace)
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"attachment {name!r} is larger than 10 MB")
        total += len(data)
        if total > MAX_TOTAL_BYTES:
            raise ValueError("attachments total more than 25 MB")
        dest = out_dir / f"{stamp}-{idx:02d}-{safe_filename(name)}"
        counter = 2
        while dest.exists():
            dest = out_dir / f"{stamp}-{idx:02d}-{counter}-{safe_filename(name)}"
            counter += 1
        dest.write_bytes(data)
        records.append(_record(name, mime, data, dest, workspace, source))
    return records


def build_attachment_context(records: list[dict]) -> str:
    """Prompt text describing attached files (with text-file contents inline)."""
    if not records:
        return ""
    lines = ["[Attached files — saved in this workspace, use them with your tools:]"]
    for rec in records:
        loc = rec.get("display_path") or rec.get("path") or rec.get("name", "?")
        head = f"- {rec.get('kind', 'file')} {rec.get('name', '?')} → {loc}"
        if rec.get("mime"):
            head += f" ({rec['mime']}"
            if rec.get("size"):
                head += f", {int(rec['size']):,} bytes"
            head += ")"
        lines.append(head)
        if rec.get("kind") == "image":
            lines.append(
                "  (image file in the workspace — inspect/process it with tools, "
                "e.g. run_command with Python/Pillow, or the mesh inspectors for 3D files)")
        elif rec.get("kind") == "text" and rec.get("preview"):
            lines.append(f"  --- begin {rec.get('name', 'file')} ---")
            lines.append(str(rec["preview"]).rstrip())
            lines.append(f"  --- end {rec.get('name', 'file')} ---")
        elif rec.get("kind") == "binary":
            lines.append("  (binary file — read/process it at the path above with tools)")
    return "\n".join(lines)


def attachment_context_for_paths(workspace: str | Path, paths: list) -> str:
    """Context for files already on disk (CLI ``/attach <path>``) — no copying."""
    workspace = Path(workspace)
    records: list[dict] = []
    for raw in paths or []:
        source = _resolve_source(str(raw), workspace)
        name = safe_filename(source.name)
        if not source.is_file():
            records.append({"name": name, "kind": "binary", "mime": "",
                            "size": 0, "path": str(source), "display_path": str(source),
                            "preview": "", "error": "file not found"})
            continue
        size = source.stat().st_size
        mime = _mime_for(name)
        if size > MAX_ATTACHMENT_BYTES:
            records.append({"name": name, "kind": _kind(name, mime), "mime": mime,
                            "size": size, "path": str(source),
                            "display_path": str(source), "preview": "",
                            "error": "too large to embed (>10 MB) — referenced by path"})
            continue
        data = source.read_bytes()
        records.append(_record(name, mime, data, source, workspace, source))
    return build_attachment_context(records)

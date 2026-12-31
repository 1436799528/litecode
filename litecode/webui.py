#!/usr/bin/env python3
"""LiteCode browser UI — served by Python's built-in http.server.

Zero extra dependencies and near-zero extra RAM: the page
(``ui/index.html``, fully inline CSS/JS, no CDN/fonts) talks to three
tiny JSON endpoints backed by one persistent ``litecode.Agent``:

    GET  /              -> the chat page
    GET  /api/status    -> mode, provider, skills, plugins, tools
    POST /api/chat      -> {"message": "...", "attachments": [...]}
                        -> {"reply", "events", "provider", "attachments"}
    POST /api/model     -> {"provider": "groq"}  (switch LLM on the fly)
    POST /api/clear     -> reset conversation memory
    GET  /api/browse    -> folder/file picker listing for the server's filesystem
    GET  /api/drive     -> Google Drive detection + Colab links
    GET|POST /api/skills[/import|/export] -> portable skills (file or folder)

Launch:  python litecode.py --web        (or: python webui.py --mock)
Then open http://127.0.0.1:8765 — binds to localhost by default.
Slash commands (/gpu, /skills, …) work in chat exactly as in the REPL.

Security (Milestone 1):
  * Every /api/* request is authenticated when a token is configured
    (config webui.token or LITECODE_WEB_TOKEN), via
    ``Authorization: Bearer <token>`` or the ``X-Litecode-Token`` header.
  * Binding beyond loopback requires ``--allow-remote`` AND a token; the
    server refuses to start otherwise (``_bind_guard``).
  * Request bodies are capped at 32 MB; a bad Content-Length is a 400.
  * Cross-origin POSTs are rejected (Origin check — CSRF defence, not a
    substitute for the token).
  * /api/files/read and /api/preview refuse to serve secrets (.env*,
    .ssh, .aws, *.pem, ...) even inside the workspace.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hmac
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# -- Security (Milestone 1: secure Web UI) ----------------------------
# Every /api/* request is authenticated when a token is configured.
# The token comes from config webui.token or LITECODE_WEB_TOKEN.
# Binding beyond loopback additionally requires --allow-remote.
_MAX_REQUEST_BYTES = 32 * 1024 * 1024  # 32 MB (base64 attachments can inflate)
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

# Workspace files that must never be served by /api/files/read or
# /api/preview even though they live inside the workspace.
_SENSITIVE_NAME_PARTS = {
    ".env", ".ssh", ".gnupg", ".aws", ".npmrc", ".netrc", ".docker",
    ".kube", "credentials",
}
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx"}


class _RequestTooLarge(Exception):
    """Raised when a request body exceeds _MAX_REQUEST_BYTES."""


def _is_remote_host(host: str) -> bool:
    """True when ``host`` binds interfaces other than loopback."""
    h = (host or "").strip()
    return h not in _LOOPBACK_HOSTS


def _is_sensitive_rel(rel: str) -> bool:
    """True when a workspace-relative path targets secrets/credentials."""
    r = str(rel or "").replace("\\", "/").strip("/")
    if not r:
        return False
    parts = [p for p in r.split("/") if p]
    name = parts[-1].lower()
    if name in _SENSITIVE_NAME_PARTS or name.startswith(".env"):
        return True
    if name.endswith(".env"):
        return True
    if name.endswith(tuple(_SENSITIVE_SUFFIXES)):
        return True
    return any(p.lower() in _SENSITIVE_NAME_PARTS for p in parts)


def _bind_guard(host: str, allow_remote: bool, token: str) -> str | None:
    """Return an error message when the requested bind is unsafe, else None.

    Rule: default binds to 127.0.0.1. Remote access requires --allow-remote
    AND a configured authentication token; the token is enforced on every
    /api/* request by the handler.
    """
    if not _is_remote_host(host):
        return None
    if not allow_remote:
        return ("refusing to bind to a non-loopback address: pass --allow-remote "
                "to explicitly expose the UI, and set webui.token in config.json "
                "or LITECODE_WEB_TOKEN")
    if not token:
        return ("remote access requires an authentication token: set webui.token "
                "in config.json or the LITECODE_WEB_TOKEN environment variable")
    return None

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import litecode as litecode_main  # noqa: E402  (the agent; no side effects on import)

_FALLBACK_HTML = """<!doctype html><title>LiteCode</title>
<body style="font-family:sans-serif;background:#0d1117;color:#e6edf3;padding:2rem">
<h1>LiteCode</h1><p>ui/index.html is missing next to webui.py.</p>
<p>API check: <a style="color:#58a6ff" href="/api/status">/api/status</a></p></body>"""


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _load_index() -> bytes:
    page = ROOT / "ui" / "index.html"
    if page.is_file():
        return page.read_bytes()
    return _FALLBACK_HTML.encode("utf-8")


def _make_handler(state):
    agent = state["agent"]
    lock = state["lock"]
    index_html = state["index_html"]
    bg_tasks: dict[str, dict] = {}
    bg_lock = threading.Lock()
    # state keys used by the security layer:
    #   "auth_token"     -> bearer token required on /api/* (empty = loopback default)
    #   "allow_remote"   -> True only when --allow-remote was passed for a non-loopback bind

    class Handler(BaseHTTPRequestHandler):
        server_version = "LiteCodeWebUI/1.0"

        # -- helpers ----------------------------------------------------
        def log_message(self, fmt, *args):  # keep the terminal quiet
            pass

        def _auth_token(self) -> str:
            return state.get("auth_token") or ""

        def _authorized(self) -> bool:
            """Centralized auth for every /api/* request.

            Accepts ``Authorization: Bearer <token>`` or the
            ``X-Litecode-Token`` header. Constant-time comparison.
            """
            token = self._auth_token()
            if not token:
                return True  # loopback default with no token configured
            header = self.headers.get("Authorization") or ""
            if header.lower().startswith("bearer "):
                candidate = header[7:].strip()
            else:
                candidate = (self.headers.get("X-Litecode-Token") or "").strip()
            return bool(candidate) and hmac.compare_digest(candidate, token)

        def _reject(self, code: int, message: str):
            self._send_json(code, {"error": message})

        def _origin_ok(self) -> bool:
            """CSRF defence: reject cross-origin state-changing requests.

            Advisory only — never a substitute for the token check. Browsers
            always send Origin on cross-origin POSTs; a mismatch is rejected.
            """
            origin = (self.headers.get("Origin") or "").strip()
            if not origin:
                return True  # non-browser clients (CLI, tests) send no Origin
            host_header = (self.headers.get("Host") or "").strip()
            if not host_header:
                return False
            origin = origin.rstrip("/")
            expected_hosts = {host_header, host_header.split(":")[0]}
            for expected in expected_hosts:
                if origin in (f"http://{expected}", f"https://{expected}"):
                    return True
            return False

        def _send(self, code: int, body: bytes, content_type: str,
                  extra_headers: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, payload: dict):
            self._send(code, json.dumps(payload).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _read_json(self) -> dict:
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len or 0)
            except (TypeError, ValueError):
                raise ValueError("invalid Content-Length header")
            if length <= 0:
                return {}
            if length > _MAX_REQUEST_BYTES:
                raise _RequestTooLarge(
                    f"request body too large ({length} > {_MAX_REQUEST_BYTES} bytes)")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8")) if raw else {}

        # -- routes -----------------------------------------------------
        def do_GET(self):
            path = urlparse(self.path).path
            if path.startswith("/api/") and not self._authorized():
                return self._reject(401, "authentication required")
            if path in ("/manifest.webmanifest", "/sw.js", "/icon-192.png", "/icon-512.png", "/icon.ico"):
                f = ROOT / "ui" / path.lstrip("/")
                if f.is_file():
                    ctype = {".webmanifest": "application/manifest+json",
                             ".js": "text/javascript; charset=utf-8",
                             ".png": "image/png",
                             ".ico": "image/x-icon"}[f.suffix]
                    return self._send(200, f.read_bytes(), ctype)
                return self._send_json(404, {"error": "not found: " + path})
            if path in ("/", "/index.html"):
                self._send(200, index_html, "text/html; charset=utf-8")
            elif path == "/api/status":
                self._send_json(200, self._status())
            elif path == "/api/iot/status":
                self._send_json(200, self._iot_status())
            elif path == "/api/providers":
                self._send_json(200, {"providers": agent.router.list_providers()})
            elif path == "/api/providers/models":
                from urllib.parse import parse_qs
                qs = parse_qs(urlparse(self.path).query)
                wanted = (qs.get("provider") or [agent.router.provider])[0]
                force = (qs.get("force") or [""])[0] in ("1", "true")
                with lock:
                    catalog = agent.router.list_models(wanted, force=force)
                self._send_json(200, catalog)
            elif path == "/api/workspace":
                from core.workspace import workspace_presets
                self._send_json(200, {
                    "workspace": str(agent.workspace),
                    "workspace_name": Path(agent.workspace).name or str(agent.workspace),
                    "skills": [s.name for s in agent.skills],
                    "presets": workspace_presets(),
                })
            elif path == "/api/browse":
                self._handle_browse()
            elif path == "/api/drive":
                self._send_json(200, self._drive_payload())
            elif path == "/api/skills":
                self._send_json(200, self._skills_payload())
            elif path == "/api/mentions":
                self._handle_mentions()
            elif path == "/api/memory":
                self._send_json(200, self._memory_payload())
            elif path == "/api/todos":
                self._send_json(200, self._todos_payload())
            elif path == "/api/files/tree":
                self._send_json(200, self._tree_payload())
            elif path == "/api/files/read":
                self._handle_file_read()
            elif path == "/api/git":
                self._send_json(200, self._git_payload())
            elif path == "/api/checkpoints":
                self._send_json(200, self._checkpoints_payload())
            elif path == "/api/sessions/current":
                self._send_json(200, self._current_session_payload())
            elif path == "/api/sessions":
                self._send_json(200, self._sessions_payload())
            elif path == "/api/approvals":
                self._send_json(200, {"approvals": agent.pending_approvals()
                                      if hasattr(agent, "pending_approvals") else []})
            elif path == "/api/tasks":
                self._send_json(200, self._tasks_payload())
            elif path == "/api/mcp":
                self._send_json(200, self._mcp_payload())
            elif path.startswith("/api/preview"):
                self._handle_preview(path)
            elif path == "/api/colab/notebook":
                self._handle_colab_notebook()
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._send_json(404, {"error": f"not found: {path}"})

        def do_POST(self):
            path = urlparse(self.path).path
            if path.startswith("/api/") and not self._authorized():
                return self._reject(401, "authentication required")
            if path.startswith("/api/") and not self._origin_ok():
                return self._reject(403, "cross-origin request rejected")
            try:
                payload = self._read_json()
            except _RequestTooLarge as exc:
                return self._send_json(413, {"error": str(exc)})
            except Exception as exc:
                return self._send_json(400, {"error": f"invalid JSON body: {exc}"})
            if path == "/api/chat":
                self._handle_chat(payload)
            elif path == "/api/model":
                self._handle_model(payload)
            elif path == "/api/clear":
                with lock:
                    agent.reset()
                self._send_json(200, {"ok": True})
            elif path == "/api/providers":
                self._handle_provider_add(payload)
            elif path == "/api/providers/remove":
                self._handle_provider_remove(payload)
            elif path == "/api/providers/test":
                self._handle_provider_test(payload)
            elif path == "/api/workspace":
                self._handle_workspace_switch(payload)
            elif path == "/api/workspace/clone":
                self._handle_workspace_clone(payload)
            elif path == "/api/skills":
                self._handle_skill_save(payload)
            elif path == "/api/skills/import":
                self._handle_skill_import(payload)
            elif path == "/api/skills/export":
                self._handle_skill_export(payload)
            elif path == "/api/mode":
                self._handle_mode(payload)
            elif path == "/api/memory":
                self._handle_memory_save(payload)
            elif path == "/api/files/write":
                self._handle_file_write(payload, create_only=False)
            elif path == "/api/files/create":
                self._handle_file_write(payload, create_only=True)
            elif path == "/api/files/delete":
                self._handle_file_delete(payload)
            elif path == "/api/files/rename":
                self._handle_file_rename(payload)
            elif path == "/api/terminal":
                self._handle_terminal(payload, background=False)
            elif path == "/api/terminal/background":
                self._handle_terminal(payload, background=True)
            elif path == "/api/git/commit":
                self._handle_git_commit(payload)
            elif path == "/api/git/push":
                self._handle_git_push()
            elif path == "/api/checkpoints/restore":
                self._handle_checkpoint_restore(payload)
            elif path == "/api/sessions/new":
                self._handle_session_new(payload)
            elif path == "/api/sessions/switch":
                self._handle_session_switch(payload)
            elif path == "/api/sessions/flag":
                self._handle_session_flag(payload)
            elif path == "/api/sessions/delete":
                self._handle_session_delete(payload)
            elif path == "/api/approvals/decide":
                self._handle_approval_decide(payload)
            elif path == "/api/mcp/add":
                self._handle_mcp_add(payload)
            elif path == "/api/mcp/remove":
                self._handle_mcp_remove(payload)
            elif path == "/api/mcp/test":
                self._handle_mcp_test(payload)
            elif path == "/api/iot/discover":
                self._iot_discover(payload)
            elif path == "/api/iot/virtual":
                self._iot_virtual(payload)
            elif path == "/api/iot/poll":
                self._iot_poll(payload)
            else:
                self._send_json(404, {"error": f"not found: {path}"})

        @staticmethod
        def _git_branch(workspace) -> str | None:
            try:
                proc = subprocess.run(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=str(workspace), capture_output=True, text=True, timeout=2)
            except (OSError, subprocess.SubprocessError):
                return None
            branch = (proc.stdout or "").strip()
            if proc.returncode == 0 and branch and branch != "HEAD":
                return branch[:60]
            return None

        def _status(self) -> dict:
            from core.todos import load_todos
            from core.workspace import memory_path
            with lock:
                return {
                    "version": litecode_main.VERSION,
                    "mode": litecode_main.safety_guard.get_mode(),
                    "has_gpu": litecode_main.safety_guard.has_gpu(),
                    "provider": agent.router.provider,
                    "available_providers": agent.router.available_providers(),
                    "providers": (agent.router.list_providers()
                                  if hasattr(agent.router, "list_providers") else []),
                    "workspace": str(agent.workspace),
                    "workspace_name": Path(agent.workspace).name or str(agent.workspace),
                    "branch": self._git_branch(agent.workspace),
                    "permission_mode": getattr(agent, "permission_mode", "auto"),
                    "active_tools": [s.get("function", {}).get("name")
                                     for s in getattr(agent, "schemas", [])],
                    "context": (agent.context_stats()
                                if hasattr(agent, "context_stats") else {}),
                    "todos": load_todos(agent.workspace),
                    "memory_path": str(memory_path(agent.workspace)),
                    "current_session": getattr(agent, "current_session", "current"),
                    "sessions": (agent.list_named_sessions()
                                 if hasattr(agent, "list_named_sessions") else []),
                    "pending_approvals": (agent.pending_approvals()
                                          if hasattr(agent, "pending_approvals") else []),
                    "audit_tail": list(getattr(agent, "audit_log", []))[-10:],
                    "skills": [s.name for s in agent.skills],
                    "plugins": [f"{p.name}: {', '.join(sorted(p.tools))}"
                                for p in agent.plugins],
                    "tools": sorted(agent.tools),
                }

        def _handle_mode(self, payload: dict):
            mode = str(payload.get("mode") or "").strip()
            if not mode:
                return self._send_json(400, {"error": "mode is required"})
            with lock:
                try:
                    current = agent.set_permission_mode(mode)
                except (ValueError, AttributeError) as exc:
                    return self._send_json(400, {"error": str(exc)})
                active = [s.get("function", {}).get("name")
                          for s in getattr(agent, "schemas", [])]
            self._send_json(200, {"ok": True, "mode": current, "tools": active})

        def _memory_payload(self) -> dict:
            from core.workspace import memory_path, read_workspace_memory
            with lock:
                workspace = agent.workspace
            content = read_workspace_memory(workspace)
            return {"path": str(memory_path(workspace)),
                    "exists": bool(content), "content": content}

        def _handle_memory_save(self, payload: dict):
            from core.workspace import append_workspace_memory, memory_path
            note = str(payload.get("text") or payload.get("note") or "")
            with lock:
                try:
                    path = append_workspace_memory(agent.workspace, note)
                    agent.reload_skills()  # memory rides the system prompt
                except (ValueError, OSError) as exc:
                    return self._send_json(400, {"error": str(exc)})
                shown = str(path) if 'path' in dir() else str(memory_path(agent.workspace))
            self._send_json(200, {"ok": True, "path": shown,
                                  "note": note.strip().lstrip("#").strip()})

        def _handle_mentions(self):
            from core.workspace import search_workspace_files
            qs = parse_qs(urlparse(self.path).query)
            query = (qs.get("q") or [""])[0]
            with lock:
                workspace = agent.workspace
            files = search_workspace_files(workspace, query=query, limit=40)
            self._send_json(200, {"query": query, "files": files,
                                  "workspace": str(workspace)})

        def _todos_payload(self) -> dict:
            from core.todos import load_todos
            with lock:
                workspace = agent.workspace
            return {"todos": load_todos(workspace), "workspace": str(workspace)}

        def _expand_mentions(self, message: str) -> str:
            """Inline `@path` file contents (bounded) into the prompt."""
            import re
            from core.attachments import attachment_context_for_paths
            tokens = []
            for match in re.finditer(r"@([^\s@]+)", message or ""):
                token = match.group(1).strip(".,;:!?)[{}\"'`")
                if token and "://" not in token and token not in tokens:
                    tokens.append(token)
            existing = []
            for token in tokens:
                candidate = Path(token).expanduser()
                if not candidate.is_absolute():
                    candidate = Path(agent.workspace) / candidate
                if candidate.is_file():
                    existing.append(str(candidate))
            if not existing:
                return message
            context = attachment_context_for_paths(agent.workspace, existing)
            return f"{message}\n\n{context}" if context else message

        # -- Workstation: files / terminal / git / sessions / approvals / MCP --
        def _tree_payload(self) -> dict:
            from core.workspace import project_tree
            with lock:
                workspace = agent.workspace
            return project_tree(workspace)

        def _handle_file_read(self):
            from core.workspace import safe_workspace_path
            qs = parse_qs(urlparse(self.path).query)
            rel = (qs.get("path") or [""])[0]
            if not rel:
                return self._send_json(400, {"error": "path is required"})
            if _is_sensitive_rel(rel):
                return self._reject(403, "sensitive file is not exposed over the API")
            try:
                with lock:
                    target = safe_workspace_path(agent.workspace, rel)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            if not target.is_file():
                return self._send_json(404, {"error": f"no such file: {rel}"})
            data = target.read_bytes()
            size = len(data)
            if b"\x00" in data[:8192]:
                return self._send_json(200, {"path": rel, "size": size,
                                             "binary": True, "content": ""})
            text = data[:512 * 1024].decode("utf-8", errors="replace")
            return self._send_json(200, {"path": rel, "size": size,
                                         "binary": False, "content": text,
                                         "truncated": size > 512 * 1024})

        def _handle_file_write(self, payload: dict, create_only: bool = False):
            from core.checkpoints import create_checkpoint
            from core.workspace import safe_workspace_path
            rel = str(payload.get("path") or "")
            content = str(payload.get("content") or "")
            if not rel:
                return self._send_json(400, {"error": "path is required"})
            with lock:
                try:
                    target = safe_workspace_path(agent.workspace, rel)
                    if create_only and target.exists():
                        return self._send_json(400, {"error": f"file already exists: {rel}"})
                    if target.is_dir():
                        return self._send_json(400, {"error": f"path is a folder: {rel}"})
                    checkpoint = None
                    if target.exists():
                        checkpoint = create_checkpoint(agent.workspace, [rel],
                                                       label="before editor save")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                except (ValueError, OSError) as exc:
                    return self._send_json(400, {"error": str(exc)})
                rel_shown = target.relative_to(Path(agent.workspace).resolve()).as_posix()
            self._send_json(200, {"ok": True, "path": rel_shown,
                                  "size": len(content.encode("utf-8")),
                                  "checkpoint": (checkpoint or {}).get("id")})

        def _handle_file_delete(self, payload: dict):
            from core.checkpoints import create_checkpoint
            from core.workspace import safe_workspace_path
            rel = str(payload.get("path") or "")
            if not rel:
                return self._send_json(400, {"error": "path is required"})
            with lock:
                try:
                    target = safe_workspace_path(agent.workspace, rel)
                    root = Path(agent.workspace).resolve()
                    if target == root:
                        return self._send_json(400, {"error": "cannot delete the workspace root"})
                    if not target.exists():
                        return self._send_json(404, {"error": f"no such path: {rel}"})
                    checkpoint = create_checkpoint(agent.workspace, [rel],
                                                   label="before delete")
                    if target.is_dir():
                        if any(target.iterdir()):
                            return self._send_json(400, {"error": "folder is not empty"})
                        target.rmdir()
                    else:
                        target.unlink()
                except (ValueError, OSError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, "deleted": rel,
                                  "checkpoint": (checkpoint or {}).get("id")})

        def _handle_file_rename(self, payload: dict):
            from core.checkpoints import create_checkpoint
            from core.workspace import safe_workspace_path
            src_rel = str(payload.get("from") or payload.get("path") or "")
            dst_rel = str(payload.get("to") or "")
            if not src_rel or not dst_rel:
                return self._send_json(400, {"error": "from and to are required"})
            with lock:
                try:
                    src = safe_workspace_path(agent.workspace, src_rel)
                    dst = safe_workspace_path(agent.workspace, dst_rel)
                    if not src.exists():
                        return self._send_json(404, {"error": f"no such path: {src_rel}"})
                    if dst.exists():
                        return self._send_json(400, {"error": f"destination exists: {dst_rel}"})
                    create_checkpoint(agent.workspace, [src_rel], label="before rename")
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                except (ValueError, OSError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, "from": src_rel, "to": dst_rel})

        def _terminal_blocked(self) -> bool:
            return False  # Auto/Manual: the user's own terminal is never gated

        def _handle_terminal(self, payload: dict, background: bool = False):
            command = str(payload.get("command") or "").strip()
            if not command:
                return self._send_json(400, {"error": "command is required"})
            if self._terminal_blocked():
                return self._send_json(403, {"error": "Terminal is disabled right now."})
            run_fn = agent.tools.get("run_command")
            if run_fn is None:
                return self._send_json(500, {"error": "run_command tool unavailable"})
            if not background:
                with lock:
                    output = run_fn(command)
                return self._send_json(200, {"ok": True, "command": command,
                                             "output": output, "background": False})
            with bg_lock:
                task_id = f"task-{len(bg_tasks) + 1}-{int(time.time() * 1000) % 100000}"
                task = {"id": task_id, "command": command, "status": "running",
                        "output": "", "started_at": time.strftime("%H:%M:%S")}
                bg_tasks[task_id] = task

            def _run():
                try:
                    result = run_fn(command)
                except Exception as exc:  # noqa: BLE001 — reported to the UI
                    result = f"ERROR: {type(exc).__name__}: {exc}"
                with bg_lock:
                    task["output"] = result
                    task["status"] = "done"
                    task["finished_at"] = time.strftime("%H:%M:%S")

            threading.Thread(target=_run, daemon=True).start()
            self._send_json(200, {"ok": True, "id": task_id, "command": command,
                                  "status": "running", "background": True})

        def _tasks_payload(self) -> dict:
            with bg_lock:
                tasks = [dict(t) for t in bg_tasks.values()]
            tasks.sort(key=lambda t: t.get("started_at", ""), reverse=True)
            return {"tasks": tasks[:20]}

        def _git(self, args: list[str], timeout: int = 15):
            return subprocess.run(["git", *args], cwd=str(agent.workspace),
                                  capture_output=True, text=True, timeout=timeout)

        def _git_payload(self) -> dict:
            with lock:
                workspace_ok = Path(agent.workspace).is_dir()
            if not workspace_ok:
                return {"is_repo": False, "branch": None, "status": [], "diff": "", "log": []}
            try:
                probe = self._git(["rev-parse", "--is-inside-work-tree"], timeout=5)
            except (OSError, subprocess.SubprocessError):
                probe = None
            if probe is None or probe.returncode != 0:
                return {"is_repo": False, "branch": None, "status": [], "diff": "", "log": [],
                    "numstat": []}
            def _out(args, cap=20000):
                try:
                    proc = self._git(args)
                    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
                except (OSError, subprocess.SubprocessError) as exc:
                    text = f"ERROR: {exc}"
                return text[:cap]
            status_text = _out(["status", "--porcelain"])
            diff_text = _out(["diff", "--stat"]) + "\n" + _out(["diff"])
            log_text = _out(["log", "--oneline", "-8"])
            numstat = []
            for _ln in _out(["diff", "--numstat"]).splitlines():
                _parts = _ln.split("\t")
                if len(_parts) >= 3:
                    numstat.append({"added": _parts[0], "deleted": _parts[1],
                                    "path": _parts[2]})
            return {"is_repo": True, "numstat": numstat,
                    "branch": self._git_branch(agent.workspace),
                    "status": [ln for ln in status_text.splitlines() if ln.strip()],
                    "diff": diff_text.strip()[:30000],
                    "log": [ln for ln in log_text.splitlines() if ln.strip()]}

        def _handle_git_commit(self, payload: dict):
            message = str(payload.get("message") or "").strip()
            if not message:
                return self._send_json(400, {"error": "commit message is required"})
            if self._terminal_blocked():
                return self._send_json(403, {"error": "Git writes are disabled right now."})
            with lock:
                try:
                    self._git(["add", "-A"])
                    proc = self._git(["commit", "-m", message], timeout=60)
                except (OSError, subprocess.SubprocessError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            output = ((proc.stdout or "") + (proc.stderr or "")).strip()
            if proc.returncode != 0:
                return self._send_json(400, {"error": output or "git commit failed",
                                             "output": output})
            self._send_json(200, {"ok": True, "output": output})

        def _handle_git_push(self):
            if self._terminal_blocked():
                return self._send_json(403, {"error": "Git writes are disabled right now."})
            with lock:
                try:
                    proc = self._git(["push"], timeout=120)
                except (OSError, subprocess.SubprocessError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            output = ((proc.stdout or "") + (proc.stderr or "")).strip()
            if proc.returncode != 0:
                return self._send_json(400, {"error": output or "git push failed",
                                             "output": output})
            self._send_json(200, {"ok": True, "output": output})

        def _checkpoints_payload(self) -> dict:
            from core.checkpoints import list_checkpoints
            with lock:
                workspace = agent.workspace
            return {"checkpoints": list_checkpoints(workspace)}

        def _handle_checkpoint_restore(self, payload: dict):
            from core.checkpoints import restore_checkpoint
            ckpt_id = str(payload.get("id") or "")
            if not ckpt_id:
                return self._send_json(400, {"error": "checkpoint id is required"})
            with lock:
                try:
                    result = restore_checkpoint(agent.workspace, ckpt_id)
                except (ValueError, OSError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, **result})

        def _current_session_payload(self) -> dict:
            from core.sessions import load_session
            with lock:
                name = getattr(agent, "current_session", "current")
                workspace = agent.workspace
            data = load_session(workspace, name) or {}
            return {"name": name, "title": data.get("title", name),
                    "messages": data.get("messages") or []}

        def _sessions_payload(self) -> dict:
            with lock:
                current = getattr(agent, "current_session", "current")
                listed = (agent.list_named_sessions()
                          if hasattr(agent, "list_named_sessions") else [])
            return {"current": current, "sessions": listed}

        def _handle_session_new(self, payload: dict):
            title = str(payload.get("title") or payload.get("name") or "")
            with lock:
                try:
                    record = agent.new_session(title)
                except (ValueError, OSError, AttributeError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, "session": record,
                                  **self._sessions_payload()})

        def _handle_session_switch(self, payload: dict):
            name = str(payload.get("name") or "")
            if not name:
                return self._send_json(400, {"error": "session name is required"})
            with lock:
                try:
                    record = agent.switch_session(name)
                except (ValueError, OSError, AttributeError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, "session": record,
                                  **self._sessions_payload()})

        def _handle_session_delete(self, payload: dict):
            name = str(payload.get("name") or "")
            with lock:
                removed = (agent.delete_named_session(name)
                           if hasattr(agent, "delete_named_session") else False)
            self._send_json(200, {"ok": True, "removed": removed,
                                  **self._sessions_payload()})

        def _handle_session_flag(self, payload: dict):
            name = str(payload.get("name") or "")
            if not name:
                return self._send_json(400, {"error": "session name is required"})
            title = payload.get("title")
            pinned = payload.get("pinned")
            archived = payload.get("archived")
            with lock:
                record = (agent.set_session_meta(
                    name,
                    title=str(title) if title is not None else None,
                    pinned=(None if pinned is None else bool(pinned)),
                    archived=(None if archived is None else bool(archived)))
                    if hasattr(agent, "set_session_meta") else None)
            if record is None:
                return self._send_json(404, {"error": f"no session named {name!r}"})
            self._send_json(200, {"ok": True, "session": record,
                                  **self._sessions_payload()})

        def _handle_approval_decide(self, payload: dict):
            approval_id = str(payload.get("id") or "")
            approve = bool(payload.get("approve"))
            decided = (agent.decide_approval(approval_id, approve)
                       if hasattr(agent, "decide_approval") else False)
            if not decided:
                return self._send_json(404, {"error": f"no pending approval: {approval_id!r}"})
            self._send_json(200, {"ok": True, "id": approval_id, "approved": approve})

        # -- MCP manager (server registry; executable probe) --
        @staticmethod
        def _mcp_file() -> Path:
            home = Path(os.environ.get("LITECODE_HOME") or Path.home() / ".litecode").expanduser()
            return home / "mcp.json"

        def _mcp_load(self) -> list[dict]:
            path = self._mcp_file()
            if not path.is_file():
                return []
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                servers = data.get("servers") if isinstance(data, dict) else data
                return servers if isinstance(servers, list) else []
            except (OSError, ValueError):
                return []

        def _mcp_save(self, servers: list[dict]):
            path = self._mcp_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"servers": servers}, indent=2) + "\n",
                            encoding="utf-8")

        def _mcp_payload(self) -> dict:
            return {"servers": self._mcp_load(), "file": str(self._mcp_file())}

        def _handle_mcp_add(self, payload: dict):
            name = str(payload.get("name") or "").strip()
            command = str(payload.get("command") or "").strip()
            if not name or not command:
                return self._send_json(400, {"error": "name and command are required"})
            args = payload.get("args") or []
            if isinstance(args, str):
                args = args.split()
            servers = [s for s in self._mcp_load() if s.get("name") != name]
            record = {"name": name, "command": command,
                      "args": [str(a) for a in args],
                      "env": payload.get("env") if isinstance(payload.get("env"), dict) else {}}
            servers.append(record)
            self._mcp_save(servers)
            self._send_json(200, {"ok": True, "server": record, "servers": servers})

        def _handle_mcp_remove(self, payload: dict):
            name = str(payload.get("name") or "")
            servers = [s for s in self._mcp_load() if s.get("name") != name]
            self._mcp_save(servers)
            self._send_json(200, {"ok": True, "servers": servers})

        def _handle_mcp_test(self, payload: dict):
            name = str(payload.get("name") or "")
            command = str(payload.get("command") or "")
            if not command:
                for server in self._mcp_load():
                    if server.get("name") == name:
                        command = str(server.get("command") or "")
                        break
            if not command:
                return self._send_json(400, {"error": "unknown MCP server (no command found)"})
            found = shutil.which(command) or (command if Path(command).is_file() else None)
            if found:
                self._send_json(200, {"ok": True, "name": name, "command": command,
                                      "found": found,
                                      "detail": f"Executable found: {found}. "
                                                "LiteCode loads MCP tools via its provider/tool runtime."})
            else:
                self._send_json(200, {"ok": False, "name": name, "command": command,
                                      "found": None,
                                      "detail": f"Command not found on PATH: {command}"})

        def _handle_preview(self, path: str):
            import mimetypes as _mimetypes
            from core.workspace import safe_workspace_path
            clean = urlparse(path).path
            rel = clean[len("/api/preview"):].lstrip("/") or "index.html"
            if _is_sensitive_rel(rel):
                return self._reject(403, "sensitive file is not exposed over the API")
            try:
                with lock:
                    target = safe_workspace_path(agent.workspace, rel)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            if target.is_dir():
                index = target / "index.html"
                if index.is_file():
                    target = index
                else:
                    listing = ("<!doctype html><title>Preview</title>"
                               "<body style='font-family:sans-serif;background:#171512;color:#eae7e1;padding:2rem'>"
                               "<h2>No index.html in this workspace yet</h2>"
                               "<p>Create an <code>index.html</code> in the workspace, "
                               "then refresh the preview.</p></body>")
                    return self._send(200, listing.encode("utf-8"),
                                      "text/html; charset=utf-8")
            if not target.is_file():
                if rel == "index.html" or rel.endswith("/index.html"):
                    page = ("<!doctype html><title>Preview</title>"
                            "<body style='font-family:sans-serif;background:#171512;color:#eae7e1;padding:2rem'>"
                            "<h2>No index.html in this workspace yet</h2>"
                            "<p>Create an <code>index.html</code> in the workspace, "
                            "then hit ↻ Refresh preview.</p></body>")
                    return self._send(200, page.encode("utf-8"),
                                      "text/html; charset=utf-8")
                return self._send_json(404, {"error": f"no such file: {rel}"})
            data = target.read_bytes()[:5 * 1024 * 1024]
            mime = _mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if mime.startswith("text/") or mime in ("application/javascript", "application/json"):
                mime += "; charset=utf-8"
            self._send(200, data, mime)

        def _handle_chat(self, payload: dict):
            message = str(payload.get("message") or "").strip()
            attachments_payload = payload.get("attachments") or []
            if attachments_payload and not isinstance(attachments_payload, list):
                return self._send_json(400, {"error": "attachments must be a list"})
            if not message and attachments_payload:
                message = "Please use the attached file(s)."
            if not message:
                return self._send_json(400, {"error": "message is required"})
            if payload.get("side"):
                # Side chat (Ctrl+;): read-only Q&A against a slice of history.
                # The main conversation, mode and autosave are untouched.
                with lock:
                    _saved_messages = list(agent.messages)
                    _saved_mode = getattr(agent, "permission_mode", "auto")
                    _saved_cb = getattr(agent, "approval_callback", None)
                    try:
                        agent.permission_mode = "manual"  # + auto-deny below = read-only
                        agent.approval_callback = lambda *a, **k: False
                        agent.messages = (([_saved_messages[0]] if _saved_messages else [])
                                          + _saved_messages[-8:])
                        _side_reply = agent.run_turn(message)
                    except Exception as _exc:  # noqa: BLE001 — reported to UI
                        _side_reply = f"ERROR: {type(_exc).__name__}: {_exc}"
                    finally:
                        agent.messages = _saved_messages
                        agent.permission_mode = _saved_mode
                        agent.approval_callback = _saved_cb
                return self._send_json(200, {"reply": _side_reply, "side": True})
            buffer = io.StringIO()
            records: list[dict] = []
            reply = ""
            with lock:  # one agent, one conversation — serialise turns
                # Save picked/uploaded files+images into the workspace first,
                # then let the prompt reference them (text is inlined).
                if attachments_payload:
                    from core.attachments import (
                        build_attachment_context,
                        save_attachments,
                    )
                    try:
                        records = save_attachments(agent.workspace,
                                                      attachments_payload)
                    except (ValueError, OSError) as exc:
                        return self._send_json(
                            400, {"error": f"attachment error: {exc}"})
                    if records and not message.startswith(("/", "!")):
                        message = (f"{message}\n\n"
                                   f"{build_attachment_context(records)}")
                try:
                    with contextlib.redirect_stdout(buffer):
                        if message.startswith("!") and len(message) > 1:
                            bash_cmd = message[1:].strip()
                            run_fn = agent.tools.get("run_command")
                            output = (run_fn(bash_cmd) if run_fn else
                                      "ERROR: run_command tool unavailable")
                            reply = f"$ {bash_cmd}\n\n```\n{output}\n```"
                            buffer.write(f"[BASH] run_command {bash_cmd[:60]}\n")
                        elif message.startswith("/"):
                            try:
                                litecode_main.handle_slash(
                                    agent, message,
                                    agent.router.provider == "mock")
                                reply = buffer.getvalue().strip()
                            except KeyboardInterrupt:
                                reply = ("(In the browser UI this does not exit — "
                                         "stop the server with Ctrl+C in its terminal.)")
                            if records:
                                saved = ", ".join(
                                    r.get("display_path") or r.get("path", "?")
                                    for r in records)
                                reply += f"\n\nAttachments saved to workspace: {saved}"
                        else:
                            reply = agent.run_turn(self._expand_mentions(message))
                            if hasattr(agent, "save_current_session"):
                                try:
                                    agent.save_current_session()
                                except Exception:
                                    pass  # autosave must never break a turn
                except Exception as exc:  # never 500 the page on a tool error
                    reply = f"ERROR: {type(exc).__name__}: {exc}"
            events = [ln.strip() for ln in buffer.getvalue().splitlines()
                      if ln.strip().startswith("[")]
            from core.todos import load_todos as _load_todos
            self._send_json(200, {
                "reply": reply,
                "events": events,
                "provider": agent.router.last_provider or agent.router.provider,
                "permission_mode": getattr(agent, "permission_mode", "auto"),
                "context": (agent.context_stats()
                            if hasattr(agent, "context_stats") else {}),
                "todos": _load_todos(agent.workspace),
                "attachments": [{
                    "name": r.get("name"), "path": r.get("path"),
                    "display_path": r.get("display_path"), "kind": r.get("kind"),
                    "mime": r.get("mime"), "size": r.get("size"),
                } for r in records],
            })

        def _handle_model(self, payload: dict):
            name = str(payload.get("provider") or "").strip()
            if not name:
                return self._send_json(400, {"error": "provider is required"})
            with lock:
                try:
                    current = agent.router.switch(name)
                except ValueError as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, "provider": current})

        # -- Workspace (PC / cloud / GitHub) -----------------------------
        def _workspace_payload(self) -> dict:
            from core.workspace import workspace_presets
            return {
                "ok": True,
                "workspace": str(agent.workspace),
                "workspace_name": Path(agent.workspace).name or str(agent.workspace),
                "skills": [s.name for s in agent.skills],
                "presets": workspace_presets(),
            }

        def _handle_workspace_switch(self, payload: dict):
            target = str(payload.get("path") or payload.get("target") or "").strip()
            if not target:
                return self._send_json(400, {"error": "path is required"})
            create = bool(payload.get("create"))
            with lock:
                try:
                    agent.switch_workspace(target, create=create)
                except ValueError as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, self._workspace_payload())

        def _handle_workspace_clone(self, payload: dict):
            url = str(payload.get("url") or "").strip()
            if not url:
                return self._send_json(400, {"error": "url is required"})
            from core.workspace import clone_github_workspace
            try:
                path = clone_github_workspace(url)  # network op outside the lock
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            with lock:
                agent.switch_workspace(str(path))
            self._send_json(200, self._workspace_payload())

        # -- Folder/file picker, Drive+Colab, portable skills -------------
        def _handle_browse(self):
            qs = parse_qs(urlparse(self.path).query)
            target = (qs.get("path") or [""])[0]
            include_files = (qs.get("files") or [""])[0] in ("1", "true", "yes")
            from core.workspace import browse_directory
            try:
                data = browse_directory(target, include_files=include_files,
                                        workspace=agent.workspace)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            self._send_json(200, data)

        def _drive_payload(self) -> dict:
            from core.workspace import detect_drive_folder, drive_folder_candidates
            return {
                "detected": detect_drive_folder(),
                "candidates": drive_folder_candidates(),
                "colab_url": "https://colab.research.google.com/",
                "notebook_url": "/api/colab/notebook",
                "instructions": (
                    "Local PC: install Google Drive for desktop, pick its synced "
                    "folder as the workspace (files then sync to My Drive). "
                    "Colab T4: open the notebook, run drive.mount('/content/drive'), "
                    "and work in /content/drive/MyDrive — same files, GPU renders."),
            }

        def _handle_colab_notebook(self):
            notebook = ROOT / "templates" / "render_colab.ipynb"
            if not notebook.is_file():
                return self._send_json(404, {"error": "Colab template not found"})
            self._send(200, notebook.read_bytes(), "application/json", {
                "Content-Disposition": 'attachment; filename="render_colab.ipynb"',
            })

        def _skills_payload(self) -> dict:
            from core.skill_portability import (
                global_skills_dir,
                list_skill_records,
                workspace_skills_dir,
            )
            with lock:
                workspace = agent.workspace
            return {
                "skills": list_skill_records(workspace),
                "workspace_dir": str(workspace_skills_dir(workspace)),
                "global_dir": str(global_skills_dir()),
            }

        @staticmethod
        def _decode_b64_payload(value: str) -> bytes:
            text = str(value or "")
            if text.startswith("data:"):
                _header, _, payload = text.partition(",")
                text = payload
            return base64.b64decode(text, validate=False)

        def _handle_skill_save(self, payload: dict):
            from core.skill_portability import list_skill_records, save_skill
            scope = str(payload.get("scope") or "workspace").strip().lower()
            with lock:
                try:
                    record = save_skill(
                        agent.workspace,
                        name=str(payload.get("name") or ""),
                        description=str(payload.get("description") or ""),
                        instructions=str(payload.get("instructions") or ""),
                        content=str(payload.get("content") or ""),
                        scope=scope)
                    agent.reload_skills()
                    skills = list_skill_records(agent.workspace)
                except (ValueError, OSError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, "skill": record, "skills": skills})

        def _handle_skill_import(self, payload: dict):
            from core.skill_portability import (
                import_skill_data,
                import_skill_from_path,
                list_skill_records,
            )
            scope = str(payload.get("scope") or "workspace").strip().lower()
            with lock:
                try:
                    if payload.get("path"):
                        records = import_skill_from_path(
                            agent.workspace, str(payload["path"]), scope=scope)
                    else:
                        filename = str(payload.get("filename") or "skill.md")
                        if payload.get("data_url") or payload.get("data_base64"):
                            raw = self._decode_b64_payload(
                                str(payload.get("data_url")
                                    or payload.get("data_base64")))
                        elif payload.get("content") is not None:
                            raw = str(payload["content"]).encode("utf-8")
                        else:
                            return self._send_json(400, {
                                "error": "import needs path, data_url, or content"})
                        records = import_skill_data(agent.workspace, filename,
                                                    raw, scope=scope)
                    agent.reload_skills()
                    skills = list_skill_records(agent.workspace)
                except (ValueError, OSError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, "imported": records, "skills": skills})

        def _handle_skill_export(self, payload: dict):
            from core.skill_portability import export_skill
            name = str(payload.get("name") or "").strip()
            fmt = str(payload.get("format") or payload.get("fmt") or "file")
            if not name:
                return self._send_json(400, {"error": "skill name is required"})
            with lock:
                try:
                    filename, data, content_type = export_skill(
                        agent.workspace, name, fmt=fmt)
                except (ValueError, OSError) as exc:
                    return self._send_json(400, {"error": str(exc)})
            safe_name = filename.replace('"', "")
            self._send(200, data, content_type, {
                "Content-Disposition": f'attachment; filename="{safe_name}"',
            })

        # -- BYOM providers ---------------------------------------------
        def _handle_provider_add(self, payload: dict):
            name = str(payload.get("name") or "").strip()
            cfg = {
                "base_url": str(payload.get("base_url") or "").strip(),
                "model": str(payload.get("model") or "").strip(),
                "protocol": str(payload.get("protocol") or "openai").strip().lower(),
            }
            if payload.get("api_key_env"):
                cfg["api_key_env"] = str(payload["api_key_env"]).strip()
            if payload.get("api_key"):
                cfg["api_key"] = str(payload["api_key"])  # saved 0600, user file only
            if payload.get("requires_key") is False:
                cfg["requires_key"] = False
            if not name or not cfg["base_url"] or not cfg["model"]:
                return self._send_json(400, {"error": "name, base_url and model are required"})
            with lock:
                try:
                    agent.router.add_custom_provider(name, cfg, persist=True)
                except ValueError as exc:
                    return self._send_json(400, {"error": str(exc)})
            self._send_json(200, {"ok": True, "provider": name.strip().lower(),
                                  "providers": agent.router.list_providers()})

        def _handle_provider_remove(self, payload: dict):
            name = str(payload.get("name") or "").strip()
            if not name:
                return self._send_json(400, {"error": "name is required"})
            with lock:
                removed = agent.router.remove_custom_provider(name)
            self._send_json(200, {"ok": True, "removed": bool(removed),
                                  "providers": agent.router.list_providers()})

        def _handle_provider_test(self, payload: dict):
            name = str(payload.get("name") or "").strip()
            if not name:
                return self._send_json(400, {"error": "name is required"})
            with lock:
                result = agent.router.test_provider(name)
            self._send_json(200, result)

        # -- IoT hub ----------------------------------------------------
        def _iot_cfg(self) -> dict:
            cfg = agent.config.get("iot", {}) if isinstance(agent.config, dict) else {}
            return cfg if isinstance(cfg, dict) else {}

        def _iot_db_path(self) -> Path:
            raw = Path(str(self._iot_cfg().get("database", "iot_telemetry.db")))
            return raw if raw.is_absolute() else Path(agent.workspace) / raw

        def _iot_status(self) -> dict:
            cfg = self._iot_cfg()
            db_path = self._iot_db_path()
            readings_count = 0
            if db_path.is_file():
                try:
                    from iot.storage import TelemetryStore
                    with TelemetryStore(db_path) as store:
                        readings_count = store.count()
                except Exception:
                    readings_count = 0
            rules_count = 0
            try:
                from iot.rules import RulesEngine
                rules_file = Path(str(cfg.get("rules_file", "iot_rules.json")))
                if not rules_file.is_absolute():
                    rules_file = ROOT / rules_file
                if rules_file.is_file():
                    rules_count = len(RulesEngine.load(rules_file).rules)
            except Exception:
                rules_count = 0
            serial_ports: list[str] = []
            try:
                from iot.sensors import list_serial_ports
                serial_ports = list_serial_ports()
            except Exception:
                serial_ports = []
            return {
                "mqtt_host": cfg.get("mqtt_host", "127.0.0.1"),
                "mqtt_port": cfg.get("mqtt_port", 1883),
                "database": str(db_path),
                "readings_stored": readings_count,
                "rules": rules_count,
                "serial_ports": serial_ports,
                "last_discovery": state.get("iot_devices", []),
            }

        def _iot_discover(self, payload: dict):
            network = str(payload.get("network") or "127.0.0.1/24")
            timeout = float(payload.get("timeout_seconds") or 0.7)
            start = time.perf_counter()
            try:
                from iot.discovery import scan_network
                devices = [d.to_dict() for d in scan_network(network, timeout=timeout)]
            except Exception as exc:
                return self._send_json(400, {"error": f"{type(exc).__name__}: {exc}"})
            state["iot_devices"] = devices
            self._send_json(200, {"network": network, "count": len(devices),
                                  "devices": devices,
                                  "duration_ms": round((time.perf_counter() - start) * 1000, 1)})

        def _iot_virtual(self, payload: dict):
            from iot.sensors import virtual_readings
            readings = [r.to_dict() for r in virtual_readings(
                str(payload.get("sensor_type") or "dht22"),
                str(payload.get("device") or "virtual-1"))]
            stored = 0
            if payload.get("store"):
                from iot.storage import TelemetryStore
                with TelemetryStore(self._iot_db_path()) as store:
                    stored = store.add_readings(readings)
            self._send_json(200, {"readings": readings, "stored": stored})

        def _iot_poll(self, payload: dict):
            targets = payload.get("targets")
            if not isinstance(targets, list) or not targets:
                return self._send_json(400, {"error": "targets (list) is required"})
            timeout = float(payload.get("timeout_seconds") or 3.0)
            start = time.perf_counter()
            from iot.sensors import poll_http_targets
            results = poll_http_targets(targets, timeout=timeout)
            readings = [r for res in results for r in res["readings"]]
            errors = [{"device": r["device"], "url": r["url"], "error": r.get("error")}
                      for r in results if not r["ok"]]
            stored = 0
            if payload.get("store", True) and readings:
                from iot.storage import TelemetryStore
                with TelemetryStore(self._iot_db_path()) as store:
                    stored = store.add_readings(readings)
            self._send_json(200, {"readings": readings, "errors": errors,
                                  "stored": stored,
                                  "duration_ms": round((time.perf_counter() - start) * 1000, 1)})

    return Handler


def make_server(host: str = "127.0.0.1", port: int = 8765,
                agent=None, workspace: str | Path = ".",
                provider: str | None = None, mock: bool = False,
                auth_token: str = "", allow_remote: bool = False) -> _Server:
    """Create (but do not start) the UI server. Used by tests too.

    ``auth_token`` enables the centralized /api/* token check; ``allow_remote``
    records that the caller explicitly opted into a non-loopback bind.
    """
    if agent is None:
        agent = litecode_main.Agent(Path(workspace).expanduser().resolve(),
                                     provider=provider, mock=mock)
    state = {"agent": agent, "lock": threading.Lock(),
             "index_html": _load_index(), "iot_devices": [],
             "auth_token": auth_token or "", "allow_remote": allow_remote}
    server = _Server((host, port), _make_handler(state))
    server.agent = agent  # type: ignore[attr-defined]
    server.state = state  # type: ignore[attr-defined]
    return server


def _resolve_token(cfg: dict | None) -> str:
    cfg = cfg if isinstance(cfg, dict) else {}
    return str(cfg.get("token") or os.environ.get("LITECODE_WEB_TOKEN") or "")


def serve(host: str = "127.0.0.1", port: int = 8765,
          auth_token: str = "", allow_remote: bool = False,
          **agent_kwargs) -> int:
    # Bind guard: refuse unsafe remote binds before any socket is opened.
    guard = _bind_guard(host, allow_remote, auth_token)
    if guard:
        print(f"ERROR: {guard}")
        return 2
    server = make_server(host=host, port=port, auth_token=auth_token,
                         allow_remote=allow_remote, **agent_kwargs)
    agent = server.agent  # type: ignore[attr-defined]
    bound_host, bound_port = server.server_address[:2]
    auth_note = ""
    if auth_token:
        auth_note = "  [auth token required on /api/*]"
    elif _is_remote_host(host):
        auth_note = "  [NO AUTH TOKEN — set webui.token or LITECODE_WEB_TOKEN]"
    print(f"LiteCode web UI: http://{bound_host}:{bound_port}  "
          f"[{litecode_main.safety_guard.get_mode()}]  "
          f"provider={agent.router.provider}  "
          f"keys: {', '.join(agent.router.available_providers()) or 'none (mock / set a free key)'}"
          f"{auth_note}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nLiteCode web UI stopped.")
    finally:
        server.shutdown()
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="litecode-webui", description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--model", choices=["gemini", "openrouter", "groq", "mock"])
    parser.add_argument("--mock", action="store_true",
                        help="Offline mock provider (no API key needed)")
    parser.add_argument("--allow-remote", action="store_true",
                        help="Allow binding beyond loopback (requires a token)")
    args = parser.parse_args(argv)
    cfg = {}
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8")).get("webui", {})
    except (OSError, ValueError):
        cfg = {}
    return serve(host=args.host, port=args.port,
                 auth_token=_resolve_token(cfg),
                 allow_remote=args.allow_remote,
                 workspace=args.workspace, provider=args.model, mock=args.mock)


if __name__ == "__main__":
    raise SystemExit(main())

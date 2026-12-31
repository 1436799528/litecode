#!/usr/bin/env python3
"""LiteCode — ultra-light Claude Code-style agent for low-spec PCs.

Local laptop edits code (stdlib only, <40 MB, instant start); heavy
renders are blocked locally by the GPU safety guard and offloaded to a
free Google Colab T4 via the git_sync / colab_offload plugins.

Usage:
    export GEMINI_API_KEY=...        # or OPENROUTER_API_KEY / GROQ_API_KEY
    python litecode.py               # interactive REPL
    python litecode.py --once "fix the bug in src/main.ts"
    python litecode.py --model openrouter
    python litecode.py --mock        # offline demo, no key needed
    python litecode.py --web         # browser chat UI on http://127.0.0.1:8765

Slash commands: /skills /plugins /tools /model <name> /gpu /clear /help /exit
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
import threading
import time
from pathlib import Path

# Make `core`/`tools` importable when launched from any directory.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import safety_guard  # noqa: E402
from core.llm_router import LLMRouter, NoProviderAvailable, load_config  # noqa: E402
from core.plugin_loader import get_all_tools, list_plugins, load_plugins  # noqa: E402
from core.skill_loader import format_skills_for_prompt, list_skills, load_skills  # noqa: E402
from core.skill_portability import (  # noqa: E402
    export_skill as export_portable_skill,
    import_skill_from_path,
    list_skill_records,
    save_skill as save_portable_skill,
)
from core.attachments import attachment_context_for_paths  # noqa: E402
from core.checkpoints import create_checkpoint, list_checkpoints, restore_checkpoint  # noqa: E402
from core.sessions import (  # noqa: E402
    delete_session,
    list_sessions,
    load_session,
    save_session,
    slugify_session,
    update_session_meta,
)
from core.todos import format_todos, load_todos, save_todos  # noqa: E402
from core.workspace import (  # noqa: E402
    append_workspace_memory,
    browse_directory,
    clone_github_workspace,
    detect_drive_folder as detect_drive,
    memory_path,
    read_workspace_memory,
    resolve_workspace_path,
    workspace_presets,
)
from tools import filesystem, terminal, web  # noqa: E402

VERSION = "1.0.0"

BASE_SYSTEM_PROMPT = """You are LiteCode, a fast coding agent running on a low-spec laptop.
You work by calling tools: read/edit files surgically, search code, run cheap
commands (tests/lint), and fetch docs. Prefer edit_file over rewriting whole files.
Never attempt a heavy local render (Remotion/FFmpeg/Blender) when the machine
has no GPU — the safety guard will block it; instead use the git_sync and
colab_offload plugins and follow the loaded skills. Be concise and actionable.
For multi-step work, maintain a task list with update_todos (exactly one
in_progress item; mark items completed as you finish). Permission modes are
AUTO (act directly; shell commands, git pushes and out-of-workspace writes
pause for approval) and MANUAL (every write/shell tool waits for approval)."""


# --------------------------------------------------------------------------
# Tool registry
# --------------------------------------------------------------------------
def _infer_schema(fn) -> dict:
    """Build a minimal OpenAI-style schema from a callable's annotations."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {"type": "function", "function": {
            "name": fn.__name__, "description": (fn.__doc__ or "").strip(),
            "parameters": {"type": "object", "properties": {}, "required": []}}}
    props, required = {}, []
    type_map = {str: "string", int: "integer", float: "number", bool: "boolean"}
    for pname, param in sig.parameters.items():
        if pname == "self":
            continue
        kind = type_map.get(param.annotation, "string") \
            if isinstance(param.annotation, type) else "string"
        props[pname] = {"type": kind}
        if param.default is inspect.Parameter.empty:
            required.append(pname)
    return {"type": "function", "function": {
        "name": fn.__name__,
        "description": (fn.__doc__ or fn.__name__).strip().splitlines()[0],
        "parameters": {"type": "object", "properties": props, "required": required}}}


def build_registry(workspace: Path):
    """Return (tools_dict, schemas) — built-ins + auto-loaded plugins."""
    tools = {
        "list_files": filesystem.list_files,
        "search_code": filesystem.search_code,
        "read_file": filesystem.read_file,
        "write_file": filesystem.write_file,
        "edit_file": filesystem.edit_file,
        "run_command": terminal.run_command,
        "fetch_url": web.fetch_url,
    }
    schemas = (filesystem.get_tool_definitions()
               + terminal.get_tool_definitions()
               + web.get_tool_definitions())
    schema_names = {s["function"]["name"] for s in schemas}

    plugins = load_plugins(ROOT / "plugins")
    for name, fn in get_all_tools(plugins).items():
        if name not in tools:  # built-ins win on a name collision
            tools[name] = fn
            if name not in schema_names:
                schemas.append(_infer_schema(fn))
    return tools, schemas, plugins


BADGES = {
    "read_file": "[READ]", "list_files": "[READ]", "search_code": "[READ]",
    "fetch_url": "[READ]", "write_file": "[WRITE]", "edit_file": "[EDIT]",
    "run_command": "[BASH]",
}
PLACEHOLDER = "--"  # (kept tiny: badge lookup falls back to [PLUGIN])


def badge_for(tool_name: str) -> str:
    return BADGES.get(tool_name, "[PLUGIN]")


PERMISSION_MODES = ("auto", "manual")  # the only two permission modes
_READ_ONLY_TOOL_NAMES = {
    "read_file", "list_files", "search_code", "fetch_url",
    "list_saved_skills", "list_todos", "delegate_task",
}
_READ_ONLY_PREFIXES = ("read_", "list_", "search_", "fetch_", "inspect_", "get_")


def _is_read_only_tool(name: str) -> bool:
    """Read-only tools (no writes, no shell, no side effects) — never gated."""
    if name in _READ_ONLY_TOOL_NAMES:
        return True
    return name.startswith(_READ_ONLY_PREFIXES)


# --------------------------------------------------------------------------
# Agent loop
# --------------------------------------------------------------------------
class Agent:
    def __init__(self, workspace: Path, provider: str | None = None,
                 mock: bool = False, config_path: Path | None = None):
        self.workspace = workspace
        self.config = load_config(config_path)
        self.router = LLMRouter(
            self.config, provider=("mock" if mock else provider),
            workspace=workspace)
        self.tools, self.schemas, self.plugins = build_registry(workspace)
        self.skills = load_skills(workspace)
        self.messages: list[dict] = [{"role": "system", "content": self._system_prompt()}]
        self.max_iterations = int(self.config.get("agent", {}).get("max_iterations", 12))
        self.pending_attachments: list[Path] = []  # CLI /attach + Web UI uploads
        self.permission_mode = "auto"  # auto | manual (only two modes)
        self._all_schemas = list(self.schemas)
        # Approval queue (modes ask/controlled/manual) + audit trail.
        self.approvals: dict[str, dict] = {}
        self._approval_lock = threading.Lock()
        self._approval_seq = 0
        self.approval_callback = None  # callable(record)->bool (CLI prompt / tests)
        self.approval_timeout = 300.0
        self.audit_log: list[dict] = []
        self.current_session = "current"
        # Subagent tool: delegate_task runs a read-only subagent turn.
        self.tools["delegate_task"] = self._delegate_task
        if "delegate_task" not in {s.get("function", {}).get("name") for s in self.schemas}:
            self._all_schemas.append(_infer_schema(self._delegate_task))
            self.schemas = list(self._all_schemas)
        self._restore_last_session()

    def reload_skills(self) -> None:
        """Reload SKILL.md files (after save/import) into the live system prompt."""
        self.skills = load_skills(self.workspace)
        if self.messages:
            self.messages[0] = {"role": "system", "content": self._system_prompt()}

    # -- attachments ------------------------------------------------------
    def attach_path(self, raw_path: str) -> Path:
        """Queue a local file/image to ride along with the next message."""
        candidate = Path(str(raw_path)).expanduser()
        if not candidate.is_absolute():
            browse_base = getattr(self, "_browse_path", None)
            bases = tuple(b for b in (self.workspace, browse_base, Path.cwd()) if b)
            for base in bases:
                if (base / candidate).exists():
                    candidate = base / candidate
                    break
            else:
                candidate = self.workspace / candidate
        candidate = candidate.resolve()
        if not candidate.is_file():
            raise ValueError(f"attachment is not a file: {candidate}")
        if candidate not in self.pending_attachments:
            self.pending_attachments.append(candidate)
        return candidate

    def clear_attachments(self) -> int:
        count = len(self.pending_attachments)
        self.pending_attachments = []
        return count

    def _system_prompt(self) -> str:
        mode = safety_guard.get_mode()
        mode_note = (
            "Hardware mode: CLOUD_GPU_MODE (GPU detected — full renders allowed)."
            if mode == "CLOUD_GPU_MODE" else
            "Hardware mode: LOCAL_SAFE_MODE (no GPU — heavy renders are blocked; "
            "use git_sync + colab_offload for rendering)."
        )
        skills_text = format_skills_for_prompt(self.skills)
        mode_bits = [mode_note]
        if getattr(self, "permission_mode", "auto") == "manual":
            mode_bits.append(
                "Permission mode: MANUAL — every non-read-only tool (file writes, "
                "shell commands) pauses for the user's approval at runtime; "
                "proceed normally and approvals will be requested.")
        else:
            mode_bits.append(
                "Permission mode: AUTO — act directly, no approval prompts; "
                "writes are confined to the workspace (outside targets are "
                "blocked, not asked about).")
        memory_text = read_workspace_memory(self.workspace)
        memory_section = (f"## Project memory (CLAUDE.md in this workspace)\n{memory_text}"
                          if memory_text else "")
        return "\n\n".join(p for p in [BASE_SYSTEM_PROMPT, *mode_bits,
                                       skills_text, memory_section] if p)

    # -- sessions (persisted, resumable) -----------------------------------
    def _restore_last_session(self) -> None:
        try:
            data = load_session(self.workspace, "current")
        except Exception:
            data = None
        if data and data.get("messages"):
            history = [m for m in data["messages"] if isinstance(m, dict)]
            if history:
                self.messages = [self.messages[0], *history]
                self.current_session = "current"

    def save_current_session(self, name: str | None = None) -> dict:
        target = slugify_session(name or self.current_session or "current")
        record = save_session(self.workspace, target, self.messages,
                              title=target)
        if target == "current":
            pass
        else:
            self.current_session = target
            save_session(self.workspace, "current", self.messages, title="current")
        return record

    def list_named_sessions(self) -> list[dict]:
        return list_sessions(self.workspace)

    def new_session(self, title: str = "") -> dict:
        if len(self.messages) > 1:
            self.save_current_session()
        name = slugify_session(title) if title.strip() else slugify_session(
            f"session-{time.strftime('%H%M%S')}")
        self.current_session = name
        self.reset()
        record = save_session(self.workspace, name, self.messages, title=title or name)
        save_session(self.workspace, "current", self.messages, title="current")
        return record

    def switch_session(self, name: str) -> dict:
        if len(self.messages) > 1:
            self.save_current_session()
        data = load_session(self.workspace, name)
        if data is None:
            raise ValueError(f"unknown session {name!r}")
        history = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
        self.messages = [{"role": "system", "content": self._system_prompt()}, *history]
        self.current_session = slugify_session(name)
        save_session(self.workspace, "current", self.messages, title="current")
        return {"name": self.current_session,
                "title": data.get("title", self.current_session),
                "messages": len(history), "history": history}

    def delete_named_session(self, name: str) -> bool:
        return delete_session(self.workspace, name)

    def set_session_meta(self, name: str, title: str | None = None,
                         pinned: bool | None = None, archived: bool | None = None) -> dict | None:
        """Rename / pin / archive a stored session (sidebar ⋯ menu parity)."""
        return update_session_meta(self.workspace, name, title=title,
                                   pinned=pinned, archived=archived)

    # -- approvals + audit ---------------------------------------------------
    def _audit(self, tool: str, status: str, detail: str = "") -> None:
        record = {"time": time.strftime("%H:%M:%S"), "tool": tool,
                  "mode": getattr(self, "permission_mode", "auto"),
                  "status": status, "detail": str(detail)[:200]}
        self.audit_log.append(record)
        self.audit_log = self.audit_log[-200:]
        try:
            path = Path(self.workspace) / ".litecode" / "audit.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        except OSError:
            pass

    def _requires_approval(self, name: str, args: dict) -> bool:
        """Auto/Manual gate — read-only tools never need approval.
        Manual: every non-read-only tool waits for approval.
        Auto: no tool waits (acts directly; out-of-workspace
        write/edit is hard-blocked in _execute instead of asking)."""
        if _is_read_only_tool(name):
            return False
        mode = getattr(self, "permission_mode", "auto")
        # MANUAL: every non-read-only tool waits. AUTO: nothing waits —
        # the user chose Auto precisely so tools just run (workspace
        # confinement + checkpoints still apply; see _execute).
        return mode == "manual"

    def _request_approval(self, name: str, args: dict) -> bool:
        with self._approval_lock:
            self._approval_seq += 1
            approval_id = f"apr-{self._approval_seq}"
            event = threading.Event()
            record = {
                "id": approval_id, "tool": name,
                "args": {k: str(v)[:200] for k, v in list((args or {}).items())[:6]},
                "mode": self.permission_mode,
                "created_at": time.strftime("%H:%M:%S"),
                "_event": event, "_result": None, "status": "pending",
            }
            self.approvals[approval_id] = record
        callback = getattr(self, "approval_callback", None)
        if callback is not None:
            try:
                approved = bool(callback(self._public_approval(record)))
            except Exception:
                approved = False
            record["_result"] = approved
            record["status"] = "approved" if approved else "denied"
            record["_event"].set()
            self._audit(name, "approved" if approved else "denied", approval_id)
            return approved
        approved = record["_event"].wait(timeout=float(self.approval_timeout))
        result = record.get("_result")
        approved = bool(result) if result is not None else False
        record["status"] = "approved" if approved else "denied"
        self._audit(name, "approved" if approved else "denied", approval_id)
        return approved

    @staticmethod
    def _public_approval(record: dict) -> dict:
        return {k: v for k, v in record.items() if not k.startswith("_")}

    def pending_approvals(self) -> list[dict]:
        with self._approval_lock:
            return [self._public_approval(r) for r in self.approvals.values()
                    if r.get("status") == "pending"]

    def decide_approval(self, approval_id: str, approve: bool) -> bool:
        with self._approval_lock:
            record = self.approvals.get(str(approval_id))
        if not record or record.get("status") != "pending":
            return False
        record["_result"] = bool(approve)
        record["status"] = "approved" if approve else "denied"
        record["_event"].set()
        return True

    # -- subagents ------------------------------------------------------------
    def _delegate_task(self, task: str, role: str = "explore") -> str:
        """Delegate a focused subtask to a read-only subagent and return its summary. role: explore|review|test."""
        role = (role or "explore").strip().lower()
        instructions = {
            "explore": "Explore the workspace with read-only tools and report findings concisely with file paths.",
            "review": "Review the relevant code with read-only tools; report bugs, risks, and exact locations.",
            "test": "Inspect how to test the relevant code; run only read-only inspection (no shell) and report the exact commands to run.",
        }.get(role, "Explore the workspace with read-only tools and report findings concisely.")
        sub_messages = [
            {"role": "system",
             "content": (f"You are a LiteCode subagent ({role}). {instructions} "
                         "You cannot edit files or run commands — tools available to you are read-only.")},
            {"role": "user", "content": str(task or "")[:4000]},
        ]
        schemas = [s for s in self._all_schemas
                   if _is_read_only_tool(s.get("function", {}).get("name", ""))]
        try:
            reply = self.router.chat(sub_messages, tools=schemas)
        except Exception as exc:  # subagent failure must not kill the main turn
            return f"ERROR: subagent ({role}) failed: {type(exc).__name__}: {exc}"
        content = (reply.get("content") or "").strip()
        return content or "(subagent returned no summary)"

    # -- permission modes / context (Claude Code parity) -------------------
    def set_permission_mode(self, mode: str) -> str:
        """Switch between the only two permission modes: auto | manual.

        Legacy names map for compatibility: default/accept-edits -> auto;
        ask/controlled/plan/readonly -> manual (there is no read-only mode;
        use Manual + deny at the approval prompt to stay read-only)."""
        normalized = str(mode or "").strip().lower().replace("_", "-")
        aliases = {"default": "auto", "accept": "auto", "accept-edits": "auto",
                   "auto-accept": "auto", "ask": "manual", "ask-first": "manual",
                   "controlled": "manual", "plan": "manual",
                   "readonly": "manual", "read-only": "manual", "read": "manual"}
        normalized = aliases.get(normalized, normalized)
        if normalized not in PERMISSION_MODES:
            raise ValueError(
                f"unknown permission mode {mode!r} (use: {', '.join(PERMISSION_MODES)})")
        self.permission_mode = normalized
        self.schemas = list(self._all_schemas)
        self.reload_skills()  # refreshes the system prompt (mode note included)
        return normalized

    def compact(self) -> int:
        """Summarise-and-drop old turns (like Claude's /compact). Returns messages removed."""
        if not self.messages:
            return 0
        system = self.messages[0]
        history = self.messages[1:]
        if len(history) < 4:
            return 0
        snippets = []
        for msg in history[-8:]:
            content = str(msg.get("content") or "").strip()
            if content:
                snippets.append(f"{msg.get('role', '?')}: {content[:300]}")
        summary = "\n".join(snippets)[:4000] or "(earlier turns)"
        removed = len(history)
        self.messages = [
            system,
            {"role": "user",
             "content": ("[Context was compacted to save space. Summary of the "
                         f"earlier conversation:\n{summary}\n"
                         "Continue from here; ask if anything essential is missing.]")},
            {"role": "assistant", "content": "Understood — continuing with the compacted context."},
        ]
        return removed

    def context_stats(self) -> dict:
        chars = 0
        for msg in self.messages:
            content = msg.get("content")
            if isinstance(content, str):
                chars += len(content)
            else:
                chars += len(str(content or ""))
            if msg.get("tool_calls"):
                chars += len(str(msg["tool_calls"]))
        return {"messages": len(self.messages),
                "chars": chars,
                "tokens_approx": max(1, chars // 4) if chars else 0}

    # -- one user turn ---------------------------------------------------
    def run_turn(self, user_text: str, console=None) -> str:
        """Run the tool-calling loop until the model answers plainly."""
        if self.pending_attachments:
            context = attachment_context_for_paths(
                self.workspace, [str(p) for p in self.pending_attachments])
            self.pending_attachments = []
            if context:
                user_text = f"{user_text}\n\n{context}" if user_text.strip() else context
        self.messages.append({"role": "user", "content": user_text})
        final = ""
        for _ in range(self.max_iterations):
            try:
                reply = self.router.chat(self.messages, tools=self.schemas)
            except NoProviderAvailable as exc:
                return f"ERROR: {exc}"
            tool_calls = reply.get("tool_calls") or []
            self.messages.append({
                "role": "assistant",
                "content": reply.get("content") or "",
                **({"tool_calls": tool_calls} if tool_calls else {}),
            })
            if not tool_calls:
                final = reply.get("content") or ""
                break
            for call in tool_calls:
                fn_info = call.get("function", {}) if isinstance(call, dict) else {}
                name = fn_info.get("name", "unknown_tool")
                raw_args = fn_info.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except (ValueError, TypeError):
                    args = {}
                self._announce(console, name, args)
                result = self._execute(name, args)
                self.messages.append({
                    "role": "tool", "tool_call_id": call.get("id", name),
                    "name": name, "content": result})
        else:
            final = "(stopped: max tool iterations reached)"
        return final

    def _execute(self, name: str, args: dict) -> str:
        fn = self.tools.get(name)
        if fn is None:
            return f"ERROR: unknown tool {name!r}"
        # Resolve file targets against the AGENT workspace (not the
        # process cwd) so workspace switches take effect everywhere.
        args = dict(args)
        for _k in ("path", "file_path", "target", "filename"):
            _v = args.get(_k)
            if isinstance(_v, str) and _v.strip():
                _p = Path(_v).expanduser()
                if not _p.is_absolute():
                    args[_k] = str(Path(self.workspace) / _p)
        # AUTO hard-blocks writes outside the workspace instead of asking
        # (Manual can still approve them through the prompt below).
        if (getattr(self, "permission_mode", "auto") != "manual"
                and name in ("write_file", "edit_file")):
            _raw = str(args.get("path") or args.get("file_path") or "")
            if _raw:
                try:
                    Path(_raw).resolve().relative_to(Path(self.workspace).resolve())
                except ValueError:
                    return (f"ERROR: {name} target is outside the workspace "
                            f"({self.workspace!s}); blocked in Auto mode. "
                            "Ask the user to switch to Manual mode to allow it.")
        if self._requires_approval(name, args) and not self._request_approval(name, args):
            return (f"ERROR: approval denied for {name!r} in "
                    f"{self.permission_mode} mode (see Inspector approvals).")
        if name in ("write_file", "edit_file"):
            target_raw = str(args.get("path") or args.get("file_path") or "")
            if target_raw:
                try:
                    create_checkpoint(self.workspace, [target_raw],
                                      label=f"before {name}")
                except Exception:
                    pass  # checkpointing must never block the edit itself
        try:
            result = fn(**args)
        except TypeError as exc:
            return f"ERROR: bad arguments for {name}: {exc}"
        except Exception as exc:  # tool errors go back to the model, not a crash
            return f"ERROR: {name} failed: {type(exc).__name__}: {exc}"
        if name in ("save_skill", "import_skill"):
            self.reload_skills()  # newly saved skill is live immediately
        self._audit(name, "ok")
        return result if isinstance(result, str) else json.dumps(result, default=str)

    @staticmethod
    def _announce(console, name: str, args: dict) -> None:
        try:
            preview = " ".join(str(v)[:60] for v in list(args.values())[:2])
        except Exception:
            preview = ""
        line = f"{badge_for(name)} {name} {preview}".strip()
        if console is not None:
            console.print(line, style="bold cyan")
        else:
            print(line, flush=True)

    def reset(self) -> None:
        self.messages = [{"role": "system", "content": self._system_prompt()}]

    def switch_workspace(self, target: str, create: bool = False) -> Path:
        """Switch workspace (PC folder / cloud preset / cloned repo).

        Reloads skills + BYOM providers for the new workspace and
        resets the conversation — like launching Claude Code in a
        new directory.
        """
        path = resolve_workspace_path(target, create=create)
        try:
            self.save_current_session()  # never lose the old workspace's chat
        except Exception:
            pass
        self.workspace = path
        self.skills = load_skills(path)
        try:
            self.router.set_workspace(path)
        except Exception:
            pass
        self.reset()
        return path

    def clone_and_switch_workspace(self, url: str) -> Path:
        path = clone_github_workspace(url)
        try:
            self.save_current_session()  # never lose the current chat
        except Exception:
            pass
        self.workspace = path
        self.skills = load_skills(path)
        try:
            self.router.set_workspace(path)
        except Exception:
            pass
        self.reset()
        return path


# --------------------------------------------------------------------------
# Terminal UX
# --------------------------------------------------------------------------
def make_console():
    try:  # rich is optional — plain prints are the zero-dependency path
        from rich.console import Console
        return Console()
    except Exception:
        return None


def print_answer(console, text: str) -> None:
    if not text:
        return
    if console is not None:
        try:
            from rich.markdown import Markdown
            console.print(Markdown(text))
            return
        except Exception:
            pass
    print(text)


def banner(agent: Agent, mock: bool) -> str:
    keys = agent.router.available_providers()
    provider_line = (f"provider={agent.router.provider} (mock/offline)"
                     if mock else
                     f"provider={agent.router.provider} · available: {', '.join(keys) or 'none — set a free API key'}")
    return (f"LiteCode v{VERSION} — {safety_guard.get_mode()}\n"
            f"{provider_line} · {len(agent.tools)} tools · "
            f"{len(agent.skills)} skills · {len(agent.plugins)} plugins\n"
            f"Workspace: {agent.workspace}\n"
            "Type /help for slash commands, /exit to quit.")


def _handle_provider_command(agent: Agent, arg: str) -> None:
    """/provider add|remove|test — BYOM provider management (no code)."""
    parts = arg.split()
    if not parts:
        print("Usage: /provider add <name> <base_url> <model> [key=val …] | "
              "remove <name> | test <name>")
        return
    action = parts[0].lower()
    if action == "add":
        if len(parts) < 4:
            print("Usage: /provider add <name> <base_url> <model> "
                  "[env=API_KEY_ENV] [protocol=openai|anthropic] [key=SECRET] "
                  "[model_env=VAR] [base_url_env=VAR] [nokey]")
            return
        name, base_url, model = parts[1], parts[2], parts[3]
        cfg: dict = {"base_url": base_url, "model": model, "protocol": "openai"}
        for token in parts[4:]:
            if "=" in token:
                key, _, value = token.partition("=")
                if key == "env":
                    cfg["api_key_env"] = value
                elif key == "key":
                    cfg["api_key"] = value
                elif key in ("protocol", "model_env", "base_url_env"):
                    cfg[key] = value
                else:
                    print(f"Unknown option {key!r} (ignored).")
            elif token == "nokey":
                cfg["requires_key"] = False
            else:
                print(f"Ignoring unexpected token {token!r}.")
        try:
            agent.router.add_custom_provider(name, cfg, persist=True)
            print(f"Added provider {name.strip().lower()} "
                  f"(model={model}, saved to ~/.litecode/providers.json). "
                  f"Use: /model {name.strip().lower()}")
        except ValueError as exc:
            print(f"ERROR: {exc}")
    elif action == "remove":
        if len(parts) < 2:
            print("Usage: /provider remove <name>")
            return
        removed = agent.router.remove_custom_provider(parts[1])
        print(f"{'Removed' if removed else 'No custom provider named'} "
              f"{parts[1]}.")
    elif action == "test":
        if len(parts) < 2:
            print("Usage: /provider test <name>  (e.g. /provider test opencode)")
            return
        result = agent.router.test_provider(parts[1])
        if result.get("ok"):
            print(f"OK {parts[1]} in {result['duration_ms']} ms "
                  f"(model={result.get('model')}): {result.get('reply')!r}")
        else:
            print(f"FAIL {parts[1]} after {result.get('duration_ms', 0)} ms: "
                  f"{result.get('error')}")
    else:
        print(f"Unknown /provider action {action!r}; use add|remove|test.")


def _format_bytes(size: int) -> str:
    size = int(size or 0)
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def _handle_attach_command(agent: Agent, arg: str) -> None:
    """CLI /attach <file|image> — queue a file for the next message."""
    arg = (arg or "").strip()
    if not arg:
        if agent.pending_attachments:
            print("Attached to your next message:")
            for path in agent.pending_attachments:
                print(f"  📎 {path.name} ({_format_bytes(path.stat().st_size)}) — {path}")
        else:
            print("No attachments yet. Add one: /attach <path-to-file-or-image> "
                  "(repeat for more; /attach clear removes them). "
                  "In the Web UI you can also pick, drag-drop or paste files/images.")
        return
    if arg.lower() in ("clear", "remove", "all"):
        print(f"Cleared {agent.clear_attachments()} attachment(s).")
        return
    try:
        path = agent.attach_path(arg)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return
    print(f"Attached {path.name} ({_format_bytes(path.stat().st_size)}). "
            "It will be included with your next message.")


def _handle_browse_command(agent: Agent, arg: str) -> None:
    """CLI /browse [folder] — list folders/files to pick from (Web UI has a picker)."""
    target = (arg or "").strip() or str(agent.workspace)
    try:
        data = browse_directory(target, include_files=True, workspace=agent.workspace)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return
    agent._browse_path = Path(data["path"])  # remember for relative /attach
    print(f"Folder: {data['path']}")
    if data.get("parent"):
        print(f"Parent: /browse {data['parent']}")
    if data["dirs"]:
        print("Folders:")
        for entry in data["dirs"]:
            print(f"  📁 {entry['name']}  →  /workspace {entry['path']}")
    if data["files"]:
        print("Files (attach with /attach):")
        for entry in data["files"]:
            print(f"  📄 {entry['name']} ({_format_bytes(entry['size'])})  →  /attach {entry['path']}")
    if not data["dirs"] and not data["files"]:
        print("  (empty — no subfolders or attachable files here)")
    print("Switch folder: /workspace <folder> · Attach file: /attach <file>")


def _handle_skill_command(agent: Agent, arg: str) -> None:
    """Portable skills: /skill save|export|import|list (folder or single file)."""
    parts = (arg or "").strip().split(None, 1)
    action = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    def _list() -> None:
        records = list_skill_records(agent.workspace)
        if not records:
            print("No skills yet. Save one: /skill save <name> <instructions…>")
            return
        print(f"Skills visible in {agent.workspace} (workspace / global / bundled):")
        for rec in records:
            print(f"  - {rec['name']} [{rec['scope']}] — {rec['description']}")
            print(f"    {rec['path']}")

    if action in ("", "list", "ls"):
        _list()
        print("Save: /skill save <name> <instructions…> [--global for every workspace]\n"
              "Export: /skill export <name> [file|folder]\n"
              "Import: /skill import <path-to-.md-file-or-skill-folder> [--global]")
        return
    try:
        if action in ("save", "save-global"):
            scope = "global" if action == "save-global" else "workspace"
            tokens = rest.split(None, 1)
            if len(tokens) < 2:
                print("Usage: /skill save <name> <instructions…> "
                      "(add --global, or use /skill save-global, for all workspaces)")
                return
            name, instructions = tokens[0], tokens[1].strip()
            if instructions.startswith("--global"):
                scope = "global"
                instructions = instructions[len("--global"):].strip()
            if instructions.startswith("::"):
                instructions = instructions[2:].strip()
            if not instructions:
                print("Usage: /skill save <name> <instructions…>")
                return
            record = save_portable_skill(agent.workspace, name=name,
                                         instructions=instructions, scope=scope)
            agent.reload_skills()
            print(f"Saved skill {record['name']!r} [{record['scope']}] → {record['path']}\n"
                  "Active now; reuse it in other workspaces with /skill export "
                  f"{record['name']} [file|folder] or by saving it --global.")
        elif action == "export":
            tokens = rest.split()
            if not tokens:
                print("Usage: /skill export <name> [file|folder] [output-path]")
                return
            name = tokens[0]
            fmt = tokens[1].lower() if len(tokens) > 1 else "file"
            filename, data, _ctype = export_portable_skill(agent.workspace, name, fmt=fmt)
            dest = Path(tokens[2]).expanduser() if len(tokens) > 2 else \
                agent.workspace / ".litecode" / "skill-exports" / filename
            if dest.is_dir() or str(dest).endswith(("/", "\\")):
                dest = dest / filename
            if not dest.is_absolute():
                dest = agent.workspace / dest
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            print(f"Exported skill {name!r} ({fmt}) → {dest} ({_format_bytes(len(data))}). "
                  "Import it in any workspace with /skill import <path>.")
        elif action == "import":
            tokens = rest.split()
            if not tokens:
                print("Usage: /skill import <path-to-.md-file-or-skill-folder> [--global]")
                return
            scope = "global" if "--global" in tokens or "global" in tokens else "workspace"
            path_arg = next((t for t in tokens if t not in ("--global", "global")), "")
            if not path_arg:
                print("Usage: /skill import <path> [--global]")
                return
            records = import_skill_from_path(agent.workspace, path_arg, scope=scope)
            agent.reload_skills()
            for record in records:
                print(f"Imported skill {record['name']!r} [{record['scope']}] → {record['path']}")
        else:
            print(f"Unknown /skill action {action!r}; use save|export|import|list.")
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}")


def _handle_workspace_command(agent: Agent, arg: str) -> None:
    """/workspace [path|new path|cloud|drive|clone <url>] — PC or cloud."""
    def _presets() -> None:
        for p in workspace_presets():
            state = "available" if p["exists"] else "not here"
            print(f"  [{p['kind']}] {p['label']} — {p['path'] or '(no synced Drive found)'} ({state})")

    if not arg:
        print(f"Current workspace: {agent.workspace}")
        print("Preset locations:")
        _presets()
        print("Switch: /workspace <path> | /workspace new <path> | "
              "/workspace cloud | /workspace drive | /workspace clone <github-url>")
        return
    parts = arg.split(None, 1)
    action = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    try:
        if action == "new":
            if not rest:
                print("Usage: /workspace new <path>")
                return
            path = agent.switch_workspace(rest, create=True)
        elif action == "clone":
            if not rest:
                print("Usage: /workspace clone <github-url>")
                return
            path = agent.clone_and_switch_workspace(rest)
        elif action in ("presets", "list"):
            _presets()
            return
        else:  # plain target: path, cloud, drive, colab…
            path = agent.switch_workspace(arg)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return
    print(f"Workspace switched to {path} "
          f"({len(agent.skills)} skill(s) loaded; conversation reset).")


def format_models_list(router, provider_name: str | None = None) -> str:
    """Human-readable live model catalog for one provider."""
    provider_name = (provider_name or router.provider).strip().lower()
    catalog = router.list_models(provider_name)
    current = catalog.get("current_model")
    lines = [f"Models for {provider_name} ({catalog.get('source')}, "
             f"{len(catalog.get('models', []))} shown)"]
    if catalog.get("error"):
        lines.append(f"  ! live list failed: {catalog['error']}")
    for entry in catalog.get("models", []):
        mark = "*" if entry.get("id") == current else " "
        badges = []
        if entry.get("free"):
            badges.append("free")
        if entry.get("tool_calling"):
            badges.append("tools")
        if entry.get("context_length"):
            badges.append(f"ctx {entry['context_length']:,}")
        suffix = ("  [" + ", ".join(badges) + "]") if badges else ""
        name = entry.get("name") or entry["id"]
        desc = f" — {entry['description']}" if entry.get("description") else ""
        shown_name = f" ({name})" if name != entry["id"] else ""
        lines.append(f"{mark} {entry['id']}{shown_name}{suffix}{desc}")
    lines.append(f"Switch: /model {provider_name}:<model-id>")
    return "\n".join(lines)


def handle_slash(agent: Agent, text: str, mock: bool) -> bool:
    """Returns True if the line was a slash command (already handled)."""
    if not text.startswith("/"):
        return False
    cmd, _, arg = text.partition(" ")
    cmd = cmd.strip().lower()
    if cmd in ("/exit", "/quit"):
        raise KeyboardInterrupt
    elif cmd == "/skills":
        first = (arg.strip().split(None, 1) or [""])[0].lower()
        if first in ("save", "save-global", "export", "import", "list", "ls"):
            _handle_skill_command(agent, arg.strip())
        else:
            print(list_skills(agent.skills))
    elif cmd == "/skill":
        _handle_skill_command(agent, arg.strip())
    elif cmd == "/attach":
        _handle_attach_command(agent, arg.strip())
    elif cmd == "/browse":
        _handle_browse_command(agent, arg.strip())
    elif cmd == "/drive":
        detected = detect_drive()
        if detected:
            print(f"Google Drive detected: {detected['path']}")
            print(f"Workspace folder:     {detected['workspace_path']}")
            print("Switch: /workspace drive")
        else:
            print("No synced Google Drive folder found on this PC yet.")
            print("Install Google Drive for desktop (it creates a synced My Drive folder),")
            print("then /workspace drive. In Colab, run drive.mount('/content/drive') and")
            print("use /workspace cloud. Colab: https://colab.research.google.com/")
    elif cmd == "/plugins":
        print(list_plugins(agent.plugins))
    elif cmd == "/tools":
        print("Tools: " + ", ".join(sorted(agent.tools)))
    elif cmd == "/gpu":
        print(f"{safety_guard.get_mode()} (has_gpu={safety_guard.has_gpu()})")
    elif cmd == "/model":
        if not arg.strip():
            current = agent.router.provider
            if agent.router.model_override:
                current += f":{agent.router.model_override}"
            print(f"Current provider: {current} "
                  f"(available: {', '.join(agent.router.available_providers()) or 'none'})")
        else:
            try:
                agent.router.switch(arg.strip())
                current = agent.router.provider
                if agent.router.model_override:
                    current += f":{agent.router.model_override}"
                print(f"Switched to {current}")
            except ValueError as exc:
                print(f"ERROR: {exc}")
    elif cmd == "/models":
        print(format_models_list(agent.router, arg.strip() or None))
    elif cmd == "/workspace":
        _handle_workspace_command(agent, arg.strip())
    elif cmd == "/providers":
        for p in agent.router.list_providers():
            mark = "*" if p["current"] else " "
            key_state = "key OK" if p["available"] else "no key"
            print(f"{mark} {p['name']:<12} model={p['model'] or '?'} "
                  f"[{p['protocol']}/{p['source']}] {key_state} "
                  f"{p['base_url'] or '(plugin)'}")
        print("Add your own: /provider add <name> <base_url> <model> "
              "[env=VAR] [protocol=openai|anthropic] [key=SECRET]")
    elif cmd == "/provider":
        _handle_provider_command(agent, arg.strip())
    elif cmd == "/mode":
        if not arg.strip():
            print(f"Permission mode: {agent.permission_mode} "
                  f"(modes: {', '.join(PERMISSION_MODES)})")
        else:
            try:
                mode = agent.set_permission_mode(arg.strip())
                print(f"Permission mode set to {mode} "
                      f"({len(agent.schemas)} tool(s) available)."
                      + (" Writes and shell commands will ask for approval."
                         if mode == "manual" else ""))
            except ValueError as exc:
                print(f"ERROR: {exc}")
    elif cmd == "/compact":
        removed = agent.compact()
        stats = agent.context_stats()
        print(f"Context compacted ({removed} message(s) summarised into context; "
              f"now ~{stats['tokens_approx']:,} tokens in {stats['messages']} messages).")
    elif cmd == "/memory":
        note = arg.strip()
        if note:
            try:
                path = append_workspace_memory(agent.workspace, note)
                agent.reload_skills()  # memory rides the system prompt
                print(f"Saved to memory ({path}): {note.lstrip('#').strip()}")
            except ValueError as exc:
                print(f"ERROR: {exc}")
        else:
            content = read_workspace_memory(agent.workspace)
            print(f"Memory file: {memory_path(agent.workspace)}")
            print(content or "(empty — add a note with /memory <text> or type #<text> in the Web UI)")
    elif cmd == "/todos":
        sub = arg.strip()
        if sub.lower().startswith("add "):
            todos = load_todos(agent.workspace)
            todos.append({"content": sub[4:].strip(), "status": "pending"})
            save_todos(agent.workspace, todos)
            print(format_todos(load_todos(agent.workspace)))
        elif sub.lower() in ("clear", "reset"):
            save_todos(agent.workspace, [])
            print("Todos cleared.")
        else:
            print(format_todos(load_todos(agent.workspace)))
    elif cmd in ("/sessions", "/session"):
        sub = arg.strip()
        parts = sub.split(None, 1)
        action = parts[0].lower() if parts and sub else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        try:
            if action == "new":
                record = agent.new_session(rest)
                print(f"New session {record['name']!r} started (previous saved). "
                      f"Sessions: {', '.join(s['name'] for s in agent.list_named_sessions())}")
            elif action == "switch" and rest:
                record = agent.switch_session(rest)
                print(f"Switched to session {record['name']!r} "
                      f"({record['messages']} message(s) restored).")
            elif action == "pin" and rest:
                rec = agent.set_session_meta(rest, pinned=True)
                print(f"Pinned session {rest!r}." if rec else f"No session named {rest!r}.")
            elif action == "unpin" and rest:
                rec = agent.set_session_meta(rest, pinned=False)
                print(f"Unpinned session {rest!r}." if rec else f"No session named {rest!r}.")
            elif action == "archive" and rest:
                rec = agent.set_session_meta(rest, archived=True)
                print(f"Archived session {rest!r}." if rec else f"No session named {rest!r}.")
            elif action == "unarchive" and rest:
                rec = agent.set_session_meta(rest, archived=False)
                print(f"Unarchived session {rest!r}." if rec else f"No session named {rest!r}.")
            elif action == "rename" and rest:
                tok = rest.split(None, 1)
                if len(tok) == 2:
                    rec = agent.set_session_meta(tok[0], title=tok[1])
                    print(f"Renamed session {tok[0]!r} to {tok[1]!r}." if rec
                          else f"No session named {tok[0]!r}.")
                else:
                    print("Usage: /session rename <name> <new title>")
            elif action == "delete" and rest:
                print(f"Deleted session {rest!r}." if agent.delete_named_session(rest)
                      else f"No session named {rest!r}.")
            else:
                sessions = agent.list_named_sessions()
                print(f"Current session: {agent.current_session}")
                if not sessions:
                    print("No saved sessions yet. Start one: /session new <title>")
                for s in sessions:
                    mark = "*" if s["name"] == agent.current_session else " "
                    flags = (" 📌" if s.get("pinned") else "") + (" 🗄" if s.get("archived") else "")
                    print(f"{mark} {s['name']} — {s['title']} "
                          f"({s['messages']} msgs, {s['updated_at']}){flags}")
                print("New: /session new <title> · Switch: /session switch <name> · Rename: /session rename <name> <title> · Pin: /session pin|unpin <name> · Archive: /session archive|unarchive <name> · Delete: /session delete <name>")
        except ValueError as exc:
            print(f"ERROR: {exc}")
    elif cmd == "/checkpoints":
        sub = arg.strip()
        if sub.lower().startswith("restore "):
            target_id = sub.split(None, 1)[1].strip()
            try:
                result = restore_checkpoint(agent.workspace, target_id)
                print(f"Restored checkpoint {result['id']}: "
                      f"{len(result['restored'])} file(s) restored, "
                      f"{len(result['removed'])} created file(s) removed.")
            except (ValueError, OSError) as exc:
                print(f"ERROR: {exc}")
        else:
            checkpoints = list_checkpoints(agent.workspace)
            if not checkpoints:
                print("No checkpoints yet (one is taken automatically before file edits).")
            for ckpt in checkpoints:
                print(f"  {ckpt['id']} [{ckpt['label']}] {ckpt['created_at']} — "
                      f"{', '.join(ckpt['files'])}")
            if checkpoints:
                print("Restore: /checkpoints restore <id>")
    elif cmd == "/audit":
        tail = agent.audit_log[-15:]
        if not tail:
            print("No tool activity audited yet in this session.")
        for rec in tail:
            print(f"  {rec['time']} {rec['tool']:<22} {rec['status']:<8} "
                  f"[{rec['mode']}] {rec['detail']}")
    elif cmd == "/clear":
        agent.reset()
        print("Conversation memory cleared.")
    elif cmd == "/help":
        print("/skills   list loaded skills\n/plugins  list loaded plugins\n"
              "/tools    list available tools\n/model <name>  switch provider, "
              "optionally provider:model (e.g. opencode:big-pickle)\n"
              "/providers  list all providers (built-in, BYOM custom, plugins)\n"
              "/models [provider]  list that provider's live model catalog\n"
              "/workspace [path|new path|cloud|drive|clone URL]  PC/cloud workspace\n"
              "/browse [folder]  list folders/files to pick (then /workspace//attach)\n"
              "/attach <file|image>  add a file/image to your next message (/attach clear)\n"
              "/skill save <name> <instructions…> [--global]  save a reusable skill\n"
              "/skill export <name> [file|folder]  export a skill as .md file or .zip folder\n"
              "/skill import <path> [--global]  import a skill file/folder\n"
              "/drive    detect Google Drive + Colab cloud workspace\n"
              "/provider add <name> <base_url> <model> [env=VAR]  add your own provider\n"
              "/provider test|remove <name>  probe or delete a custom provider\n"
              "/gpu      show hardware mode\n"
              "/mode [default|accept-edits|plan]  permission mode (plan = read-only)\n"
              "/compact  summarise old turns to free context\n"
              "/memory <text>  save to project memory CLAUDE.md (or #text in Web UI)\n"
              "/todos [add <text>|clear]  task list (also updated by the agent)\n"
              "/sessions|/session new|switch|delete <name>  resumable sessions\n"
              "/checkpoints [restore <id>]  pre-edit snapshots + restore\n"
              "/audit    recent tool activity + approval decisions\n"
              "/clear    reset conversation memory\n/exit     quit")
    else:
        print(f"Unknown command {cmd}. Try /help.")
    return True


def interactive(agent: Agent, mock: bool) -> int:
    console = make_console()
    if console is not None:
        console.print(banner(agent, mock), style="bold green")
    else:
        print(banner(agent, mock))
    # prompt_toolkit is optional: multi-line + history when present.
    session = None
    try:
        from prompt_toolkit import PromptSession
        session = PromptSession("lite> ")
    except Exception:
        session = None
    while True:
        try:
            text = session.prompt() if session else input("lite> ")
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            return 0
        text = (text or "").strip()
        if not text:
            continue
        try:
            if handle_slash(agent, text, mock):
                continue
        except KeyboardInterrupt:
            print("\nBye.")
            return 0
        answer = agent.run_turn(text, console=None)  # plain badges in REPL
        print_answer(console, answer)
        try:
            agent.save_current_session()  # every chat is saved unless deleted
        except Exception:
            pass
        used = agent.router.last_provider
        if used and used != agent.router.provider:
            print(f"[litecode] failover: answered by {used}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="litecode", description=__doc__)
    parser.add_argument("--model", default=None,
                        help="LLM provider or provider:model, e.g. gemini, "
                             "opencode:big-pickle, freellmapi, ollama, or any "
                             "custom BYOM provider (default: config.json)")
    parser.add_argument("--workspace", default=".", help="Workspace directory")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--once", default=None, help="Run one prompt and exit")
    parser.add_argument("--list-models", default=None, metavar="PROVIDER",
                        help="List a provider's live model catalog and exit "
                             "(e.g. --list-models freellmapi)")
    parser.add_argument("--mock", action="store_true",
                        help="Offline mock provider (no API key needed)")
    parser.add_argument("--web", action="store_true",
                        help="Serve the browser chat UI (stdlib http.server)")
    parser.add_argument("--host", default=None,
                        help="Web UI bind host (default: config webui.host or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None,
                        help="Web UI port (default: config webui.port or 8765)")
    parser.add_argument("--allow-remote", action="store_true",
                        help="Allow the Web UI to bind beyond loopback "
                             "(requires webui.token or LITECODE_WEB_TOKEN)")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    args = parser.parse_args(argv)
    if args.version:
        print(f"litecode {VERSION}")
        return 0

    workspace = Path(args.workspace).expanduser().resolve()
    try:
        agent = Agent(workspace, provider=args.model, mock=args.mock,
                      config_path=Path(args.config) if args.config else None)
    except ValueError as exc:
        parser.error(str(exc))

    if args.web:  # browser UI (lazy import keeps CLI startup instant)
        from webui import serve, _resolve_token
        web_cfg = agent.config.get("webui", {})
        return serve(host=args.host or web_cfg.get("host", "127.0.0.1"),
                     port=args.port or int(os.environ.get("PORT") or web_cfg.get("port", 8765)),
                     auth_token=_resolve_token(web_cfg),
                     allow_remote=args.allow_remote,
                     agent=agent)
    if args.list_models is not None:
        try:
            print(format_models_list(agent.router, args.list_models))
        except BrokenPipeError:  # e.g. `--list-models openrouter | head`
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        return 0
    if args.once is not None:
        if args.once.strip().startswith("/"):
            try:
                handle_slash(agent, args.once.strip(), args.mock or args.model == "mock")
            except KeyboardInterrupt:
                return 0
            return 0
        _once_answer = agent.run_turn(args.once)
        try:
            agent.save_current_session()  # every chat is saved unless deleted
        except Exception:
            pass
        print_answer(make_console(), _once_answer)
        return 0
    return interactive(agent, mock=args.mock or args.model == "mock")


if __name__ == "__main__":
    raise SystemExit(main())

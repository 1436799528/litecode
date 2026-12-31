"""Terminal tool, guarded by core.safety_guard.

Every command passes ``safety_guard.check()`` first: on a GPU-less
laptop a heavy render is refused with the actionable BLOCKED_NO_GPU
message instead of melting the machine. Output is capped so a chatty
command cannot flood the model's context.
"""
from __future__ import annotations

import subprocess

try:  # works both as a package and when run from the project root
    from core import safety_guard
except ImportError:  # pragma: no cover
    import safety_guard  # type: ignore

_MAX_OUTPUT = 12_000


def run_command(command: str, timeout: int = 60) -> str:
    """Run a shell command (after the GPU safety check)."""
    guard = safety_guard.check(command)
    if not guard.allowed:
        return guard.message
    try:
        proc = subprocess.run(
            command, shell=True, capture_output=True, text=True,
            timeout=max(1, int(timeout)),
        )
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        return f"ERROR: command timed out after {timeout}s\n{out}"[:_MAX_OUTPUT]
    except Exception as exc:
        return f"ERROR: failed to run command: {type(exc).__name__}: {exc}"
    parts = []
    if proc.stdout.strip():
        parts.append(proc.stdout.rstrip())
    if proc.stderr.strip():
        parts.append(f"[stderr]\n{proc.stderr.rstrip()}")
    parts.append(f"[exit code {proc.returncode}]")
    output = "\n".join(parts)
    if len(output) > _MAX_OUTPUT:
        output = output[:_MAX_OUTPUT] + "\n… (output truncated)"
    return output


def get_tool_definitions() -> list[dict]:
    return [{"type": "function", "function": {
        "name": "run_command",
        "description": ("Run a shell command with a timeout. Heavy renders "
                        "(remotion/ffmpeg/blender) are blocked on GPU-less "
                        "machines — use the colab_offload/git_sync plugins instead."),
        "parameters": {"type": "object",
                       "properties": {
                           "command": {"type": "string"},
                           "timeout": {"type": "integer", "description": "Seconds, default 60"}},
                       "required": ["command"]}}}]

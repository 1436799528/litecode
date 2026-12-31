"""Hardware protection engine.

On a weak local laptop (no GPU) heavy renders must never run locally:
they would peg the CPU for hours. Instead the agent is told to push to
GitHub and render on a free Google Colab T4 (``CLOUD_GPU_MODE``), where
``nvidia-smi`` succeeds and the same commands are unlocked.

Stdlib-only, cached after the first probe so startup stays fast.
Override for tests/CI: ``LITECODE_FORCE_GPU=1`` or ``=0``.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass

BLOCKED_MESSAGE = (
    "BLOCKED_NO_GPU: Local machine lacks GPU. Use git_sync plugin to push "
    "to GitHub and colab_offload plugin to prepare the Colab T4 render command."
)

# Patterns from the blueprint, plus obvious siblings of the same jobs.
HEAVY_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"remotion\s+render", re.IGNORECASE),
    re.compile(r"remotion\s+still.*--frames", re.IGNORECASE),
    re.compile(r"ffmpeg.*-i.*(mp4|mov|png)", re.IGNORECASE),
    re.compile(r"blender\s+-b", re.IGNORECASE),
    # Same class of work invoked through npx/npm/npx remotion etc. is
    # already covered by the patterns above (substring search).
    re.compile(r"\b(handbrake|ffmpeg\s+.*-(crf|preset))\b", re.IGNORECASE),
]

_cache: bool | None = None


@dataclass(frozen=True)
class GuardResult:
    allowed: bool
    command: str
    reason: str = ""
    message: str = ""

    def __bool__(self) -> bool:  # allow `if guard.check(cmd):`
        return self.allowed


def has_gpu() -> bool:
    """Cached GPU probe. True inside Colab T4 and on GPU workstations."""
    global _cache
    forced = os.environ.get("LITECODE_FORCE_GPU")
    if forced is not None:
        return forced not in ("0", "false", "False", "")
    if _cache is not None:
        return _cache
    exe = shutil.which("nvidia-smi")
    if exe is None:
        _cache = False
        return _cache
    try:
        rc = subprocess.call(
            [exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5,
        )
        _cache = rc == 0
    except Exception:
        _cache = False
    return _cache


def reset_cache() -> None:
    """Clear the cached probe (used by tests)."""
    global _cache
    _cache = None


def get_mode() -> str:
    return "CLOUD_GPU_MODE" if has_gpu() else "LOCAL_SAFE_MODE"


def check(command: str, *, enabled: bool = True) -> GuardResult:
    """Return a GuardResult for ``command`` under current hardware mode."""
    if not enabled or has_gpu():
        return GuardResult(True, command)
    for pat in HEAVY_PATTERNS:
        if pat.search(command or ""):
            return GuardResult(
                allowed=False,
                command=command,
                reason=f"matched heavy-render pattern: {pat.pattern}",
                message=BLOCKED_MESSAGE,
            )
    return GuardResult(True, command)


def is_allowed(command: str, *, enabled: bool = True) -> bool:
    return check(command, enabled=enabled).allowed


def assert_allowed(command: str, *, enabled: bool = True) -> str:
    """Return '' if allowed, else the BLOCKED_NO_GPU message for the LLM."""
    result = check(command, enabled=enabled)
    return "" if result.allowed else result.message

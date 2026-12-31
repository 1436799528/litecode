"""BYOM provider registry (Claude-style bring-your-own-model).

Three layers, lowest precedence first:
1. built-in presets (``PRESETS`` below — OpenCode, FreeLLMAPI, Ollama…),
2. ``config.json`` providers,
3. user/workspace custom providers from ``providers.json`` files,
   plus drop-in provider plugins (see ``core/provider_loader.py``).

Custom providers can be added with no code at all — from the Web UI
BYOM panel, the ``/provider add`` slash command, or by editing
``~/.litecode/providers.json`` by hand. Secrets should normally be
referenced by env-var name (``api_key_env``); if a literal ``api_key``
is saved through the UI/CLI it goes to the user file only, written
with owner-only (0600) permissions, never into the project config.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
PROTOCOLS = ("openai", "anthropic")

# Built-in presets. Fields understood by LLMRouter:
#   model / model_env (+default_model), base_url / base_url_env
#   (+default_base_url), api_key_env, requires_key (False = keyless
#   local servers like Ollama), protocol ("openai" | "anthropic"),
#   extra_headers {name: value}, max_tokens (anthropic only).
PRESETS: dict[str, dict] = {
    "opencode": {
        "model": "big-pickle",
        "model_env": "OPENCODE_MODEL",
        "base_url": "https://opencode.ai/zen/v1",
        "api_key_env": "OPENCODE_API_KEY",
        "protocol": "openai",
        "free": True,
        "note": "OpenCode Zen free models rotate (big-pickle, "
                "nemotron-*-free, mimo-*-free…). Override with "
                "/model opencode:<model> or OPENCODE_MODEL.",
    },
    "freellmapi": {
        "model": "auto/coding:free",
        "model_env": "FREELLMAPI_MODEL",
        "default_model": "auto/coding:free",
        "base_url": "https://www.freeai.com/api/v1",
        "base_url_env": "FREELLMAPI_BASE_URL",
        "default_base_url": "https://www.freeai.com/api/v1",
        "api_key_env": "FREELLMAPI_API_KEY",
        "protocol": "openai",
        "note": "Hosted FreeAI endpoint by default; set FREELLMAPI_BASE_URL "
                "to http://localhost:3001/v1 for a self-hosted FreeLLMAPI "
                "router instead. Model 'auto/coding:free' routes coding "
                "requests to the best available free model.",
    },
    "openai": {
        "model": "gpt-4o-mini",
        "model_env": "OPENAI_MODEL",
        "default_model": "gpt-4o-mini",
        "base_url": "https://api.openai.com/v1",
        "base_url_env": "OPENAI_BASE_URL",
        "default_base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "protocol": "openai",
    },
    "anthropic": {
        "model": "claude-sonnet-4-5",
        "model_env": "ANTHROPIC_MODEL",
        "default_model": "claude-sonnet-4-5",
        "base_url": "https://api.anthropic.com/v1",
        "base_url_env": "ANTHROPIC_BASE_URL",
        "default_base_url": "https://api.anthropic.com/v1",
        "api_key_env": "ANTHROPIC_API_KEY",
        "protocol": "anthropic",
        "max_tokens": 4096,
    },
    "ollama": {
        "model": "llama3.1",
        "model_env": "OLLAMA_MODEL",
        "default_model": "llama3.1",
        "base_url": "http://localhost:11434/v1",
        "base_url_env": "OLLAMA_BASE_URL",
        "default_base_url": "http://localhost:11434/v1",
        "api_key_env": "OLLAMA_API_KEY",
        "requires_key": False,
        "protocol": "openai",
    },
    "lmstudio": {
        "model": "local-model",
        "model_env": "LMSTUDIO_MODEL",
        "default_model": "local-model",
        "base_url": "http://localhost:1234/v1",
        "base_url_env": "LMSTUDIO_BASE_URL",
        "default_base_url": "http://localhost:1234/v1",
        "api_key_env": "LMSTUDIO_API_KEY",
        "requires_key": False,
        "protocol": "openai",
    },
}


def validate_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not _NAME_RE.match(name):
        raise ValueError(
            f"invalid provider name {name!r}: use 1-40 chars of a-z 0-9 _ - "
            "starting with a letter")
    if name == "mock":
        raise ValueError("'mock' is reserved for the offline provider")
    return name


def validate_provider(name: str, cfg: dict) -> dict:
    """Validate/normalize one provider config; returns a clean copy."""
    validate_name(name)
    if not isinstance(cfg, dict):
        raise ValueError(f"provider {name!r}: config must be an object")
    clean = {k: v for k, v in cfg.items()
             if k in ("model", "model_env", "default_model", "base_url",
                      "base_url_env", "default_base_url", "api_key_env",
                      "api_key", "protocol", "requires_key",
                      "extra_headers", "max_tokens", "free", "note")}
    base_url = clean.get("base_url") or clean.get("default_base_url") \
        or clean.get("base_url_env")
    if not base_url:
        raise ValueError(f"provider {name!r}: base_url is required "
                         "(e.g. https://api.example.com/v1 or http://localhost:11434/v1)")
    if not clean.get("model") and not clean.get("model_env"):
        raise ValueError(f"provider {name!r}: model is required")
    protocol = str(clean.get("protocol", "openai")).lower()
    if protocol not in PROTOCOLS:
        raise ValueError(f"provider {name!r}: protocol must be one of {PROTOCOLS}")
    clean["protocol"] = protocol
    clean.setdefault("api_key_env", f"{name.upper().replace('-', '_')}_API_KEY")
    if clean.get("extra_headers") is not None and not isinstance(clean["extra_headers"], dict):
        raise ValueError(f"provider {name!r}: extra_headers must be an object")
    return clean


def user_providers_path() -> Path:
    override = os.environ.get("LITECODE_PROVIDERS_FILE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".litecode" / "providers.json"


def workspace_providers_path(workspace: str | Path | None = None) -> Path:
    root = Path(workspace).expanduser() if workspace else Path.cwd()
    return root / "providers.json"


def _read_providers_file(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}  # a broken hand-edited file must not crash startup
    raw = data.get("providers", data) if isinstance(data, dict) else {}
    out: dict[str, dict] = {}
    if isinstance(raw, dict):
        for name, cfg in raw.items():
            try:
                out[validate_name(str(name))] = validate_provider(str(name), cfg)
            except ValueError:
                continue
    return out


def load_custom_providers(workspace: str | Path | None = None) -> dict[str, dict]:
    """User providers first, workspace providers override them."""
    merged = _read_providers_file(user_providers_path())
    merged.update(_read_providers_file(workspace_providers_path(workspace)))
    return merged


def _write_user_providers(providers: dict[str, dict]) -> Path:
    path = user_providers_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"providers": providers}, indent=2)
    # Atomic write via temp file in the same directory, then replace.
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        try:
            os.chmod(tmp_name, 0o600)  # may contain a literal api_key
        except OSError:
            pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def save_custom_provider(name: str, cfg: dict) -> Path:
    """Persist one custom provider to the USER providers file (0600)."""
    name = validate_name(name)
    clean = validate_provider(name, cfg)
    providers = _read_providers_file(user_providers_path())
    providers[name] = clean
    return _write_user_providers(providers)


def remove_custom_provider(name: str) -> bool:
    """Remove a custom provider from user + workspace files. True if removed."""
    removed = False
    for path in (user_providers_path(), workspace_providers_path()):
        providers = _read_providers_file(path)
        if name in providers:
            del providers[name]
            if path == user_providers_path():
                _write_user_providers(providers)
            else:
                path.write_text(json.dumps({"providers": providers}, indent=2),
                                encoding="utf-8")
            removed = True
    return removed

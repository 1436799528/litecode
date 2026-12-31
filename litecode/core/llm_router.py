"""Unified zero-cost LLM client with automatic rate-limit failover.

Providers (all free tiers, all speaking the OpenAI chat format
internally so tool-calling works identically everywhere):

1. ``gemini``     gemini-2.5-flash — google-genai SDK when installed,
                  else the OpenAI-compatible Gemini endpoint.
                  Key: GEMINI_API_KEY
2. ``openrouter`` qwen/qwen-2.5-coder-32b-instruct:free
                  Key: OPENROUTER_API_KEY
3. ``groq``       llama-3.3-70b-versatile
                  Key: GROQ_API_KEY
4. ``mock``       offline echo provider for tests / demos (no key).

Failover: on a 429 / quota error the router waits (default 2s) and
transparently retries on the next configured provider in
``fallback_order``, starting from the currently selected one.
Providers without an API key are skipped. HTTP goes through the
stdlib (urllib) so the hot path needs zero third-party packages;
the ``openai``/``google-genai`` requirements remain optional.
"""
from __future__ import annotations

import copy
import http.client
import json
import os
import threading
import time
import urllib.parse
from pathlib import Path

try:  # package import (normal) with script-mode fallback
    from .provider_registry import PRESETS
except ImportError:  # pragma: no cover
    from provider_registry import PRESETS  # type: ignore

DEFAULT_CONFIG: dict = {
    "default_provider": "gemini",
    "fallback_order": ["gemini", "opencode", "openrouter", "groq", "freellmapi"],
    "providers": {
        "gemini": {
            "model": "gemini-2.5-flash",
            "api_key_env": "GEMINI_API_KEY",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        },
        "openrouter": {
            "model": "openrouter/free",
            "api_key_env": "OPENROUTER_API_KEY",
            "base_url": "https://openrouter.ai/api/v1",
        },
        "groq": {
            "model": "llama-3.3-70b-versatile",
            "api_key_env": "GROQ_API_KEY",
            "base_url": "https://api.groq.com/openai/v1",
        },
    },
    "agent": {"temperature": 0.2, "retry_delay_seconds": 2,
              "request_timeout_seconds": 60},
}


class RateLimitError(RuntimeError):
    pass


class NoProviderAvailable(RuntimeError):
    pass


def _is_rate_limit(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(k in text for k in ("429", "rate limit", "rate_limit",
                                    "quota", "resource_exhausted", "too many requests"))


_ENV_KEY_RE = None  # compiled lazily inside load_env_files


def load_env_files(paths: list[str | Path] | None = None) -> list[str]:
    """Load KEY=VAL pairs from .env files into os.environ (setdefault).

    Search order: ./.env, <project>/.env, ~/.litecode/.env. Real
    environment variables always win; existing values are never
    overwritten. Returns the keys that were newly set. This is how
    local secrets (OPENROUTER_API_KEY, ELEVENLABS_API_KEY, …) are
    picked up with zero shell setup — .env files are gitignored.
    """
    import re as _re
    global _ENV_KEY_RE
    if _ENV_KEY_RE is None:
        _ENV_KEY_RE = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    if paths is None:
        root = Path(__file__).resolve().parent.parent
        paths = [Path.cwd() / ".env", root / ".env",
                 Path.home() / ".litecode" / ".env"]
    loaded: list[str] = []
    seen: set[str] = set()
    for raw_path in paths:
        path = Path(raw_path).expanduser()
        marker = str(path)
        if marker in seen or not path.is_file():
            continue
        seen.add(marker)
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("export "):
                stripped = stripped[len("export "):].lstrip()
            if "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if _ENV_KEY_RE.match(key) and key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded


def load_config(path: str | Path | None = None) -> dict:
    """Load config.json (defaults merged underneath)."""
    load_env_files()  # .env secrets (OPENROUTER_API_KEY etc.) — idempotent
    candidates: list[Path] = []
    if path:
        candidates.append(Path(path))
    else:
        candidates = [Path.cwd() / "config.json",
                      Path(__file__).resolve().parent.parent / "config.json"]
    for candidate in candidates:
        if candidate.is_file():
            data = json.loads(candidate.read_text(encoding="utf-8"))
            merged = {**DEFAULT_CONFIG, **data}
            merged["providers"] = {**DEFAULT_CONFIG["providers"],
                                   **data.get("providers", {})}
            merged["agent"] = {**DEFAULT_CONFIG["agent"], **data.get("agent", {})}
            return merged
    return json.loads(json.dumps(DEFAULT_CONFIG))


def _normalize_plugin_result(result) -> dict:
    """Normalize any provider-plugin chat() return to the internal shape."""
    if isinstance(result, dict):
        return {"role": "assistant",
                "content": result.get("content") or result.get("text") or "",
                "tool_calls": result.get("tool_calls") or []}
    if isinstance(result, str):
        return {"role": "assistant", "content": result, "tool_calls": []}
    return {"role": "assistant",
            "content": getattr(result, "content", "") or getattr(result, "text", "") or "",
            "tool_calls": getattr(result, "tool_calls", None) or []}


def _anthropic_payload(cfg: dict, messages: list[dict], tools, temperature: float) -> dict:
    """Convert internal OpenAI-style messages/tools to Anthropic Messages."""
    system_parts = [str(m.get("content", "")) for m in messages
                    if m.get("role") == "system"]
    converted: list[dict] = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "tool":
            block = {"type": "tool_result",
                     "tool_use_id": m.get("tool_call_id") or m.get("name") or "tool",
                     "content": str(m.get("content", ""))}
            if (converted and converted[-1]["role"] == "user"
                    and isinstance(converted[-1]["content"], list)
                    and converted[-1]["content"]
                    and converted[-1]["content"][0].get("type") == "tool_result"):
                converted[-1]["content"].append(block)  # merge consecutive results
            else:
                converted.append({"role": "user", "content": [block]})
            continue
        if role == "assistant":
            blocks = []
            if m.get("content"):
                blocks.append({"type": "text", "content": str(m["content"])})
            for call in m.get("tool_calls") or []:
                fn = call.get("function", {}) if isinstance(call, dict) else {}
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except (ValueError, TypeError):
                    args = {}
                blocks.append({"type": "tool_use",
                               "id": call.get("id") or fn.get("name") or "tool",
                               "name": fn.get("name", "tool"),
                               "input": args})
            converted.append({"role": "assistant",
                              "content": blocks or str(m.get("content", ""))})
            continue
        converted.append({"role": "user", "content": str(m.get("content", ""))})
    payload: dict = {
        "model": cfg["model"],
        "max_tokens": int(cfg.get("max_tokens", 4096)),
        "temperature": temperature,
        "messages": converted,
    }
    if system_parts:
        payload["system"] = "\n\n".join(system_parts)
    if tools:
        payload["tools"] = [{
            "name": t.get("function", t).get("name", ""),
            "description": t.get("function", t).get("description", ""),
            "input_schema": t.get("function", t).get(
                "parameters", {"type": "object", "properties": {}}),
        } for t in tools]
    return payload


def _anthropic_response(data: dict) -> dict:
    """Convert an Anthropic Messages response to the internal shape."""
    texts, tool_calls = [], []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and block.get("text"):
            texts.append(block["text"])
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": block.get("id") or block.get("name") or "tool",
                "type": "function",
                "function": {"name": block.get("name", ""),
                             "arguments": json.dumps(block.get("input") or {})}})
    return {"role": "assistant", "content": "\n".join(texts).strip(),
            "tool_calls": tool_calls}


class LLMRouter:
    def __init__(self, config: dict | None = None, provider: str | None = None,
                 retry_delay_seconds: float | None = None,
                 workspace: str | Path | None = None,
                 provider_plugin_dirs: list[str | Path] | None = None):
        load_env_files()
        self.config = copy.deepcopy(config) if config else load_config()
        self.workspace = Path(workspace) if workspace else None
        self.model_override: str | None = None
        self.provider = provider or self.config.get("default_provider", "gemini")
        self._merge_provider_sources(provider_plugin_dirs)
        # Validate + normalize (also parses an initial "provider:model").
        self.switch(self.provider)
        agent_cfg = self.config.get("agent", {})
        if retry_delay_seconds is None:
            retry_delay_seconds = float(agent_cfg.get("retry_delay_seconds", 2))
        self.retry_delay_seconds = retry_delay_seconds
        self.temperature = float(agent_cfg.get("temperature", 0.2))
        self.timeout = float(agent_cfg.get("request_timeout_seconds", 60))
        self.last_provider: str | None = None
        # Keep-alive connection pool: (scheme, host, port) -> HTTPConnection.
        # Reusing connections skips a fresh TCP+TLS handshake on every turn.
        self._conns: dict[tuple, http.client.HTTPConnection] = {}
        self._conn_lock = threading.Lock()

    # -- provider sources: presets < config < custom files < plugins --
    def _merge_provider_sources(self, provider_plugin_dirs) -> None:
        providers = self.config.setdefault("providers", {})
        self._provider_sources: dict[str, str] = {
            n: "preset" for n in PRESETS}
        for name, cfg in PRESETS.items():
            providers.setdefault(name, copy.deepcopy(cfg))
        for name in list(providers):
            self._provider_sources.setdefault(name, "config")
        # No-code BYOM providers (~/.litecode/providers.json + workspace)
        self._custom_provider_names: list[str] = []
        self._models_cache: dict[str, tuple[float, dict]] = {}
        self._merge_custom_providers()
        # Drop-in provider plugins (trusted local code)
        self._plugin_providers: dict[str, object] = {}
        self.loaded_provider_plugins: list = []
        try:
            from .provider_loader import load_provider_plugins, merge_provider_plugins
            root = Path(__file__).resolve().parent.parent
            dirs = list(provider_plugin_dirs) if provider_plugin_dirs else [
                root / "provider_plugins",
                *(( [self.workspace / "provider_plugins"] if self.workspace else [])),
            ]
            self.loaded_provider_plugins = load_provider_plugins(
                [Path(d) for d in dirs])
            cfgs, callables_, sources = merge_provider_plugins(
                self.loaded_provider_plugins)
            for name, cfg in cfgs.items():
                providers[name] = cfg
                self._provider_sources[name] = sources.get(name, "plugin")
                chain = self.config.setdefault("fallback_order", [])
                if name not in chain:
                    chain.append(name)
            self._plugin_providers = callables_
            for name, src in sources.items():
                self._provider_sources.setdefault(name, src)
        except Exception:
            pass

    def _merge_custom_providers(self) -> None:
        try:
            from .provider_registry import load_custom_providers
            providers = self.config.setdefault("providers", {})
            for name, cfg in load_custom_providers(self.workspace).items():
                providers[name] = cfg
                self._provider_sources[name] = "custom"
                if name not in self._custom_provider_names:
                    self._custom_provider_names.append(name)
                chain = self.config.setdefault("fallback_order", [])
                if name not in chain:
                    chain.append(name)
        except Exception:
            pass

    def set_workspace(self, workspace: str | Path | None) -> None:
        """Point BYOM loading at a new workspace (skills reload in Agent)."""
        providers = self.config.setdefault("providers", {})
        chain = self.config.setdefault("fallback_order", [])
        for name in list(getattr(self, "_custom_provider_names", [])):
            if self._provider_sources.get(name) == "custom":
                providers.pop(name, None)
                if name in chain:
                    chain.remove(name)
        self._custom_provider_names = []
        self.workspace = Path(workspace) if workspace else None
        self._merge_custom_providers()
        self._models_cache = {}
        if (self.provider not in providers
                and self.provider not in getattr(self, "_plugin_providers", {})
                and self.provider != "mock"):
            self.switch(self.config.get("default_provider", "gemini"))

    # -- configuration -------------------------------------------------
    def switch(self, name: str) -> str:
        """Switch provider. Accepts ``provider`` or ``provider:model``
        (Claude-style model override, e.g. ``opencode:big-pickle``)."""
        raw = (name or "").strip()
        provider_name, sep, model = raw.partition(":")
        provider_name = provider_name.strip().lower()
        known = (set(self.config.get("providers", {}))
                 | set(getattr(self, "_plugin_providers", {})) | {"mock"})
        if provider_name not in known:
            raise ValueError(f"unknown provider {provider_name!r}; "
                             f"choices: {sorted(known)} (add one with "
                             "/provider add or the Web UI BYOM panel)")
        self.provider = provider_name
        self.model_override = model.strip() if (sep and model.strip()) else None
        return self.provider

    def _provider_cfg(self, name: str) -> dict:
        """Resolved provider config (env overrides for model/base_url applied)."""
        cfg = dict(self.config.get("providers", {}).get(name, {}))
        if cfg.get("model_env") and os.environ.get(cfg["model_env"]):
            cfg["model"] = os.environ[cfg["model_env"]]
        elif not cfg.get("model") and cfg.get("default_model"):
            cfg["model"] = cfg["default_model"]
        if cfg.get("base_url_env") and os.environ.get(cfg["base_url_env"]):
            cfg["base_url"] = os.environ[cfg["base_url_env"]]
        elif not cfg.get("base_url") and cfg.get("default_base_url"):
            cfg["base_url"] = cfg["default_base_url"]
        if name == self.provider and getattr(self, "model_override", None):
            cfg["model"] = self.model_override
        return cfg

    def available_providers(self) -> list[str]:
        names = list(self._chain())
        for n in self.config.get("providers", {}):
            if n not in names:
                names.append(n)
        return [n for n in names if self._api_key(n) is not None]

    def _chain(self) -> list[str]:
        order = list(self.config.get("fallback_order", []))
        if self.provider == "mock":
            return ["mock"]
        if self.provider in order:
            order = order[order.index(self.provider):] + order[:order.index(self.provider)]
        else:
            order = [self.provider] + [p for p in order if p != self.provider]
        # Plugin-only providers ride along at the end of the chain.
        for n in getattr(self, "_plugin_providers", {}):
            if n not in order:
                order.append(n)
        return order

    def _api_key(self, name: str) -> str | None:
        if name == "mock" or name in getattr(self, "_plugin_providers", {}):
            return ""
        cfg = self._provider_cfg(name)
        env = cfg.get("api_key_env", "")
        # Gemini also accepts the GOOGLE_API_KEY spelling.
        candidates = [env] + (["GOOGLE_API_KEY"] if name == "gemini" else [])
        for var in candidates:
            if var and os.environ.get(var):
                return os.environ[var]
        if cfg.get("api_key"):
            return cfg["api_key"]
        if cfg.get("requires_key") is False:
            return ""  # keyless local server (Ollama, LM Studio…)
        return None

    # -- BYOM management --------------------------------------------------
    def list_providers(self) -> list[dict]:
        """All known providers with resolved model/endpoint + availability."""
        names = (list(self.config.get("providers", {}))
                 + [n for n in getattr(self, "_plugin_providers", {})
                    if n not in self.config.get("providers", {})]
                 + ["mock"])
        out = []
        for name in dict.fromkeys(names):
            cfg = self._provider_cfg(name)
            plugin_obj = getattr(self, "_plugin_providers", {}).get(name)
            out.append({
                "name": name,
                "model": (getattr(plugin_obj, "model", None) or cfg.get("model")
                          if plugin_obj is not None else cfg.get("model")),
                "base_url": (getattr(plugin_obj, "base_url", None) or cfg.get("base_url")
                             if plugin_obj is not None else cfg.get("base_url")),
                "protocol": cfg.get("protocol", "openai"),
                "api_key_env": cfg.get("api_key_env", ""),
                "available": self._api_key(name) is not None,
                "source": getattr(self, "_provider_sources", {}).get(name, "config"),
                "current": name == self.provider,
            })
        return out

    def add_custom_provider(self, name: str, cfg: dict, persist: bool = True) -> dict:
        """Add a BYOM provider at runtime (+ persist to the user file)."""
        from .provider_registry import save_custom_provider, validate_provider
        clean = validate_provider(name, cfg)
        key = name.strip().lower()
        self.config.setdefault("providers", {})[key] = clean
        self._provider_sources[key] = "custom"
        chain = self.config.setdefault("fallback_order", [])
        if key not in chain:
            chain.append(key)
        if persist:
            save_custom_provider(key, clean)
        return clean

    def remove_custom_provider(self, name: str) -> bool:
        from .provider_registry import remove_custom_provider as _remove
        key = name.strip().lower()
        removed = _remove(key)
        if key in self.config.get("providers", {}):
            self.config["providers"].pop(key, None)
            removed = True
        chain = self.config.get("fallback_order", [])
        if key in chain:
            chain.remove(key)
        if self.provider == key:
            self.provider = self.config.get("default_provider", "gemini")
            self.model_override = None
        return removed

    def test_provider(self, name: str) -> dict:
        """Tiny live probe of one provider (no failover masking)."""
        provider_name, sep, model = (name or "").strip().partition(":")
        provider_name = provider_name.strip().lower()
        saved, saved_override = self.provider, self.model_override
        started = time.perf_counter()
        try:
            self.switch(provider_name + (f":{model}" if sep and model else ""))
            key = self._api_key(provider_name)
            if key is None:
                cfg = self._provider_cfg(provider_name)
                return {"ok": False,
                        "error": f"no API key (set {cfg.get('api_key_env', '?')})",
                        "duration_ms": 0.0}
            result = self._call(provider_name, key,
                                  [{"role": "user", "content": "Reply with: OK"}],
                                  None)
            ms = round((time.perf_counter() - started) * 1000, 1)
            return {"ok": True, "duration_ms": ms,
                    "model": self._provider_cfg(provider_name).get("model"),
                    "reply": (result.get("content") or "")[:120]}
        except Exception as exc:
            return {"ok": False, "duration_ms": round(
                        (time.perf_counter() - started) * 1000, 1),
                    "error": f"{type(exc).__name__}: {exc}"}
        finally:
            self.provider, self.model_override = saved, saved_override

    def list_models(self, name: str | None = None, force: bool = False) -> dict:
        """List a provider's REAL model catalog via its GET /models endpoint.

        Returns {"provider", "source": "live"|"configured"|"plugin"|"mock",
        "current_model", "models": [{id, name, description, context_length,
        free, tool_calling}], "error"?}. Results are cached 60s per
        provider (the fast path for switchers); the configured/default
        model is always included even if the endpoint is unreachable.
        """
        provider_name = (name or self.provider).strip().lower()
        cache = getattr(self, "_models_cache", None)
        if cache is None:
            cache = self._models_cache = {}
        now = time.time()
        if not force and provider_name in cache and cache[provider_name][0] > now:
            return copy.deepcopy(cache[provider_name][1])

        configured = self._provider_cfg(provider_name).get("model") \
            if provider_name in self.config.get("providers", {}) else None
        if self.provider == provider_name and self.model_override:
            configured = self.model_override
        fallback_entry = ({"id": configured, "name": configured, "description": "",
                           "context_length": None, "free": None,
                           "tool_calling": None, "configured": True}
                          if configured else None)
        result: dict = {
            "provider": provider_name,
            "current_model": configured,
            "models": [fallback_entry] if fallback_entry else [],
            "source": "configured",
        }
        if provider_name == "mock":
            result.update(source="mock", models=[
                {"id": "mock", "name": "mock (offline)", "description": "",
                 "context_length": None, "free": True, "tool_calling": False}])
            configured = "mock"
            result["current_model"] = "mock"
            cache[provider_name] = (now + 60, copy.deepcopy(result))
            return result
        plugin_obj = getattr(self, "_plugin_providers", {}).get(provider_name)
        if plugin_obj is not None and callable(getattr(plugin_obj, "chat", None)):
            model = getattr(plugin_obj, "model", None) or configured or provider_name
            result.update(source="plugin", current_model=model, models=[
                {"id": model, "name": model, "description": "provider plugin",
                 "context_length": None, "free": None, "tool_calling": None}])
            cache[provider_name] = (now + 60, copy.deepcopy(result))
            return result
        if provider_name not in self.config.get("providers", {}):
            result["error"] = f"unknown provider {provider_name!r}"
            return result

        cfg = self._provider_cfg(provider_name)
        base_url = (cfg.get("base_url") or "").rstrip("/")
        if not base_url:
            result["error"] = "no base_url configured for this provider"
            return result
        key = self._api_key(provider_name)
        proto = str(cfg.get("protocol", "openai")).lower()
        # Some catalogs (OpenCode Zen sits behind Cloudflare) reject
        # Python's default urllib user-agent with 403 — send a browser UA.
        user_agent = "Mozilla/5.0 (compatible; LiteCode/1.0)"
        headers = {"Accept": "application/json", "User-Agent": user_agent}
        if proto == "anthropic":
            if key:
                headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
        elif key:
            headers["Authorization"] = f"Bearer {key}"
        headers.update(cfg.get("extra_headers") or {})

        def _fetch(url: str, hdrs: dict):
            import urllib.request as _urlreq
            req = _urlreq.Request(url, headers=hdrs)
            with _urlreq.urlopen(req, timeout=min(self.timeout, 20)) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))

        payload = None
        last_error: Exception | None = None
        primary_error: Exception | None = None
        if provider_name == "gemini":
            # The OpenAI-compat base has no /models (404); the native
            # generativelanguage API lists models instead.
            native = base_url[:-len("/openai")] if base_url.endswith("/openai") else base_url
            native_headers = {"Accept": "application/json", "User-Agent": user_agent}
            if key:
                native_headers["x-goog-api-key"] = key
            try:
                payload = _fetch(native + "/models", native_headers)
            except Exception as exc:  # fall through to the compat endpoint
                last_error = primary_error = exc
        if payload is None:
            try:
                payload = _fetch(base_url + "/models", headers)
            except Exception as exc:
                last_error = exc
                if provider_name == "ollama":
                    try:  # native Ollama tags endpoint as fallback
                        tags_base = base_url[:-3] if base_url.endswith("/v1") else base_url
                        payload = _fetch(tags_base + "/api/tags",
                                         {"Accept": "application/json",
                                          "User-Agent": user_agent})
                    except Exception:
                        payload = None
        if payload is None:
            shown_error = primary_error or last_error  # Gemini: native error explains more
            result["error"] = (f"{type(shown_error).__name__}: {shown_error}"[:300]
                               if shown_error else "empty models response")
            cache[provider_name] = (now + 60, copy.deepcopy(result))
            return result

        entries = payload.get("data") or payload.get("models") or []
        models: list[dict] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            methods = entry.get("supportedGenerationMethods")
            if methods and "generateContent" not in methods:
                continue  # Gemini embedding/image-only models aren't chat models
            mid = entry.get("id") or entry.get("name")
            if not mid:
                continue
            if isinstance(mid, str) and mid.startswith("models/"):
                mid = mid[len("models/"):]  # native Gemini resource names
            pricing = entry.get("pricing") or {}
            is_free = entry.get("free")
            if not isinstance(is_free, bool) and pricing:
                try:
                    is_free = (float(pricing.get("prompt", 1)) == 0
                               and float(pricing.get("completion", 1)) == 0)
                except (TypeError, ValueError):
                    is_free = None
            if is_free is None:
                lowered = str(mid).lower()
                is_free = lowered.endswith(":free") or "-free" in lowered
            caps = entry.get("capabilities") or {}
            tool_calling = caps.get("tool_calling")
            if tool_calling is None and entry.get("supported_parameters"):
                tool_calling = "tools" in entry["supported_parameters"]
            raw_name = entry.get("name") or ""
            display_name = (raw_name if raw_name and not raw_name.startswith("models/")
                            else (entry.get("display_name")
                                  or entry.get("displayName") or mid))
            models.append({
                "id": mid,
                "name": display_name,
                "description": entry.get("description") or "",
                "context_length": entry.get("context_length")
                or entry.get("context_window")
                or entry.get("inputTokenLimit"),
                "free": is_free,
                "tool_calling": tool_calling,
                "configured": mid == configured,
            })
        if configured and all(m["id"] != configured for m in models):
            models.insert(0, fallback_entry)
        result.update(source="live", models=models)
        cache[provider_name] = (now + 60, copy.deepcopy(result))
        return result

    # -- public chat ----------------------------------------------------
    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """Chat with failover. Returns an OpenAI-style assistant message:
        ``{"role": "assistant", "content": str, "tool_calls": [...]}``."""
        errors: list[str] = []
        for idx, name in enumerate(self._chain()):
            key = self._api_key(name)
            if key is None:
                env_hint = self._provider_cfg(name).get("api_key_env", "?")
                errors.append(f"{name}: no API key (set {env_hint})")
                continue
            try:
                result = self._call(name, key, messages, tools)
                self.last_provider = name
                return result
            except RateLimitError as exc:
                errors.append(f"{name}: {exc}")
                if idx < len(self._chain()) - 1 and self.retry_delay_seconds:
                    time.sleep(self.retry_delay_seconds)
                continue
            except Exception as exc:
                if _is_rate_limit(exc):
                    errors.append(f"{name}: rate limited ({exc})")
                    if idx < len(self._chain()) - 1 and self.retry_delay_seconds:
                        time.sleep(self.retry_delay_seconds)
                    continue
                errors.append(f"{name}: {type(exc).__name__}: {exc}")
                continue
        raise NoProviderAvailable(
            "No LLM provider succeeded. Tried: " + "; ".join(errors)
            + ". Set a free key (GEMINI_API_KEY / OPENCODE_API_KEY / "
              "OPENROUTER_API_KEY / GROQ_API_KEY), add a BYOM provider "
              "(/provider add), or run with --mock.")

    # -- provider implementations --------------------------------------
    def _call(self, name, key, messages, tools) -> dict:
        if name == "mock":
            return self._call_mock(messages)
        plugin_obj = getattr(self, "_plugin_providers", {}).get(name)
        if plugin_obj is not None and callable(getattr(plugin_obj, "chat", None)):
            try:
                result = plugin_obj.chat(messages, tools)
            except TypeError:  # tolerate chat(messages) signatures
                result = plugin_obj.chat(messages)
            return _normalize_plugin_result(result)
        cfg = self._provider_cfg(name)
        if name == "gemini":
            result = self._call_gemini_sdk(key, cfg, messages, tools)
            if result is not None:
                return result
            # fall through to the OpenAI-compatible endpoint
        if str(cfg.get("protocol", "openai")).lower() == "anthropic":
            return self._call_anthropic(cfg, key, messages, tools)
        return self._call_openai_compatible(cfg, key, messages, tools)

    @staticmethod
    def _call_mock(messages: list[dict]) -> dict:
        last_user = next((m.get("content", "") for m in reversed(messages)
                          if m.get("role") == "user"), "")
        last_tool = next((m.get("content", "") for m in reversed(messages)
                          if m.get("role") == "tool"), None)
        if last_tool is not None and messages[-1].get("role") == "tool":
            return {"role": "assistant",
                    "content": f"[mock] Tool result received:\n{last_tool}\n\n[mock] Done.",
                    "tool_calls": []}
        return {"role": "assistant",
                "content": f"[mock] LiteCode offline mode — no API key needed. "
                           f"You said: {last_user}",
                "tool_calls": []}

    def _open_connection(self, scheme: str, host: str, port: int):
        cls = (http.client.HTTPSConnection if scheme == "https"
               else http.client.HTTPConnection)
        return cls(host, port, timeout=self.timeout)

    def _drop_connection(self, key) -> None:
        conn = self._conns.pop(key, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        """Close all pooled keep-alive connections."""
        with self._conn_lock:
            for conn in self._conns.values():
                try:
                    conn.close()
                except Exception:
                    pass
            self._conns.clear()

    def _post_json(self, url: str, key: str, payload: dict,
                   extra_headers: dict | None = None) -> dict:
        """POST JSON over a pooled keep-alive connection (1 stale retry)."""
        parsed = urllib.parse.urlparse(url)
        scheme = parsed.scheme or "https"
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        extra = dict(extra_headers or {})
        # Anthropic-style auth (x-api-key) replaces the Bearer header.
        if not any(k.lower() == "x-api-key" for k in extra):
            headers["Authorization"] = f"Bearer {key}"
        headers.update(extra)
        conn_key = (scheme, host, port)
        last_exc: Exception | None = None
        for _attempt in range(2):  # second try = fresh connection (stale pool entry)
            with self._conn_lock:
                conn = self._conns.get(conn_key)
                if conn is None:
                    conn = self._open_connection(scheme, host, port)
                    self._conns[conn_key] = conn
                try:
                    conn.request("POST", path, body=body, headers=headers)
                    resp = conn.getresponse()
                    data_bytes = resp.read()
                except (http.client.HTTPException, OSError) as exc:
                    last_exc = exc
                    self._drop_connection(conn_key)
                    continue
                if resp.status == 429:
                    self._drop_connection(conn_key)
                    raise RateLimitError(
                        "HTTP 429 rate limit: "
                        + data_bytes.decode("utf-8", errors="replace")[:300])
                if resp.status >= 400:
                    self._drop_connection(conn_key)
                    raise RuntimeError(
                        f"HTTP {resp.status}: "
                        + data_bytes.decode("utf-8", errors="replace")[:500])
                return json.loads(data_bytes.decode("utf-8"))
        raise RuntimeError(f"request failed after retry: {last_exc}")

    def _call_openai_compatible(self, cfg, key, messages, tools) -> dict:
        url = cfg["base_url"].rstrip("/") + "/chat/completions"
        payload: dict = {
            "model": cfg["model"],
            "messages": messages,
            "temperature": self.temperature,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        data = self._post_json(url, key, payload)
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        return {"role": "assistant",
                "content": message.get("content") or "",
                "tool_calls": message.get("tool_calls") or []}

    def _call_anthropic(self, cfg, key, messages, tools) -> dict:
        url = cfg["base_url"].rstrip("/") + "/messages"
        payload = _anthropic_payload(cfg, messages, tools, self.temperature)
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        headers.update(cfg.get("extra_headers") or {})
        data = self._post_json(url, key, payload, extra_headers=headers)
        return _anthropic_response(data)

    def _call_gemini_sdk(self, key, cfg, messages, tools) -> dict | None:
        """google-genai SDK fast path. Returns None if SDK unavailable;
        raises RateLimitError on quota errors so failover triggers."""
        try:
            from google import genai
            from google.genai import types
        except Exception:
            return None
        try:
            client = genai.Client(api_key=key)
            system = "\n".join(str(m.get("content", "")) for m in messages
                                 if m.get("role") == "system")
            convo = []
            for m in messages:
                if m.get("role") == "system":
                    continue
                convo.append(f"{m.get('role')}: {m.get('content', '')}")
            sdk_tools = None
            if tools:
                decls = []
                for t in tools:
                    fn = t.get("function", t)
                    decls.append(types.FunctionDeclaration(
                        name=fn["name"], description=fn.get("description", ""),
                        parameters=fn.get("parameters", {})))
                sdk_tools = [types.Tool(function_declarations=decls)]
            config = types.GenerateContentConfig(
                temperature=self.temperature, system_instruction=system or None,
                tools=sdk_tools)
            resp = client.models.generate_content(
                model=cfg["model"], contents="\n".join(convo), config=config)
            candidates = getattr(resp, "candidates", None) or []
            parts = getattr(getattr(candidates[0], "content", None), "parts", None) or []
            text, tool_calls = [], []
            for i, part in enumerate(parts):
                if getattr(part, "text", None):
                    text.append(part.text)
                fc = getattr(part, "function_call", None)
                if fc is not None and getattr(fc, "name", None):
                    tool_calls.append({
                        "id": f"gemini-{i}", "type": "function",
                        "function": {"name": fc.name,
                                     "arguments": json.dumps(dict(fc.args or {}))}})
            return {"role": "assistant", "content": "\n".join(text).strip(),
                    "tool_calls": tool_calls}
        except Exception as exc:
            if _is_rate_limit(exc):
                raise RateLimitError(str(exc)) from exc
            return None  # let the REST path try before giving up

"""Drop-in PROVIDER plugins (the BYOM plugin system, Claude-style).

Any ``*.py`` file in ``provider_plugins/`` (project or workspace) may
expose either:

* ``register_providers() -> dict[str, config] | list[config] | list[obj]``
  where a config is a dict like those in ``config.json`` (needs a
  ``name`` key when in a list), or an object with ``.name`` + config
  attributes (``model``, ``base_url``, ``api_key_env``…), or
* a callable provider object with ``.name`` and ``.chat(messages,
  tools=None) -> {"content": str, "tool_calls": [...]}`` for fully
  custom transports (WebSocket, local SDKs, RPC…).

Broken plugins are reported and skipped — they never crash startup.
``_*.py`` files are ignored (use them as templates). Like Claude Code
plugins, provider plugins are trusted local code: only add ones you
have read.
"""
from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

_CONFIG_KEYS = ("model", "model_env", "default_model", "base_url",
                "base_url_env", "default_base_url", "api_key_env",
                "api_key", "protocol", "requires_key", "extra_headers",
                "max_tokens", "free", "note")


@dataclass
class LoadedProviderPlugin:
    name: str
    path: Path
    configs: dict[str, dict] = field(default_factory=dict)
    callables: dict[str, object] = field(default_factory=dict)
    error: str = ""


def _load_module(path: Path):
    mod_name = f"litecode_provider_plugin_{path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _config_from_obj(obj) -> dict | None:
    cfg = {k: getattr(obj, k) for k in _CONFIG_KEYS if hasattr(obj, k)}
    name = getattr(obj, "name", None)
    if name:
        cfg.setdefault("name", name)
        return cfg
    return None


def _collect(plugin: LoadedProviderPlugin, module) -> None:
    result = None
    register = getattr(module, "register_providers", None)
    if callable(register):
        result = register()
    elif hasattr(module, "PROVIDER"):
        result = module.PROVIDER
    if result is None:
        plugin.error = "no register_providers() or PROVIDER found"
        return
    items: list = []
    if isinstance(result, dict):
        items = [{"name": k, **(v or {})} if isinstance(v, dict) else v
                 for k, v in result.items()]
    elif isinstance(result, (list, tuple)):
        items = list(result)
    else:
        items = [result]
    for item in items:
        if isinstance(item, dict):
            name = item.get("name")
            if not name:
                plugin.error = "a provider config is missing its 'name' key"
                continue
            plugin.configs[str(name).lower()] = {
                k: v for k, v in item.items() if k != "name"}
        elif callable(getattr(item, "chat", None)) and getattr(item, "name", None):
            plugin.callables[str(item.name).lower()] = item
        else:
            cfg = _config_from_obj(item)
            name = cfg.pop("name") if cfg else None
            if name:
                plugin.configs[str(name).lower()] = cfg
            else:
                plugin.error = f"unrecognized provider entry: {type(item).__name__}"


def load_provider_plugins(dirs: list[str | Path]) -> list[LoadedProviderPlugin]:
    loaded: list[LoadedProviderPlugin] = []
    seen_files: set[str] = set()
    for directory in dirs:
        directory = Path(directory)
        if not directory.is_dir():
            continue
        root = str(directory.resolve().parent)
        if root and root not in sys.path:
            sys.path.insert(0, root)
        for path in sorted(directory.glob("*.py")):
            if path.name.startswith("_") or str(path) in seen_files:
                continue
            seen_files.add(str(path))
            plugin = LoadedProviderPlugin(name=path.stem, path=path)
            try:
                _collect(plugin, _load_module(path))
            except Exception as exc:  # a bad plugin must not kill startup
                plugin.error = f"{type(exc).__name__}: {exc}"
            loaded.append(plugin)
    return loaded


def merge_provider_plugins(plugins: list[LoadedProviderPlugin]):
    """Return (configs, callables, sources) merged across plugins."""
    configs: dict[str, dict] = {}
    callables: dict[str, object] = {}
    sources: dict[str, str] = {}
    for plugin in plugins:
        for name, cfg in plugin.configs.items():
            configs[name] = cfg
            sources[name] = f"plugin:{plugin.name}"
        for name, obj in plugin.callables.items():
            callables[name] = obj
            sources[name] = f"plugin:{plugin.name}"
    return configs, callables, sources

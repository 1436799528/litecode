"""Auto-discover plugins from ``plugins/*.py``.

A plugin is any module exposing ``register_tools() -> list[Callable]``
(or a dict of name -> callable). Broken plugins are reported and
skipped — they never crash the agent. Stdlib-only (importlib).
"""
from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


@dataclass
class LoadedPlugin:
    name: str
    path: Path
    tools: dict[str, Callable] = field(default_factory=dict)
    error: str = ""


def _load_module(path: Path):
    mod_name = f"litecode_plugin_{path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def load_plugins(plugin_dir: str | Path | None = None) -> list[LoadedPlugin]:
    if plugin_dir is None:
        plugin_dir = Path(__file__).resolve().parent.parent / "plugins"
    plugin_dir = Path(plugin_dir)
    loaded: list[LoadedPlugin] = []
    if not plugin_dir.is_dir():
        return loaded
    # Let plugins import `core.…` / `tools.…` when run standalone.
    root = str(plugin_dir.resolve().parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    for path in sorted(plugin_dir.glob("*.py")):
        if path.name.startswith("_"):
            continue
        plugin = LoadedPlugin(name=path.stem, path=path)
        try:
            module = _load_module(path)
            register = getattr(module, "register_tools", None)
            if not callable(register):
                plugin.error = "no register_tools() found"
            else:
                result = register()
                items = result.items() if isinstance(result, dict) else (
                    (fn.__name__, fn) for fn in result
                )
                for tool_name, fn in items:
                    if callable(fn):
                        plugin.tools[tool_name] = fn
                if not plugin.tools:
                    plugin.error = "register_tools() returned no callables"
        except Exception as exc:  # a bad plugin must not kill startup
            plugin.error = f"{type(exc).__name__}: {exc}"
        loaded.append(plugin)
    return loaded


def get_all_tools(plugins: list[LoadedPlugin]) -> dict[str, Callable]:
    """Merge plugin tools; built-ins registered later win on collision
    if the caller updates in that order — here first plugin wins."""
    tools: dict[str, Callable] = {}
    for plugin in plugins:
        for name, fn in plugin.tools.items():
            tools.setdefault(name, fn)
    return tools


def list_plugins(plugins: list[LoadedPlugin]) -> str:
    if not plugins:
        return "No plugins found in plugins/"
    lines = [f"Loaded {len(plugins)} plugin(s):"]
    for p in plugins:
        if p.error:
            lines.append(f"  - {p.name} [ERROR: {p.error}]")
        else:
            lines.append(f"  - {p.name}: {', '.join(sorted(p.tools)) or '(no tools)'}")
    return "\n".join(lines)

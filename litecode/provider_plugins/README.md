# Provider plugins (BYOM, Claude-style)

Drop a `.py` file here (or in `<workspace>/provider_plugins/`) and LiteCode
loads it at startup — no core changes needed. Each plugin exposes
`register_providers()` returning provider config dicts
(`{"myname": {"model": …, "base_url": …, "api_key_env": …, "protocol": …}}`)
or callable provider objects with `.name` + `.chat(messages, tools=None)`.
Files starting with `_` are ignored (templates). See `_example_provider.py`.

**No-code alternative:** add providers from the Web UI BYOM panel or with
`/provider add <name> <base_url> <model> [env=VAR]` in chat — stored in
`~/.litecode/providers.json`, not in your repo.

⚠️ Provider plugins are trusted local code (like Claude Code plugins).
Only add files you have read.

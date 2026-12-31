# LiteCode

An ultra-lightweight, Claude Code–style autonomous coding agent for
low-spec laptops: edit code locally (pure Python, stdlib core, instant
start), and offload every heavy render to a **free Google Colab T4 GPU**.

```
local (weak PC)                     cloud (free)
─────────────────                   ─────────────
edit / search / test  ──git push──▶  Colab T4: remotion · ffmpeg · blender
LOCAL_SAFE_MODE                     CLOUD_GPU_MODE (auto-detected)
```

## Goals (locked in)

LiteCode's aims, fixed for this project:

1. **Ultra-light** — a Claude Code–style autonomous coding agent that runs
   comfortably on a low-spec student laptop (HP EliteBook, 8 GB RAM,
   Intel UHD 620): stdlib-only core, no Electron/Docker/heavy daemons,
   fast startup, tiny memory footprint.
2. **$0 models** — free LLM APIs (Gemini, OpenRouter `:free`, Groq,
   OpenCode Zen, FreeLLMAPI) with automatic failover; BYOM/OpenCode-style
   provider plugins so any OpenAI-compatible endpoint can be added.
3. **Heavy work offloaded** — GPU renders (Remotion/Three.js/FFmpeg/
   Blender) blocked locally without a GPU and redirected to free Google
   Colab T4 via the Drive notebook workflow.
4. **Real workstation UI** — Claude Desktop–clean interface (quiet
   sidebar, centered chat, slide-over sheet) with editor, terminal,
   diffs/review, browser preview, background tasks, subagents, side chat,
   sessions and checkpoints — all in one light web app.
5. **Safety you control** — workspace confinement, two permission modes
   (Auto/Manual) with an approval queue, auto-checkpoints before edits,
   audit log. Every chat is saved and survives restarts/workspace switches
   unless you delete it yourself.
6. **Beyond code** — IoT hub (MQTT/Modbus/sensors/rules), ElevenLabs
   speech, skills that travel between machines (folder/file/zip), and
   Google Drive + Colab as the cloud workspace.
7. **Honest engineering** — every feature covered by the test suite
   (`python3 test_litecode.py`), live-verified in the preview, no faked
   states or fabricated progress.

## Quick start

```bash
pip install -r requirements.txt   # optional but recommended (rich UI, SDKs)
export GEMINI_API_KEY="..."       # free key from Google AI Studio (see below)
python litecode.py
```

No key handy? Try it offline first:

```bash
python litecode.py --mock         # interactive, offline mock provider
python litecode.py --mock --once "hello"
python test_litecode.py           # full self-test, no keys needed
```

## Browser UI (zero extra dependencies)

```bash
python litecode.py --web          # or: python webui.py [--mock]
# open http://127.0.0.1:8765
```

Served by Python's built-in `http.server` from `webui.py` + `ui/index.html`
(fully inline CSS/JS — no CDN, no fonts, no Electron). One persistent agent
behind `/api/chat`, `/api/status`, `/api/model`, `/api/clear`; the page shows
GPU mode, live model switcher, skills/plugins/tools, and `[TOOL]` event chips
while a turn runs. Slash commands work in chat. Binds to localhost unless you
pass `--host`/`--port` (also settable via `webui` in `config.json`).

### Interface (clean, Claude Code–style)

The chat surface is deliberately quiet — transcript first, controls in the
prompt footer / side panels:

- **Prompt footer:** attach 📎, folder/file picker, permission-mode menu,
  provider + live model selects, send. Status line under it shows
  model · hardware mode · workspace · git branch · context tokens · tools.
- **Modes (⇧⇥ cycles):** `default` (all tools), `accept edits`, and
  **`plan`** — read-only: LiteCode explores and presents a plan but cannot
  edit files or run shell (enforced in the agent, not just the UI);
  CLI/API: `/mode`, `POST /api/mode`.
- **`/`** slash palette (↑/↓ + Enter) · **`@`** file mentions (workspace
  file picker; the file's content is included in your message) ·
  **`!`** run a shell command directly (`$ cmd` + output) ·
  **`#note`** saves to project memory (`CLAUDE.md`, loaded into every
  future prompt; drawer *Memory* panel + `/memory`).
- **Todos:** the agent tracks multi-step work with `update_todos`
  (`plugins/todos.py`, stored in `.litecode/todos.json`); the Web UI shows
  a live task card above the prompt, CLI via `/todos`.
- **Context:** approximate token meter in the status line;
  `/compact` summarises old turns (`POST /api/chat` returns fresh
  `context`/`todos`/`permission_mode` after every turn).
- **Keyboard:** `?` shortcuts modal · `↑/↓` prompt history (saved locally) ·
  `esc` closes menus or **stops** a running turn · `ctrl L` clear ·
  `ctrl K` focus prompt · `ctrl O` verbose tool lines · drag-drop/paste
  files & images (see *Picking folders & files* below).

## Workstation (five-region, FORGE-style)

Styled like **Claude Desktop** (not an IDE): a quiet cream sidebar with your
chats/sessions and files, one centered conversation column (768px), and a
floating rounded composer. Power features live in a slide-over **sheet**
(like Claude's artifacts pane) that stays hidden until needed:

1. **Sidebar (Chats)** — named sessions (create / switch / delete; the open
   session autosaves after every turn and resumes on restart) and a **Files**
   tree of the workspace (junk and dot-folders pruned), create-file/folder.
2. **Agent workspace** — the Claude-style transcript (plans, tool calls,
   todos, context meter) exactly as before.
3. **Sheet → File** — click any file and the sheet slides open on a tabbed
   editor with line numbers (`Ctrl+S` saves; a checkpoint is taken first).
4. **Terminal drawer** — toggled from the header (`▭ terminal`, hidden by
   default): run commands in the workspace, or in the **background**
   (`Shift+Enter`) with task chips; output shown verbatim.
5. **Sheet → Approvals / Preview / Checkpoints / Git / MCP** — pending tool
   calls in Manual mode (a toast above the composer
   announces them), live `/api/preview` + audit trail, one-click checkpoint
   restore, git branch/status/diff/commit/push, MCP register/test/remove.

Header toggles (`◧ chats`, `◨ panels`, `▭ terminal`) show/hide each part,
panes drag-resize, and the layout persists in `localStorage`. On small
screens the sidebar and sheet become overlays, Claude-style.

**Runtime enforcement (backend):** permission modes are exactly
`auto | manual`. **Auto**: the agent acts directly — no approval prompts
ever (out-of-workspace writes are hard-blocked, not asked about).
**Manual**: every non-read-only tool pauses for approval (`/api/approvals`,
CLI prompt, 300 s timeout ⇒ deny) instead of trusting the model. Every `write_file`/`edit_file` auto-creates a **checkpoint**
(`core/checkpoints.py`, `<ws>/.litecode/checkpoints/`) before touching the
disk, restorable via `/checkpoints` or the Inspector tab. All tool calls
land in an **audit log** (memory + `<ws>/.litecode/audit.jsonl`, `/audit`).
The model can **delegate** read-only subagents (`delegate_task`:
explore/review/test roles — they cannot write). Sessions persist under
`<ws>/.litecode/sessions/` (`/sessions`, `/session new|switch|delete`).
All editor/terminal paths are confined to the workspace
(`core/workspace.py:safe_workspace_path`). Sessions/chats are autosaved
after every turn (Web UI and CLI) and before workspace switches — they
persist in `<ws>/.litecode/sessions/` until you delete them.

Backends: `core/checkpoints.py`, `core/sessions.py`, workstation routes in
`webui.py` (`/api/files/*`, `/api/terminal*`, `/api/git*`,
`/api/checkpoints*`, `/api/sessions*`, `/api/approvals*`, `/api/mcp*`,
`/api/preview*`). Covered by `test_workstation_features` + `test_blueprint_interface_features`
(273 checks total, `python3 test_litecode.py`).

### Claude Code desktop blueprint mapping (Dec 2026 spec)

The UI follows the redesigned Claude Desktop **Code tab** blueprint,
adapted to LiteCode's single-file web stack (no desktop shell, pop-out
windows, or multi-window panes — the sheet/drawer pattern covers the same
jobs in one browser tab):

- **Sidebar** — `+ New chat`, session **search**, **Pinned** / Chats /
  **Archived** groups, per-session **⋯ menu** (pin, rename, archive,
  delete via `POST /api/sessions/flag`; CLI: `/session pin|archive|rename`),
  live status dot (working / awaiting approval). Autosave preserves
  pin/archive/title (`core/sessions.py`).
- **Session header** — clickable title (rename), Terminal / Changes /
  Browser / Files / Panels toggles, and the **⋯ More menu** (view options,
  transcript view, theme, clear, shortcuts). Hidden on the welcome screen.
- **New-session screen** — dotted-grid canvas, suggestion pills that
  *fill* the composer for editing, and an environment strip under the
  composer (folder · Local/Cloud · ⎇ branch · mode).
- **Composer** — `+` menu (attach files/folder, side chat, terminal,
  panels), permission + model selectors, **context pill** with breakdown
  popover, send button states (muted → accent → ■ stop).
- **Details inspector** (sheet tab) — Environment / Changes (+/− per file
  from git numstat) / Running (background tasks + subagents) / Context
  cards, per blueprint §9.
- **Changes viewer** — per-file colored diffs (green/red), hover `+` per
  line for **review comments**, one click sends them to the agent.
- **Plan pane** — todo-mirrored steps with states; in Manual mode
  *Approve & execute* switches to Auto and instructs the agent to proceed.
- **Side chat** (`Ctrl+;`) — floating read-only Q&A (`POST /api/chat`
  with `side:true` runs against a history slice in Manual+auto-deny (read-only) and restores
  the main conversation/mode byte-for-byte).
- **Browser pane** — back/forward/reload navigation over the preview.
- **Editor** — optional debounced **auto-save** toggle + revert.
- **Transcript views** — Normal / Thinking / Verbose (`Ctrl+O`), clickable
  file paths in messages and tool lines open the editor.
- **Shortcuts** (§24) — `Ctrl+\`` terminal, `Ctrl+Shift+B` browser,
  `Ctrl+Shift+D` changes, `Ctrl+;` side chat, `Ctrl+O` transcript,
  `Ctrl+Shift+M/I` mode/model, `Ctrl+Tab` cycle sessions, `Ctrl+/`
  shortcuts, `Ctrl+N` new session.
- **Theme** — light (warm off-white) / dark (charcoal) toggle in the
  sidebar foot, persisted.

Honest adaptations: no syntax-highlighting overlay editor (textarea),
no real pop-out/docking window manager (one resizable sheet + drawer),
no visual element picker, scheduled tasks, git worktrees or SSH/WSL
environments in this light build — workspace presets (Local / Colab /
Drive / GitHub) cover the environment story, and checkpoints already
isolate risky edits.

## Blender → Roblox plugin (`plugins/blender_roblox.py`)

New tools, auto-loaded like every plugin (skill: `blender-roblox`):

- `inspect_blend_file("scene.blend")` — objects/materials/modifiers/actions
  via headless Blender when installed (`BLENDER_PATH` to override), else a
  graceful header report + install guidance.
- `convert_blend_file("scene.blend", "scene.fbx")` — headless export to
  `fbx` (Roblox Studio MeshParts), `glb` (web/Three.js) or `obj`. Conversion
  only — it never renders, so it's safe cheap work for a weak laptop.
- `inspect_mesh_file("model.obj" | "model.glb")` — pure-Python vertex/tri
  counts, bounds, materials, and warnings (missing UVs/normals, degenerate
  faces, high tri counts). No Blender needed.
- `convert_obj_for_roblox("in.obj", "out.obj", scale=…)`
  — pure-Python uniform scaling + fan triangulation into a clean,
  Roblox-importable triangle OBJ.

## IoT Hub (`iot/` package + `iot_hub` plugin + CLI)

Everything needed to talk to real hardware, stdlib-first:

| Need | Where |
|---|---|
| Find devices on your LAN | `discover_devices` — concurrent connect-scan + ARP + reverse DNS, optional mDNS browsing (`iot/discovery.py`) |
| MQTT publish/subscribe | Pure-Python MQTT 3.1.1 client with wildcards, keepalive, auto-reconnect, TLS (`iot/mqtt_client.py`) — no paho needed |
| Modbus/TCP + RTU sensors/PLCs | `read_modbus_tcp`, function 01–04, persistent connections, CRC-16/RTU (`iot/modbus.py`) |
| HTTP JSON sensors (ESP32 etc.) | `poll_http_sensors` — **parallel** polling of many targets (`iot/sensors.py`) |
| USB serial sensors | `list_serial_ports`, `read_serial_sensor` (pyserial, optional) |
| Bluetooth LE | `scan_ble_devices` (bleak or bluetoothctl, optional) |
| Raspberry Pi GPIO | `gpio_control` — real RPi.GPIO on a Pi, simulated safely elsewhere |
| Telemetry | SQLite WAL store, batch inserts, indexed queries, CSV export (`iot/storage.py`) |
| Alerts | Threshold rules with cooldowns + webhooks (`iot/rules.py`, see `iot_rules.json`) |
| No hardware handy? | `virtual_sensor_reading` — deterministic simulated sensors for dev/testing |

Token-free CLI (no LLM round-trip, fastest path):

```bash
python iot_hub.py discover --network 192.168.1.0/24 [--mdns]
python iot_hub.py poll --url esp32=http://192.168.1.50/data --store
python iot_hub.py publish --host 192.168.1.10 --topic sensors/temp --message "24.5"
python iot_hub.py collect --host 192.168.1.10 --topic "sensors/#" --seconds 5
python iot_hub.py virtual --type dht22 --store
python iot_hub.py query --device esp32 --limit 10
python iot_hub.py modbus --host 192.168.1.60 --register 0 --count 4
```

Firmware starters live in `templates/iot/`: `esp32_mqtt_sensor.ino`
(Arduino + Home Assistant MQTT discovery + LWT), `micropython_main.py`
(ESP32 MicroPython), and `raspberry_pi_agent.py` (Pi edge agent with
offline SQLite spool → MQTT flush). The Web UI gained an **IoT Hub**
panel (Discover / Virtual sensor / Poll & store) backed by
`/api/iot/*` endpoints. Config under `"iot"` in `config.json`
(broker, database, rules file).

## Speed engineering (measured, not claimed)

`python benchmark_litecode.py` (offline) prints live numbers. Highlights:

- **LLM HTTP keep-alive pool** — one TCP+TLS connection reused across
  turns per provider (verified by test: two chats, one connection).
- **2-second TTL cache** on `list_files`/`search_code`, instantly
  invalidated by writes — repeat searches drop from ~29 ms to ~0.04 ms.
- **Iterative `os.scandir` search** that never descends into ignored
  directories; **lazy imports everywhere** (IoT backends load on first
  use only, so agent construction stays ~26 ms in-process).
- **Parallel by default where it pays**: sensor polling, LAN scans
  (128 workers), reverse DNS.
- **SQLite WAL + single-transaction batches**: 2,000 readings in
  ~12 ms; indexed latest-value queries ~1 ms.
- `TCP_NODELAY` on MQTT/Modbus sockets; cached GPU probe; skill/plugin
  loading is a single sorted glob each.

## Providers & BYOM (bring your own model, Claude-style)

LiteCode is model-agnostic. Built-in presets: `gemini`, `opencode`,
`openrouter`, `groq`, `freellmapi`, `openai`, `anthropic`, plus keyless
local `ollama`/`lmstudio` — and you can add **any** OpenAI- or
Anthropic-compatible endpoint three ways, no core changes:

1. **Web UI BYOM panel** (sidebar): name + base URL + model + key env →
   *Add provider*, then pick it in the Model menu; *Test selected* probes it.
2. **Chat slash commands**:
   ```
   /providers                                  list everything, with sources
   /provider add myapi https://…/v1 model-x env=MYAPI_API_KEY
   /provider add local http://localhost:8080/v1 my-model nokey
   /provider test myapi                        one tiny live probe
   /provider remove myapi
   /model myapi:some-other-model               provider:model override
   ```
   Saved to `~/.litecode/providers.json` (literal keys you paste are stored
   owner-only `0600` in that user file — prefer `env=` references).
3. **Provider plugins**: drop a `.py` in `provider_plugins/` exposing
   `register_providers()` (config dicts or callable objects with
   `.chat(messages, tools)`); see `provider_plugins/_example_provider.py`.
   Trusted local code, like Claude Code plugins.

Env-var presets (Claude-style `*_BASE_URL` / `*_MODEL` overrides):
`OPENAI_*`, `ANTHROPIC_*` (Messages API protocol built in),
`OPENCODE_MODEL`, `FREELLMAPI_MODEL`/`FREELLMAPI_BASE_URL`,
`OLLAMA_*`, `LMSTUDIO_*`. Failover chain: `config.json`
`fallback_order` (gemini → opencode → openrouter → groq → freellmapi →
your custom providers), starting from whichever provider you selected.

### OpenCode (free Zen models)
Get a key at opencode.ai/auth, then:
```bash
export OPENCODE_API_KEY="..."        # never paste/commit keys into the repo
python litecode.py --model opencode  # default free model: big-pickle
python litecode.py --model opencode:nemotron-3.5-lightning-free
```
Zen's free lineup rotates (`big-pickle`, `nemotron-*-free`, `mimo-*-free`, …);
check the current catalog in OpenCode/`/models` if one retires — any Zen
model slug works via `opencode:<model>` or `OPENCODE_MODEL`.

### FreeLLMAPI (one key, many free tiers, runs locally)
Install/run the FreeLLMAPI router app (`npx freellmapi`, dashboard on
`http://localhost:3001`), add your free-tier keys there, copy its unified
key, then:
```bash
export FREELLMAPI_API_KEY="freellmapi-..."
python litecode.py --model freellmapi          # model "auto/coding:free" (hosted endpoint)
python litecode.py --model freellmapi:deepseek-v4-flash-free
```

## Model catalogs & workspaces

**Live model lists:** the switcher no longer hardcodes models. Pick a
provider and LiteCode fetches its real `GET /models` catalog (cached 60s):
the Web UI's second dropdown lists every model for that provider; in chat
`/models freellmapi` (or `--list-models freellmapi`) prints id, display
name, context size, free/tools badges. FreeAI currently exposes 7 —
`auto/coding:free`, `auto/chat:free`, `auto/reasoning:free` (these auto
routes fan out to their full upstream pool) plus 4 direct
`cheaperinference/*` models — while OpenRouter lists 400+. Switch with
`/model freellmapi:auto/chat:free` or the dropdowns. If a catalog fetch
fails, the configured model is still offered.

**Workspaces (like Claude Code's directory, plus cloud):** `/workspace`
shows where you are and the presets; switch with a PC path
(`/workspace ~/projects/myapp`), create (`/workspace new <path>`), cloud
(`/workspace cloud` = Colab Drive `/content/drive/MyDrive` when running in
Colab, `/workspace drive` = synced Google Drive folder), or a repo you
clone in-app (`/workspace clone https://github.com/owner/repo` →
`~/litecode-workspaces/repo`). The Web UI drawer has the same controls.
Switching reloads that workspace's skills/providers and resets the chat.

## Free API keys (pick any one — failover uses the rest automatically)

| Provider | Model | Get a free key |
|---|---|---|
| `gemini` (default) | `gemini-2.5-flash` | `GEMINI_API_KEY` — Google AI Studio |
| `openrouter` | `openrouter/free` (auto-routes to a live free model) | `OPENROUTER_API_KEY` — openrouter.ai |
| `groq` | `llama-3.3-70b-versatile` | `GROQ_API_KEY` — groq.com |
| `opencode` | `big-pickle` (+ rotating `*-free` models) | `OPENCODE_API_KEY` — opencode.ai/auth |
| `freellmapi` | `auto/coding:free` (hosted FreeAI endpoint; `FREELLMAPI_BASE_URL` overrides) | `FREELLMAPI_API_KEY` |
| `ollama` / `lmstudio` | your local model | none (keyless, localhost) |

On a 429/quota error the router waits 2s and transparently retries the
next provider. Switch any time with `--model groq` or `/model groq`.

**Keys via `.env`:** drop `OPENROUTER_API_KEY=…`, `FREELLMAPI_API_KEY=…`,
`ELEVENLABS_API_KEY=…` etc. into `litecode/.env` (gitignored) — LiteCode
auto-loads it at startup; real environment variables still win.

**ElevenLabs speech** is a plugin, not a chat provider
(`plugins/elevenlabs_speech.py`): ask LiteCode to *“list elevenlabs
voices”*, *“say ‘hello’ with elevenlabs and save speech.mp3”*, or
*“transcribe meeting.mp3”* — tools `list_elevenlabs_voices`,
`text_to_speech`, `transcribe_audio`. Note: some stock library voices
(Rachel etc.) are blocked on free API accounts; use a voice from
`list_elevenlabs_voices` (the config default is set to such a voice).

## Slash commands

| Command | Effect |
|---|---|
| `/skills` | list loaded `.agents/skills/*/SKILL.md` |
| `/skill save\|export\|import\|list` | save/export/import portable skills (folder or `.md` file; `--global` = all workspaces) |
| `/attach <file\|image>` | attach a file/image to your next message (`/attach clear` undoes) |
| `/browse [folder]` | list folders/files to pick from (then `/workspace` / `/attach`) |
| `/workspace …` | PC / cloud / Drive / GitHub-clone workspace switch |
| `/drive` | detect Google Drive + Colab cloud workspace |
| `/plugins` | list loaded `plugins/*.py` + their tools |
| `/tools` | list all callable tools |
| `/model <name>` | switch provider (`gemini\|openrouter\|groq\|mock`) |
| `/mode [auto\|manual]` | permission mode (Auto = act directly; Manual = approve every write/shell tool) |
| `/compact` | summarise old turns to free context space |
| `/memory [text]` | project memory in `CLAUDE.md` (Web UI: type `#text`) |
| `/todos [add <text>\|clear]` | task list (agent updates it via `update_todos`) |
| `/gpu` | show `LOCAL_SAFE_MODE` vs `CLOUD_GPU_MODE` |
| `/clear` | reset conversation memory (saves tokens) |
| `/help`, `/exit` | help / quit |

CLI flags: `--once "<prompt>"` (single shot), `--workspace <dir>`,
`--config <config.json>`, `--web [--host H] [--port P]`, `--version`.

## How the pieces fit (per the blueprint)

- **`core/safety_guard.py`** — cached `nvidia-smi` probe. Without a GPU
  it blocks `remotion render`, `remotion still --frames`, `ffmpeg -i …`,
  `blender -b`, returning an actionable `BLOCKED_NO_GPU` message; on a
  Colab T4 the same commands (incl. `--gl=angle`) are unlocked.
  Force a mode in tests with `LITECODE_FORCE_GPU=0|1`.
- **`core/llm_router.py`** — one OpenAI-format interface over Gemini
  (google-genai SDK fast-path, REST fallback), OpenRouter `:free`, and
  Groq, with automatic 429 failover in `config.json` order.
- **`tools/`** — `list_files`, `search_code`, `read_file` (numbered
  slices), `write_file`, `edit_file` (surgical, fails on ambiguous
  matches), `run_command` (timeout + GPU guard), `fetch_url`.
- **`plugins/`** — drop in any `.py` exposing `register_tools()`;
  bundled: `git_push_changes` (git_sync), `prepare_colab_render`
  (colab_offload → writes `render_colab.ipynb`, prints the one-line
  T4 command rendering to `/content/drive/MyDrive/roblox-renders/`),
  the Blender→Roblox tools in `blender_roblox` (`inspect_blend_file`,
  `convert_blend_file`, `inspect_mesh_file`, `convert_obj_for_roblox`), and
  the 13-tool IoT hub in `iot_hub` (see "IoT Hub" above).
- **`webui.py` + `ui/index.html`** — browser chat UI on the stdlib
  `http.server` (see "Browser UI" above); no new dependencies.
- **`.agents/skills/`** — `cloud-render` (edit → push → Colab render),
  `roblox-qa` (30-frame `--frames=0-30 --gl=angle --scale=0.5`
  preview + FFmpeg frame extraction before any 1080p render), and
  `blender-roblox` (inspect → convert → validate → import). Add your
  own skill folders the same way; workspace skills shadow bundled ones.

## Rendering in Google Colab (the $0 workflow)

1. Locally, ask LiteCode for the render → it runs `git_sync`, then
   `colab_offload`, producing `render_colab.ipynb`.
2. Push the repo to GitHub, open `templates/render_colab.ipynb` in
   Colab, set Runtime → **T4 GPU**, clone/run — Drive auto-mounts and
   the render lands in `My Drive/roblox-renders/`.
3. Or upload the whole `litecode/` folder to Drive and run
   `python litecode.py` in a Colab cell: `nvidia-smi` succeeds there,
   so it flips to `CLOUD_GPU_MODE` automatically.

## Notes on the "lightweight" budget

The agent core uses **only the Python standard library** (HTTP via
`urllib`, HTML stripping via `html.parser`). `rich`, `prompt_toolkit`,
`google-genai`, `openai`, `requests`, and `beautifulsoup4` are optional
enhancements from `requirements.txt`, imported lazily — missing ones
degrade gracefully to plain printing/input/REST. That's what keeps
startup near-instant and memory tiny on a student laptop.

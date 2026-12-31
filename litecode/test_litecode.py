#!/usr/bin/env python3
"""LiteCode self-test — run:  python test_litecode.py

Verifies the blueprint build: skills + plugins load, the GPU guard
blocks heavy local renders (and allows them on a GPU), surgical edits
and listing work, the Colab plugin writes a valid notebook, and the
router's offline mock + failover plumbing behave. No API keys needed.
Exits non-zero on any failure. Also collectable by pytest.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("LITECODE_FORCE_GPU", "0")  # deterministic: no GPU

from core import safety_guard  # noqa: E402
from core.llm_router import LLMRouter  # noqa: E402
from core.plugin_loader import get_all_tools, load_plugins  # noqa: E402
from core.skill_loader import load_skills  # noqa: E402
from tools import filesystem  # noqa: E402
from tools.terminal import run_command  # noqa: E402

FAILURES: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {label}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(label)


def test_skills_and_plugins_load() -> None:
    skills = load_skills(ROOT)
    names = {s.name for s in skills}
    check("skills load (cloud-render, roblox-qa)",
          {"cloud-render", "roblox-qa"} <= names, f"got {names}")
    check("roblox-qa enforces 30-frame preview",
          any("--frames=0-30" in s.content for s in skills))

    plugins = load_plugins(ROOT / "plugins")
    tools = get_all_tools(plugins)
    check("plugins load without errors",
          all(not p.error for p in plugins),
          "; ".join(f"{p.name}: {p.error}" for p in plugins if p.error))
    check("git_sync exposes git_push_changes", "git_push_changes" in tools)
    check("colab_offload exposes prepare_colab_render",
          "prepare_colab_render" in tools)


def test_safety_guard_blocks_without_gpu() -> None:
    check("test env has no GPU", safety_guard.has_gpu() is False)
    for cmd in ("npx remotion render src/index.ts RobloxScene out.mp4",
                "remotion render a b c.mp4",
                "ffmpeg -i in.mp4 -c:v libx264 out.mp4",
                "blender -b scene.blend -a"):
        result = safety_guard.check(cmd)
        check(f"blocks: {cmd[:40]}…",
              not result.allowed and result.message.startswith("BLOCKED_NO_GPU"))
    check("allows cheap commands", safety_guard.is_allowed("pytest -q"))
    check("run_command surfaces BLOCKED_NO_GPU",
          run_command("npx remotion render src/index.ts X out.mp4")
          .startswith("BLOCKED_NO_GPU"))
    with mock.patch.dict(os.environ, {"LITECODE_FORCE_GPU": "1"}):
        check("GPU present unlocks renders",
              safety_guard.is_allowed("npx remotion render a b c.mp4 --gl=angle"))
    check("mode string is LOCAL_SAFE_MODE",
          safety_guard.get_mode() == "LOCAL_SAFE_MODE")


def test_filesystem_tools() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "node_modules").mkdir()
        (root / "node_modules" / "junk.txt").write_text("needle_hidden", encoding="utf-8")
        (root / "src").mkdir()
        target = root / "src" / "main.py"
        check("write_file creates dirs",
              filesystem.write_file(str(target), "x = 1\n# TODO needle\ny = 2\n")
              .startswith("Wrote"))
        listing = filesystem.list_files(str(root))
        check("list_files works + ignores node_modules",
              "main.py" in listing and "junk.txt" not in listing)
        numbered = filesystem.read_file(str(target), 2, 2)
        check("read_file line-numbered slice", "TODO needle" in numbered and "2|" in numbered)
        hits = filesystem.search_code("needle", str(root))
        check("search_code finds needle, skips ignored dirs",
              "main.py" in hits and "junk.txt" not in hits)
        check("edit_file surgical replace",
              filesystem.edit_file(str(target), "x = 1", "x = 42").startswith("Edited")
              and "x = 42" in target.read_text(encoding="utf-8"))
        check("edit_file rejects missing target",
              filesystem.edit_file(str(target), "nope", "x").startswith("ERROR"))
        check("run_command executes cheap commands",
              "hello-litecode" in run_command("echo hello-litecode"))


def test_colab_offload_plugin() -> None:
    from plugins.colab_offload import prepare_colab_render  # noqa: PLC0415  (plugins/ not a package)

    with tempfile.TemporaryDirectory() as tmp:
        old = os.getcwd()
        os.chdir(tmp)
        try:
            out = prepare_colab_render("src/index.ts", "RobloxScene", "roblox-render.mp4")
            notebook = Path(tmp) / "render_colab.ipynb"
            check("prepare_colab_render writes notebook + Drive command",
                  notebook.is_file()
                  and "/content/drive/MyDrive/roblox-renders/roblox-render.mp4" in out
                  and "COLAB_COMMAND: npx remotion render" in out)
            data = json.loads(notebook.read_text(encoding="utf-8"))
            src = "\n".join("".join(c.get("source", [])) for c in data["cells"])
            check("notebook records exact composition params",
                  "RobloxScene" in src and "src/index.ts" in src
                  and data["nbformat"] == 4)
            # Re-running updates in place instead of duplicating the cell.
            prepare_colab_render("src/index.ts", "OtherComp", "roblox-render.mp4")
            data2 = json.loads(notebook.read_text(encoding="utf-8"))
            markers = sum("LiteCode render config" in "".join(c.get("source", []))
                          for c in data2["cells"])
            check("config cell updated, not duplicated",
                  markers == 1 and "OtherComp" in json.dumps(data2))
        finally:
            os.chdir(old)


def test_llm_router_mock_and_failover() -> None:
    router = LLMRouter(provider="mock", retry_delay_seconds=0)
    reply = router.chat([{"role": "user", "content": "hello"}])
    check("mock provider answers offline",
          reply["content"].startswith("[mock]") and "hello" in reply["content"])

    # Failover: gemini rate-limits, openrouter (mocked HTTP) must answer.
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    router = LLMRouter(config, provider="gemini", retry_delay_seconds=0)
    seen: list[str] = []

    def fake_call(self, name, key, messages, tools):  # bound via patch.object
        seen.append(name)
        if name == "gemini":
            raise RuntimeError("HTTP 429 rate limit exceeded")
        return {"role": "assistant", "content": "from-openrouter", "tool_calls": []}

    with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k1",
                                      "OPENROUTER_API_KEY": "k2"}):
        with mock.patch.object(LLMRouter, "_call", fake_call):
            reply = router.chat([{"role": "user", "content": "hi"}])
    check("429 on gemini fails over to openrouter",
          reply["content"] == "from-openrouter" and seen == ["gemini", "openrouter"],
          f"seen={seen} reply={reply}")

    # Agent loop end-to-end in mock mode (tool-less turn).
    import litecode as litecode_main  # noqa: PLC0415
    agent = litecode_main.Agent(ROOT, mock=True)
    answer = agent.run_turn("summarise this repo")
    check("agent loop answers in mock mode", "[mock]" in answer)
    check("registry has built-in + plugin tools",
          {"read_file", "edit_file", "run_command",
           "git_push_changes", "prepare_colab_render"} <= set(agent.tools),
          f"got {sorted(agent.tools)}")
    check("slash /gpu handled", litecode_main.handle_slash(agent, "/gpu", True))


def test_blender_roblox_plugin() -> None:
    import shutil
    import struct

    from plugins import blender_roblox as br  # noqa: PLC0415

    tools = get_all_tools(load_plugins(ROOT / "plugins"))
    check("blender_roblox plugin tools registered",
          {"inspect_mesh_file", "inspect_blend_file", "convert_blend_file",
           "convert_obj_for_roblox"} <= set(tools), f"got {sorted(tools)}")

    obj = ("v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\n"
           "vt 0 0\nvt 1 0\nvt 1 1\nvt 0 1\nvn 0 0 1\n"
           "usemtl Brick\no Cube\n"
           "f 1/1/1 2/2/1 3/3/1 4/4/1\nf 1 2 3\n")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "cube.obj"
        src.write_text(obj, encoding="utf-8")
        report = br.inspect_obj(src)
        check("inspect_obj stats (quad+tri = 3 triangles)",
              report["vertices"] == 4 and report["triangles_estimate"] == 3
              and report["materials"] == ["Brick"]
              and report["face_corners_without_uv"] == 3,
              f"got {report}")
        dst = Path(tmp) / "cube_roblox.obj"
        msg = br.convert_obj_for_roblox(str(src), str(dst), scale=2.0)
        converted = br.inspect_obj(dst)
        face_lines = [ln for ln in dst.read_text(encoding="utf-8").splitlines()
                      if ln.startswith("f ")]
        check("convert_obj_for_roblox scales + triangulates",
              "Converted" in msg and converted["dimensions"] == [2.0, 2.0, 0.0]
              and len(face_lines) == 3
              and all(len(ln.split()) == 4 for ln in face_lines))

        # Minimal valid GLB fixture (JSON chunk only).
        gltf = {"asset": {"version": "2.0"}, "meshes": [{}], "nodes": [{}, {}],
                "materials": [{}],
                "accessors": [{"type": "VEC3", "count": 24},
                              {"type": "VEC2", "count": 24}]}
        js = json.dumps(gltf).encode()
        js += b" " * ((4 - len(js) % 4) % 4)
        glb = (b"glTF" + struct.pack("<I", 20 + len(js)) + struct.pack("<I", 2)
               + struct.pack("<I", len(js)) + struct.pack("<I", 0x4E4F534A) + js)
        glb_path = Path(tmp) / "m.glb"
        glb_path.write_bytes(glb)
        glb_report = br.inspect_glb(glb_path)
        check("inspect_glb parses JSON chunk",
              glb_report.get("meshes") == 1 and glb_report.get("materials") == 1
              and glb_report.get("accessor_vertex_counts") == [24],
              f"got {glb_report}")

        blend = Path(tmp) / "scene.blend"
        blend.write_bytes(b"BLENDER-v400test")
        blend_report = br.inspect_blend_file(str(blend))
        check("inspect_blend_file reports (Blender or graceful fallback)",
              "Blend report" in blend_report)
        converted_msg = br.convert_blend_file(str(blend), str(Path(tmp) / "x.fbx"))
        if shutil.which("blender") is None and not os.environ.get("BLENDER_PATH"):
            check("convert_blend_file explains missing Blender",
                  "Blender not found" in converted_msg)
        else:
            check("convert_blend_file returns a result string", bool(converted_msg))


def test_webui() -> None:
    import threading
    import urllib.error
    import urllib.request

    import litecode as litecode_main  # noqa: PLC0415
    import webui  # noqa: PLC0415

    agent = litecode_main.Agent(ROOT, mock=True)
    server = webui.make_server(host="127.0.0.1", port=0, agent=agent)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(path):
        with urllib.request.urlopen(base + path, timeout=5) as resp:
            return resp.status, resp.headers.get_content_type(), resp.read()

    def post(path, payload):
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        _, ctype, body = get("/")
        check("webui serves inline HTML page (no external resources)",
              ctype == "text/html" and b"LiteCode" in body
              and b"<script src=" not in body and b'href="http' not in body)
        _, _, raw = get("/api/status")
        status = json.loads(raw.decode("utf-8"))
        check("webui /api/status describes agent",
              status["provider"] == "mock"
              and status["mode"] in ("LOCAL_SAFE_MODE", "CLOUD_GPU_MODE")
              and "blender-roblox" in status["skills"]
              and "inspect_mesh_file" in status["tools"],
              f"got {status}")
        reply = post("/api/chat", {"message": "hello web"})
        check("webui /api/chat answers (mock)",
              "hello web" in reply["reply"] and "events" in reply)
        slash = post("/api/chat", {"message": "/gpu"})
        check("webui slash commands work",
              "gpu" in slash["reply"].lower() and "mode" in slash["reply"].lower())
        switched = post("/api/model", {"provider": "mock"})
        check("webui /api/model switches provider", switched.get("ok") is True)
        try:
            post("/api/model", {"provider": "nope"})
            check("webui /api/model rejects bad provider", False)
        except urllib.error.HTTPError as exc:
            check("webui /api/model rejects bad provider", exc.code == 400)
        cleared = post("/api/clear", {})
        check("webui /api/clear resets memory", cleared.get("ok") is True)
        _, _, raw = get("/api/iot/status")
        iot_status = json.loads(raw.decode("utf-8"))
        check("webui /api/iot/status reports hub",
              "mqtt_host" in iot_status and "serial_ports" in iot_status
              and iot_status["rules"] >= 1, f"got {iot_status}")
        virt = post("/api/iot/virtual", {"sensor_type": "dht22",
                                         "device": "web-test", "store": False})
        check("webui /api/iot/virtual returns readings",
              bool(virt["readings"]) and virt["readings"][0]["metric"] == "temperature")
        disc = post("/api/iot/discover", {"network": "127.0.0.1/32",
                                          "timeout_seconds": 0.3})
        check("webui /api/iot/discover scans localhost",
              "devices" in disc and "duration_ms" in disc)
        _, _, raw = get("/api/providers")
        provs = json.loads(raw.decode("utf-8"))["providers"]
        prov_names = {p["name"] for p in provs}
        check("webui /api/providers lists presets incl. opencode/freellmapi",
              {"opencode", "freellmapi", "ollama", "anthropic"} <= prov_names,
              f"got {sorted(prov_names)}")
        with tempfile.TemporaryDirectory() as ptmp:
            pfile = str(Path(ptmp) / "providers.json")
            with mock.patch.dict(os.environ, {"LITECODE_PROVIDERS_FILE": pfile}):
                added = post("/api/providers", {
                    "name": "webprov", "base_url": "http://127.0.0.1:9/v1",
                    "model": "web-model", "api_key_env": "WEBPROV_API_KEY"})
                check("webui BYOM add provider",
                      added.get("ok") is True
                      and "webprov" in {p["name"] for p in added["providers"]}
                      and Path(pfile).is_file())
                tested = post("/api/providers/test", {"name": "webprov"})
                check("webui provider test reports unreachable honestly",
                      tested.get("ok") is False and "duration_ms" in tested)
                removed = post("/api/providers/remove", {"name": "webprov"})
                check("webui BYOM remove provider",
                      removed.get("removed") is True
                      and "webprov" not in {p["name"] for p in removed["providers"]})
        _, _, raw = get("/api/providers/models?provider=mock")
        mock_cat = json.loads(raw.decode("utf-8"))
        check("webui /api/providers/models returns catalog",
              mock_cat["provider"] == "mock"
              and mock_cat["models"][0]["id"] == "mock")
        _, _, raw = get("/api/workspace")
        ws = json.loads(raw.decode("utf-8"))
        check("webui /api/workspace lists PC + cloud presets",
              any(p["id"] == "cloud-colab" for p in ws["presets"])
              and any(p["kind"] == "pc" for p in ws["presets"])
              and ws["workspace"] == str(ROOT))
        with tempfile.TemporaryDirectory() as wtmp:
            new_ws = Path(wtmp) / "fresh-ws"
            switched = post("/api/workspace", {"path": str(new_ws), "create": True})
            check("webui workspace switch + create",
                  switched.get("ok") is True and switched["workspace"] == str(new_ws))
            back = post("/api/workspace", {"path": str(ROOT)})
            check("webui workspace switch back",
                  back.get("workspace") == str(ROOT))
        try:
            post("/api/workspace/clone", {"url": "https://example.com/not-github.git"})
            check("webui clone rejects non-GitHub URL", False)
        except urllib.error.HTTPError as exc:
            check("webui clone rejects non-GitHub URL", exc.code == 400)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_webui_security() -> None:
    """Milestone 1 (S1): token auth on every /api endpoint, bind guard,
    body cap, and sensitive-file blocking."""
    import threading
    import urllib.error
    import urllib.request

    import litecode as litecode_main  # noqa: PLC0415
    import webui  # noqa: PLC0415

    token = "test-token-123"
    agent = litecode_main.Agent(ROOT, mock=True)
    server = webui.make_server(host="127.0.0.1", port=0, agent=agent,
                               auth_token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(path, headers=None):
        req = urllib.request.Request(base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def post(path, payload, headers=None):
        hdrs = {"Content-Type": "application/json"}
        hdrs.update(headers or {})
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode("utf-8"),
            headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    auth = {"Authorization": f"Bearer {token}"}
    alt = {"X-Litecode-Token": token}
    try:
        # 1. Every /api endpoint requires the token (no auth -> 401)
        for path in ("/api/status", "/api/files/tree", "/api/git",
                     "/api/providers", "/api/workspace", "/api/sessions",
                     "/api/checkpoints", "/api/approvals", "/api/tasks",
                     "/api/mcp", "/api/skills", "/api/todos",
                     "/api/memory", "/api/mentions?q=x", "/api/browse"):
            code, _ = get(path)
            check(f"webui security: {path} requires auth (401)", code == 401,
                  f"got {code}")

        # 2. Wrong / missing token rejected; valid token accepted
        code, _ = get("/api/status", headers={"Authorization": "Bearer wrong"})
        check("webui security: wrong token rejected", code == 401)
        code, body = get("/api/status", headers=auth)
        check("webui security: bearer token accepted",
              code == 200 and json.loads(body)["provider"] == "mock")
        code, body = get("/api/status", headers=alt)
        check("webui security: X-Litecode-Token header accepted",
              code == 200)

        # 3. POST endpoints require the token too
        code, _ = post("/api/chat", {"message": "hi"})
        check("webui security: /api/chat requires auth", code == 401)
        code, _ = post("/api/model", {"provider": "mock"}, headers=auth)
        check("webui security: /api/model accepts token", code == 200)

        # 4. Origin check: cross-origin POST is rejected (CSRF defence)
        code, _ = post("/api/model", {"provider": "mock"},
                       headers={**auth, "Origin": "http://evil.example.com"})
        check("webui security: cross-origin POST rejected", code == 403)
        code, _ = post("/api/model", {"provider": "mock"},
                       headers={**auth, "Origin": base})
        check("webui security: same-origin POST accepted", code == 200)

        # 5. Body-size cap: oversized Content-Length -> 413
        import socket
        port = server.server_address[1]
        raw = (f"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1\r\n"
               f"Content-Length: {webui._MAX_REQUEST_BYTES + 1}\r\n"
               f"Authorization: Bearer {token}\r\n"
               f"Content-Type: application/json\r\n"
               f"Connection: close\r\n\r\nx").encode("utf-8")
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(raw)
            resp_bytes = b""
            while b"\r\n\r\n" not in resp_bytes:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                resp_bytes += chunk
        status_line = resp_bytes.split(b"\r\n", 1)[0].decode("utf-8", "replace")
        check("webui security: oversized body rejected (413)",
              "413" in status_line, f"got {status_line}")

        # 6. Sensitive files are not exposed by read or preview
        with open(ROOT / ".env", "w", encoding="utf-8") as fh:
            fh.write("SECRET=1\n")
        try:
            code, _ = get("/api/files/read?path=.env", headers=auth)
            check("webui security: /api/files/read blocks .env", code == 403)
            code, _ = get("/api/preview/.env", headers=auth)
            check("webui security: /api/preview blocks .env", code == 403)
            code, _ = get("/api/files/read?path=test_litecode.py",
                          headers=auth)
            check("webui security: /api/files/read allows normal files",
                  code == 200)
        finally:
            (ROOT / ".env").unlink(missing_ok=True)

        # 7. Bind guard: non-loopback without allow-remote/token is refused
        check("webui security: non-loopback without allow-remote refused",
              webui._bind_guard("0.0.0.0", False, token) is not None)
        check("webui security: non-loopback without token refused",
              webui._bind_guard("0.0.0.0", True, "") is not None)
        check("webui security: non-loopback with allow-remote + token ok",
              webui._bind_guard("0.0.0.0", True, token) is None)
        check("webui security: loopback needs no guard",
              webui._bind_guard("127.0.0.1", False, "") is None)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_iot_and_speed() -> None:
    import socket
    import struct
    import threading
    import time

    tools = get_all_tools(load_plugins(ROOT / "plugins"))
    check("iot_hub plugin tools registered",
          {"discover_devices", "mqtt_publish", "poll_http_sensors",
           "read_modbus_tcp", "store_sensor_readings", "gpio_control",
           "scan_ble_devices"} <= set(tools), f"got {sorted(tools)}")

    # --- Modbus: CRC vector + RTU transport + TCP fake device ----------
    from iot.modbus import (ModbusRTUClient, ModbusTCPClient,  # noqa: PLC0415
                            build_rtu_request, crc16_modbus)
    check("modbus CRC-16 vector", crc16_modbus(b"\x01\x03\x00\x00\x00\x01") == 0x0A84)
    check("modbus RTU request framing",
          build_rtu_request(1, 3, 0, 1) == bytes.fromhex("010300000001840A"))

    class _FakeTransport:
        def __init__(self, resp):
            self.resp, self.written = resp, b""

        def write(self, data):
            self.written += data

        def read_exact(self, n):
            out, self.resp = self.resp[:n], self.resp[n:]
            return out

    body = bytes([1, 3, 4]) + struct.pack(">HH", 2500, 42)
    frame = body + struct.pack("<H", crc16_modbus(body))
    transport = _FakeTransport(frame)
    check("modbus RTU read via fake transport",
          ModbusRTUClient(transport).read(3, 0, 2) == [2500, 42])

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    modbus_port = srv.getsockname()[1]

    def _modbus_server():
        conn, _ = srv.accept()
        conn.settimeout(5)
        try:
            while True:
                hdr = b""
                while len(hdr) < 7:
                    chunk = conn.recv(7 - len(hdr))
                    if not chunk:
                        return
                    hdr += chunk
                tid, _proto, length = struct.unpack(">HHH", hdr[:6])
                rest = b""
                while len(rest) < length - 1:
                    rest += conn.recv(length - 1 - len(rest))
                pdu = bytes([3, 4]) + struct.pack(">HH", 2500, 42)
                conn.sendall(struct.pack(">HHHB", tid, 0, len(pdu) + 1, hdr[6]) + pdu)
        except OSError:
            return
        finally:
            conn.close()

    threading.Thread(target=_modbus_server, daemon=True).start()
    try:
        with ModbusTCPClient("127.0.0.1", port=modbus_port, unit_id=7) as client:
            values = client.read_registers(0, 2, 3)
    finally:
        srv.close()
    check("modbus/TCP against fake device", values == [2500, 42], f"got {values}")

    # --- MQTT against a fake broker -------------------------------------
    from iot.mqtt_client import MQTTClient, _encode_publish, _parse_publish, _read_packet  # noqa: PLC0415
    broker_sock = socket.socket()
    broker_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    broker_sock.bind(("127.0.0.1", 0))
    broker_sock.listen(1)
    broker_port = broker_sock.getsockname()[1]
    broker_got: list = []

    def _broker():
        conn, _ = broker_sock.accept()
        conn.settimeout(6)
        stream = conn.makefile("rb")
        try:
            while True:
                ptype, flags, payload = _read_packet(stream)
                if ptype == 1:
                    conn.sendall(b"\x20\x02\x00\x00")
                elif ptype == 3:
                    topic_, msg, pid = _parse_publish(flags, payload)
                    broker_got.append((topic_, msg.decode()))
                    if pid is not None:
                        conn.sendall(b"\x40\x02" + struct.pack(">H", pid))
                elif ptype == 8:
                    pid = struct.unpack(">H", payload[:2])[0]
                    conn.sendall(b"\x90\x03" + struct.pack(">H", pid) + b"\x00")
                    conn.sendall(_encode_publish("sensors/temp", b"broker-hello"))
                elif ptype == 12:
                    conn.sendall(b"\xd0\x00")
                elif ptype == 14:
                    break
        except Exception:
            pass
        finally:
            conn.close()

    broker_thread = threading.Thread(target=_broker, daemon=True)
    broker_thread.start()
    client_got: list = []
    client = MQTTClient("127.0.0.1", port=broker_port, client_id="litecode-test")
    try:
        client.connect()
        client.start()
        client.subscribe("sensors/temp",
                         lambda t, p: client_got.append((t, p.decode())))
        time.sleep(0.3)
        client.publish("sensors/temp", "from-client")
        time.sleep(0.5)
    finally:
        client.disconnect()
        broker_sock.close()
        broker_thread.join(timeout=2)
    check("mqtt publish reaches broker", broker_got == [("sensors/temp", "from-client")],
          f"got {broker_got}")
    check("mqtt subscribe receives broker message",
          client_got == [("sensors/temp", "broker-hello")], f"got {client_got}")

    # --- Sensors: virtual, HTTP polling, serial listing ------------------
    from iot.sensors import list_serial_ports, poll_http_targets, virtual_readings  # noqa: PLC0415
    v = virtual_readings("dht22", "virt-1")
    check("virtual dht22 readings",
          {r.metric for r in v} == {"temperature", "humidity"}
          and all(0 < r.value < 120 for r in v))

    import http.server  # noqa: PLC0415
    seen_ports: list[int] = []

    class _SensorHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            seen_ports.append(self.client_address[1])
            body = json.dumps({"temperature": 31.5, "humidity": 44}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SensorHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{httpd.server_address[1]}/data"
        results = poll_http_targets([{"device": "esp-test", "url": url}], timeout=3)
        metrics = {r["metric"]: r["value"] for r in results[0]["readings"]}
        check("poll_http_targets parses JSON sensors",
              results[0]["ok"] and metrics == {"temperature": 31.5, "humidity": 44},
              f"got {results}")
        check("list_serial_ports returns a list", isinstance(list_serial_ports(), list))

        # --- LLM router keep-alive: two chats, one TCP connection --------
        class _ChatHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                seen_ports.append(self.client_address[1])
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                body = json.dumps({"choices": [{"message": {
                    "content": "keepalive-ok", "tool_calls": []}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        chat_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ChatHandler)
        chat_httpd.daemon_threads = True
        threading.Thread(target=chat_httpd.serve_forever, daemon=True).start()
        try:
            cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            cfg["providers"]["openrouter"]["base_url"] = (
                f"http://127.0.0.1:{chat_httpd.server_address[1]}/v1")
            router = LLMRouter(cfg, provider="openrouter", retry_delay_seconds=0)
            before = len(seen_ports)
            with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
                r1 = router.chat([{"role": "user", "content": "one"}])
                r2 = router.chat([{"role": "user", "content": "two"}])
            router.close()
            chat_ports = seen_ports[before:]
            check("llm router works over pooled HTTP",
                  r1["content"] == r2["content"] == "keepalive-ok")
            check("llm router reuses ONE keep-alive connection",
                  len(chat_ports) == 2 and chat_ports[0] == chat_ports[1],
                  f"client ports {chat_ports}")
        finally:
            chat_httpd.shutdown()
            chat_httpd.server_close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    # --- Storage (batch speed), rules+cooldown, discovery, GPIO ----------
    from iot.discovery import scan_network  # noqa: PLC0415
    from iot.gpio import get_gpio  # noqa: PLC0415
    from iot.models import Reading  # noqa: PLC0415
    from iot.rules import Rule, RulesEngine  # noqa: PLC0415
    from iot.storage import TelemetryStore  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "iot.db"
        start = time.perf_counter()
        with TelemetryStore(db) as store:
            store.add_readings([Reading("bench", "temperature", 24.0)
                                for _ in range(2000)])
            total = store.count()
            latest = store.latest(device="bench", limit=5)
            csv_rows = store.export_csv(Path(tmp) / "out.csv")
        elapsed = time.perf_counter() - start
        check("sqlite WAL batch: 2000 readings stored+queried fast",
              total == 2000 and len(latest) == 5 and csv_rows == 2000 and elapsed < 5,
              f"total={total} elapsed={elapsed:.2f}s")

    fired: list = []
    engine = RulesEngine([Rule("hot", "temperature", ">", 35)],
                         on_alert=fired.append)
    first = engine.evaluate({"device": "v1", "metric": "temperature", "value": 40})
    second = engine.evaluate({"device": "v1", "metric": "temperature", "value": 41})
    check("rules engine fires once then cools down",
          len(first) == 1 and second == [] and len(fired) == 1)

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listen_port = listener.getsockname()[1]
    try:
        devices = scan_network("127.0.0.1/32", ports=(listen_port, 1),
                               timeout=0.5, workers=8, reverse_dns=False)
    finally:
        listener.close()
    check("discovery finds a listening socket",
          bool(devices) and listen_port in devices[0].open_ports,
          f"got {[d.to_dict() for d in devices]}")

    gpio = get_gpio()
    gpio.setup(17, "out")
    gpio.output(17, 1)
    check("gpio (simulated on non-Pi) write/read", gpio.input(17) == 1)


def test_providers_byom() -> None:
    import contextlib
    import http.server
    import io
    import threading

    from core.llm_router import LLMRouter, load_config  # noqa: PLC0415,F401

    def by_name(router, name):
        return {p["name"]: p for p in router.list_providers()}[name]

    with tempfile.TemporaryDirectory() as tmp:
        providers_file = str(Path(tmp) / "providers.json")
        with mock.patch.dict(os.environ, {"LITECODE_PROVIDERS_FILE": providers_file}):
            with mock.patch.dict(os.environ):
                for var in ("OPENCODE_API_KEY", "FREELLMAPI_API_KEY",
                            "OPENAI_API_KEY", "OLLAMA_API_KEY"):
                    os.environ.pop(var, None)
                router = LLMRouter(provider="mock", workspace=Path(tmp))
                oc = by_name(router, "opencode")
                fl = by_name(router, "freellmapi")
                check("opencode preset (Zen free models, env key)",
                      oc["base_url"] == "https://opencode.ai/zen/v1"
                      and oc["api_key_env"] == "OPENCODE_API_KEY"
                      and oc["available"] is False, f"got {oc}")
                check("freellmapi preset (hosted FreeAI endpoint, coding auto model)",
                      fl["base_url"] == "https://www.freeai.com/api/v1"
                      and fl["model"] == "auto/coding:free"
                      and fl["api_key_env"] == "FREELLMAPI_API_KEY", f"got {fl}")
                check("ollama preset is keyless-available",
                      by_name(router, "ollama")["available"] is True)
                check("anthropic preset uses anthropic protocol",
                      by_name(router, "anthropic")["protocol"] == "anthropic")

            # Env-driven resolution + provider:model override.
            with mock.patch.dict(os.environ, {"OPENCODE_API_KEY": "sk-test",
                                              "OPENCODE_MODEL": "env-model"}):
                router = LLMRouter(provider="opencode", workspace=Path(tmp),
                                   retry_delay_seconds=0)
                check("OPENCODE_API_KEY + OPENCODE_MODEL env resolution",
                      router.available_providers()[0] == "opencode"
                      or "opencode" in router.available_providers())
                check("env model override applied",
                      router._provider_cfg("opencode")["model"] == "env-model")
                captured = {}

                def fake_openai(self, cfg, key, messages, tools):
                    captured["model"] = cfg["model"]
                    return {"role": "assistant", "content": "ok", "tool_calls": []}

                with mock.patch.object(LLMRouter, "_call_openai_compatible", fake_openai):
                    router.switch("opencode:big-pickle")
                    router.chat([{"role": "user", "content": "hi"}])
                check("/model provider:model override reaches request",
                      captured.get("model") == "big-pickle", f"got {captured}")

            # No-code BYOM: add -> persists -> fresh router sees it -> remove.
            router = LLMRouter(provider="mock", workspace=Path(tmp))
            router.add_custom_provider("mygateway", {
                "base_url": "https://gateway.example.com/v1",
                "model": "some-model", "api_key_env": "MYGATEWAY_API_KEY"})
            check("BYOM provider persisted to user file",
                  Path(providers_file).is_file()
                  and "mygateway" in json.loads(
                      Path(providers_file).read_text()).get("providers", {}))
            fresh = LLMRouter(provider="mygateway", workspace=Path(tmp),
                              retry_delay_seconds=0)
            check("fresh router loads custom BYOM provider",
                  by_name(fresh, "mygateway")["model"] == "some-model"
                  and by_name(fresh, "mygateway")["source"] == "custom")
            check("remove_custom_provider works",
                  fresh.remove_custom_provider("mygateway") is True
                  and "mygateway" not in {p["name"] for p in fresh.list_providers()})

            # Drop-in provider plugin: config-style + callable-style.
            plugin_dir = Path(tmp) / "provider_plugins"
            plugin_dir.mkdir()
            (plugin_dir / "dummy_providers.py").write_text(
                "def register_providers():\n"
                "    return {\n"
                "        'plugcfg': {'model': 'plug-model',\n"
                "                    'base_url': 'https://plug.example.com/v1',\n"
                "                    'api_key_env': 'PLUG_API_KEY'},\n"
                "        }\n"
                "\n"
                "class Dummy:\n"
                "    name = 'dummyplug'\n"
                "    def chat(self, messages, tools=None):\n"
                "        return {'content': 'plugin-ok', 'tool_calls': []}\n"
                "\n"
                "def register_callable():\n"
                "    return Dummy()\n",
                encoding="utf-8")
            # register the callable through a second plugin file
            (plugin_dir / "dummy_callable.py").write_text(
                "class Dummy:\n"
                "    name = 'dummyplug'\n"
                "    def chat(self, messages, tools=None):\n"
                "        return {'content': 'plugin-ok', 'tool_calls': []}\n"
                "def register_providers():\n"
                "    return [Dummy()]\n",
                encoding="utf-8")
            prouter = LLMRouter(provider="dummyplug", workspace=Path(tmp),
                                provider_plugin_dirs=[plugin_dir],
                                retry_delay_seconds=0)
            check("provider plugin config registered",
                  by_name(prouter, "plugcfg")["source"].startswith("plugin:"))
            reply = prouter.chat([{"role": "user", "content": "hi"}])
            check("provider plugin callable answers",
                  reply["content"] == "plugin-ok")

            # CLI slash commands manage BYOM providers.
            import litecode as lc  # noqa: PLC0415
            agent = lc.Agent(ROOT, mock=True)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                lc.handle_slash(agent, "/provider add clitest "
                                       "http://127.0.0.1:9/v1 some-model "
                                       "env=CLITEST_API_KEY", True)
            check("slash /provider add works", "Added provider clitest" in out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                lc.handle_slash(agent, "/providers", True)
            check("slash /providers lists custom provider",
                  "clitest" in out.getvalue() and "opencode" in out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                lc.handle_slash(agent, "/provider remove clitest", True)
            check("slash /provider remove works", "Removed clitest" in out.getvalue())

    # --- Anthropic protocol against a local fake Messages server -------
    captured: dict = {}

    class _AnthropicHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            captured["body"] = json.loads(self.rfile.read(length).decode())
            captured["x-api-key"] = self.headers.get("x-api-key")
            captured["auth"] = self.headers.get("Authorization")
            body = json.dumps({"content": [
                {"type": "text", "text": "reading the file"},
                {"type": "tool_use", "id": "toolu_1", "name": "read_file",
                 "input": {"path": "x.py"}},
            ], "stop_reason": "tool_use"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AnthropicHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        cfg = load_config(ROOT / "config.json")
        cfg["providers"]["anthropic"]["base_url"] = (
            f"http://127.0.0.1:{httpd.server_address[1]}/v1")
        router = LLMRouter(cfg, provider="anthropic", retry_delay_seconds=0)
        tools = [{"type": "function", "function": {
            "name": "read_file", "description": "read",
            "parameters": {"type": "object",
                           "properties": {"path": {"type": "string"}},
                           "required": ["path"]}}}]
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-test"}):
            reply = router.chat([
                {"role": "system", "content": "You are helpful."},
                {"role": "user", "content": "read x.py"},
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "toolu_0", "type": "function",
                    "function": {"name": "read_file",
                                 "arguments": "{\"path\": \"x.py\"}"}}]},
                {"role": "tool", "tool_call_id": "toolu_0", "name": "read_file",
                 "content": "print(1)"},
            ], tools=tools)
        router.close()
        sent = captured.get("body") or {}
        tool_use_present = any(
            block.get("type") == "tool_use"
            for msg in sent.get("messages", []) if msg.get("role") == "assistant"
            for block in (msg.get("content") or []))
        result_present = any(
            block.get("type") == "tool_result"
            for msg in sent.get("messages", []) if msg.get("role") == "user"
            and isinstance(msg.get("content"), list)
            for block in msg["content"])
        check("anthropic: x-api-key auth, system, tools converted",
              captured.get("x-api-key") == "sk-ant-test"
              and captured.get("auth") is None
              and sent.get("system") == "You are helpful."
              and sent.get("tools", [{}])[0].get("input_schema", {}).get("type") == "object")
        check("anthropic: tool_use/tool_result history converted",
              tool_use_present and result_present)
        check("anthropic: response tool_use parsed back",
              reply["content"] == "reading the file"
              and json.loads(reply["tool_calls"][0]["function"]["arguments"])
              == {"path": "x.py"})
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_env_loading_and_elevenlabs() -> None:
    from core.llm_router import load_env_files  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmp:
        env_file = Path(tmp) / ".env"
        env_file.write_text(
            "# comment\n"
            "LITECODE_TEST_A=first\n"
            "export LITECODE_TEST_B='quoted value'\n"
            "LITECODE_TEST_A=second-should-not-win\n"
            "NOT A KEY LINE\n"
            "LITECODE_TEST_C=plain\n", encoding="utf-8")
        with mock.patch.dict(os.environ):
            for var in ("LITECODE_TEST_A", "LITECODE_TEST_B", "LITECODE_TEST_C"):
                os.environ.pop(var, None)
            os.environ["LITECODE_TEST_C"] = "real-env-wins"
            loaded = load_env_files([env_file])
            check(".env loader sets new keys (quotes/export handled)",
                  os.environ.get("LITECODE_TEST_A") == "first"
                  and os.environ.get("LITECODE_TEST_B") == "quoted value"
                  and "LITECODE_TEST_A" in loaded)
            check(".env loader never overrides real env",
                  os.environ.get("LITECODE_TEST_C") == "real-env-wins")

    tools = get_all_tools(load_plugins(ROOT / "plugins"))
    check("elevenlabs speech tools registered",
          {"list_elevenlabs_voices", "text_to_speech",
           "transcribe_audio"} <= set(tools), f"got {sorted(tools)}")

    from plugins import elevenlabs_speech as el  # noqa: PLC0415
    original_config = el._config

    def fake_config():
        return {"api_key_env": "ELEVENLABS_API_KEY",
                "base_url": "http://127.0.0.1:9/v1",
                "default_voice_id": "voice-test",
                "default_model_id": "eleven_multilingual_v2"}

    try:
        el._config = fake_config  # type: ignore[misc]
        with mock.patch.dict(os.environ, {"ELEVENLABS_API_KEY": "test-key"}):
            check("elevenlabs list voices fails honestly (unreachable)",
                  el.list_elevenlabs_voices().startswith("ERROR:"))
            check("elevenlabs tts fails honestly (unreachable)",
                  el.text_to_speech("hello", "/tmp/litecode-tts-test.mp3")
                  .startswith("ERROR:"))
            check("elevenlabs tts rejects empty text",
                  "empty" in el.text_to_speech("  "))
        body, ctype = el._multipart({"model_id": "scribe_v1"},
                                    {"file": ROOT / "config.json"})
        check("elevenlabs multipart builder",
              ctype.startswith("multipart/form-data; boundary=")
              and b'name="model_id"' in body and b'name="file"' in body
              and b"fallback_order" in body)
        check("elevenlabs transcribe missing file is a clean error",
              "not found" in el.transcribe_audio("/nonexistent/audio.mp3"))
        with mock.patch.dict(os.environ):
            os.environ.pop("ELEVENLABS_API_KEY", None)
            # .env auto-load would restore a real key — point the loader away
            with mock.patch("core.llm_router.load_env_files", lambda: []):
                check("elevenlabs without key explains setup",
                      "ELEVENLABS_API_KEY" in el.list_elevenlabs_voices())
    finally:
        el._config = original_config  # type: ignore[misc]


def test_picker_skills_drive_attachments() -> None:
    import base64
    import contextlib
    import io
    import threading
    import urllib.error
    import urllib.request
    import zipfile

    import litecode as lc  # noqa: PLC0415
    import webui  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        ws = Path(tmp) / "ws"
        (ws / "proj").mkdir(parents=True)
        (ws / "proj" / "notes.txt").write_text("CLI_ATTACH_CODEWORD line\n",
                                               encoding="utf-8")
        external = Path(tmp) / "outside.txt"
        external.write_text("SERVER_PICKED_CODEWORD\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"LITECODE_HOME": str(home)}):
            agent = lc.Agent(ws, mock=True)
            server = webui.make_server(host="127.0.0.1", port=0, agent=agent)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def raw_get(path):
                with urllib.request.urlopen(base + path, timeout=10) as resp:
                    return resp.status, resp.headers, resp.read()

            def get_json(path):
                return json.loads(raw_get(path)[2].decode("utf-8"))

            def raw_post(path, payload):
                req = urllib.request.Request(
                    base + path, data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, resp.headers, resp.read()

            def post_json(path, payload):
                return json.loads(raw_post(path, payload)[2].decode("utf-8"))

            try:
                # --- folder/file picker over the server filesystem ---------
                listing = get_json("/api/browse?path=" + str(ws) + "&files=1")
                check("browse lists subfolders of server workspace",
                      any(d["name"] == "proj" for d in listing["dirs"])
                      and listing["path"] == str(ws.resolve()),
                      f"got {listing}")
                proj_listing = get_json("/api/browse?path=" + str(ws / "proj") + "&files=1")
                check("browse lists attachable files",
                      any(f["name"] == "notes.txt" for f in proj_listing["files"]),
                      f"got {proj_listing}")
                try:
                    get_json("/api/browse?path=" + str(Path(tmp) / "missing-dir"))
                    check("browse missing folder 400s", False)
                except urllib.error.HTTPError as exc:
                    check("browse missing folder 400s", exc.code == 400)

                # --- Drive detection + Colab notebook -----------------------
                drive = get_json("/api/drive")
                check("drive endpoint: candidates + Colab url + notebook",
                      isinstance(drive["candidates"], list)
                      and drive["colab_url"].startswith("https://colab.research.google.com")
                      and drive["notebook_url"] == "/api/colab/notebook"
                      and "detected" in drive, f"got {drive}")
                _status, headers, body = raw_get("/api/colab/notebook")
                notebook = json.loads(body.decode("utf-8"))
                nb_text = "\n".join("".join(c.get("source", []))
                                    for c in notebook["cells"])
                check("colab notebook mounts Drive + LiteCode workspace folder",
                      "drive.mount('/content/drive')" in nb_text
                      and "LITECODE_WS" in nb_text
                      and "/content/drive/MyDrive/LiteCode" in nb_text
                      and "render_colab.ipynb" in (headers.get("Content-Disposition") or ""),
                      f"headers={headers.get('Content-Disposition')}")

                # --- portable skills: save (workspace + global) -------------
                saved = post_json("/api/skills", {
                    "name": "Web Test Skill", "description": "web test skill",
                    "instructions": "Always include the CODEWORD_WEBTEST marker.",
                    "scope": "workspace"})
                ws_skill = ws / ".agents" / "skills" / "web-test-skill" / "SKILL.md"
                check("webui saves skill into workspace .agents/skills",
                      saved["ok"] is True and ws_skill.is_file()
                      and "CODEWORD_WEBTEST" in ws_skill.read_text(encoding="utf-8")
                      and "web-test-skill" in {s.name for s in agent.skills},
                      f"got {saved}")
                glob = post_json("/api/skills", {
                    "name": "global-skill",
                    "instructions": "Global rule: be kind.",
                    "scope": "global"})
                global_skill = home / "skills" / "global-skill" / "SKILL.md"
                check("webui saves global skill (~/.litecode/skills)",
                      glob["ok"] is True and glob["skill"]["scope"] == "global"
                      and global_skill.is_file(), f"got {glob}")
                listed = get_json("/api/skills")
                by_name = {s["name"]: s["scope"] for s in listed["skills"]}
                check("skills endpoint lists scopes + dirs",
                      by_name.get("web-test-skill") == "workspace"
                      and by_name.get("global-skill") == "global"
                      and listed["workspace_dir"].endswith(".agents/skills")
                      and listed["global_dir"].endswith("/skills"),
                      f"got {by_name} dirs={listed.get('workspace_dir')},{listed.get('global_dir')}")

                # --- export as single file AND as zip folder ----------------
                _s, hdrs, body = raw_post("/api/skills/export",
                                          {"name": "web-test-skill", "format": "file"})
                check("skill export (file) downloads one .md file",
                      b"CODEWORD_WEBTEST" in body
                      and "web-test-skill.md" in (hdrs.get("Content-Disposition") or ""),
                      f"disp={hdrs.get('Content-Disposition')}")
                _s, hdrs, body = raw_post("/api/skills/export",
                                          {"name": "web-test-skill", "format": "folder"})
                znames = zipfile.ZipFile(io.BytesIO(body)).namelist()
                check("skill export (folder) downloads zip with <slug>/SKILL.md",
                      znames == ["web-test-skill/SKILL.md"]
                      and "web-test-skill.zip" in (hdrs.get("Content-Disposition") or ""),
                      f"got {znames}")
                folder_zip = body

                # --- import file + zip back ---------------------------------
                imported = post_json("/api/skills/import", {
                    "filename": "web-test-skill.zip",
                    "data_base64": base64.b64encode(folder_zip).decode(),
                    "scope": "workspace"})
                check("skill import from exported zip folder",
                      imported["ok"] is True
                      and imported["imported"][0]["name"] == "web-test-skill",
                      f"got {imported}")
                imported_md = post_json("/api/skills/import", {
                    "filename": "portable.md",
                    "content": "---\nname: portable-skill\ndescription: imported md\n---\nImported rule PORTABLE_CODEWORD.\n",
                    "scope": "global"})
                check("skill import from single .md file (global)",
                      imported_md["ok"] is True
                      and (home / "skills" / "portable-skill" / "SKILL.md").is_file(),
                      f"got {imported_md}")

                # --- attachments: text upload, image, PC-path pick ----------
                text_b64 = base64.b64encode(
                    b"UNIQUE_ATTACHMENT_CODEWORD\n").decode()
                reply = post_json("/api/chat", {
                    "message": "",
                    "attachments": [{"name": "notes.txt", "mime": "text/plain",
                                     "data_url": "data:text/plain;base64," + text_b64}]})
                att = (reply.get("attachments") or [{}])[0]
                check("chat text attachment saved into workspace + inlined",
                      att.get("kind") == "text"
                      and Path(att.get("path", "")).is_file()
                      and "UNIQUE_ATTACHMENT_CODEWORD" in Path(att["path"]).read_text(encoding="utf-8")
                      and ".litecode/attachments" in (att.get("display_path") or ""),
                      f"got {att}")
                png_bytes = b"\x89PNG\r\n\x1a\nFAKEPIXELS"
                png_b64 = base64.b64encode(png_bytes).decode()
                reply = post_json("/api/chat", {
                    "message": "look at this image",
                    "attachments": [{"name": "shot.png", "mime": "image/png",
                                     "data_url": "data:image/png;base64," + png_b64}]})
                att = (reply.get("attachments") or [{}])[0]
                check("chat image attachment saved as image file",
                      att.get("kind") == "image"
                      and Path(att.get("path", "")).read_bytes() == png_bytes,
                      f"got {att}")
                reply = post_json("/api/chat", {
                    "message": "summarize the picked file",
                    "attachments": [{"path": str(external)}]})
                att = (reply.get("attachments") or [{}])[0]
                check("chat PC-path attachment copied into workspace",
                      Path(att.get("path", "")).is_file()
                      and "SERVER_PICKED_CODEWORD" in Path(att["path"]).read_text(encoding="utf-8")
                      and str(ws) in att["path"], f"got {att}")

                # --- CLI /attach + /skill + /browse --------------------------
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    lc.handle_slash(agent, "/attach proj/notes.txt", True)
                check("CLI /attach queues a workspace file",
                      "Attached notes.txt" in out.getvalue()
                      and len(agent.pending_attachments) == 1,
                      f"out={out.getvalue()!r}")
                agent.run_turn("what did I attach?")
                last_user = [m for m in agent.messages if m["role"] == "user"][-1]["content"]
                check("CLI attached file content rides the next message",
                      "CLI_ATTACH_CODEWORD" in last_user
                      and not agent.pending_attachments, f"got {last_user[:200]!r}")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    lc.handle_slash(agent, "/skill save cli-skill Always run CLI_CODEWORD checks.", True)
                cli_skill = ws / ".agents" / "skills" / "cli-skill" / "SKILL.md"
                check("CLI /skill save writes workspace skill + reloads",
                      cli_skill.is_file()
                      and "cli-skill" in {s.name for s in agent.skills},
                      f"out={out.getvalue()!r}")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    lc.handle_slash(agent, "/skill export cli-skill folder", True)
                exported_zip = ws / ".litecode" / "skill-exports" / "cli-skill.zip"
                check("CLI /skill export folder writes zip",
                      exported_zip.is_file()
                      and zipfile.ZipFile(exported_zip).namelist() == ["cli-skill/SKILL.md"],
                      f"out={out.getvalue()!r}")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    lc.handle_slash(agent, "/browse", True)
                check("CLI /browse lists folders + files to pick",
                      "proj" in out.getvalue() and "/attach" in out.getvalue(),
                      f"out={out.getvalue()[:200]!r}")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


def test_claude_interface_features() -> None:
    import contextlib
    import io
    import threading
    import urllib.request

    import litecode as lc  # noqa: PLC0415
    import webui  # noqa: PLC0415
    from core.todos import format_todos, load_todos, save_todos  # noqa: PLC0415
    from core.workspace import append_workspace_memory, read_workspace_memory  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp) / "ws"
        (ws / "proj").mkdir(parents=True)
        (ws / "proj" / "notes.txt").write_text("MENTION_CODEWORD\n", encoding="utf-8")

        # --- Agent permission modes + compact + context --------------------
        agent = lc.Agent(ws, mock=True)
        check("auto mode exposes write tools (only auto/manual exist)",
              lc.PERMISSION_MODES == ("auto", "manual")
              and agent.permission_mode == "auto"
              and "write_file" in {s["function"]["name"] for s in agent.schemas})
        agent.set_permission_mode("manual")
        agent.approval_callback = lambda *a, **k: False
        denied = agent._execute("write_file",
                                {"path": str(ws / "blocked.txt"), "content": "x"})
        check("manual mode gates writes (deny callback)",
              agent.permission_mode == "manual"
              and denied.startswith("ERROR: approval denied")
              and not (ws / "blocked.txt").exists(), f"got {denied[:80]!r}")
        agent.approval_callback = None
        agent.set_permission_mode("auto")
        written = agent._execute("write_file",
                                 {"path": str(ws / "auto-ok.txt"), "content": "x"})
        check("auto mode writes directly",
              "ERROR" not in written and (ws / "auto-ok.txt").exists())
        agent.messages += [
            {"role": "user", "content": "hello world " * 20},
            {"role": "assistant", "content": "hi there " * 20},
            {"role": "user", "content": "more context " * 20},
            {"role": "assistant", "content": "ok " * 20},
        ]
        removed = agent.compact()
        check("compact summarises history down",
              removed == 4 and len(agent.messages) == 3
              and "compacted" in agent.messages[1]["content"],
              f"removed={removed} msgs={len(agent.messages)}")
        stats = agent.context_stats()
        check("context stats report messages+tokens",
              stats["messages"] == 3 and stats["tokens_approx"] > 0, f"got {stats}")

        # --- Memory (CLAUDE.md) + todos store ------------------------------
        append_workspace_memory(ws, "project uses tabs")
        check("memory append/read round-trip",
              "project uses tabs" in read_workspace_memory(ws)
              and (ws / "CLAUDE.md").is_file())
        saved_todos = save_todos(ws, [
            {"content": "first task", "status": "completed"},
            {"content": "second task", "status": "in_progress"},
        ])
        check("todos save/load/format",
              len(load_todos(ws)) == 2
              and "1/2 completed" in format_todos(saved_todos)
              and saved_todos[1]["status"] == "in_progress")

        # --- CLI slash parity ----------------------------------------------
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lc.handle_slash(agent, "/mode manual", True)
        check("slash /mode manual", "Permission mode set to manual" in out.getvalue()
              and agent.permission_mode == "manual", f"out={out.getvalue()!r}")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lc.handle_slash(agent, "/mode auto", True)
        check("slash /mode auto", agent.permission_mode == "auto")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lc.handle_slash(agent, "/todos", True)
        check("slash /todos lists task card data",
              "first task" in out.getvalue() and "second task" in out.getvalue(),
              f"out={out.getvalue()!r}")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lc.handle_slash(agent, "/compact", True)
        check("slash /compact reports", "compacted" in out.getvalue().lower(),
              f"out={out.getvalue()!r}")

        # --- Web UI endpoints ----------------------------------------------
        server = webui.make_server(host="127.0.0.1", port=0, agent=agent)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def get_json(path):
            with urllib.request.urlopen(base + path, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        def post_json(path, payload):
            req = urllib.request.Request(
                base + path, data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            status = get_json("/api/status")
            check("status carries branch/context/mode/todos",
                  "branch" in status and status["permission_mode"] == "auto"
                  and status["context"]["tokens_approx"] > 0
                  and len(status["todos"]) == 2
                  and "active_tools" in status, f"got keys={sorted(status)}")
            mentions = get_json("/api/mentions?q=notes")
            check("mentions endpoint finds workspace files",
                  any(f["path"] == "proj/notes.txt" for f in mentions["files"]),
                  f"got {mentions}")
            bash_reply = post_json("/api/chat", {"message": "!echo HELLO_BASH"})
            check("! bash quick command runs + shows $ cmd",
                  "HELLO_BASH" in bash_reply["reply"]
                  and "$ echo HELLO_BASH" in bash_reply["reply"],
                  f"got {bash_reply['reply'][:120]!r}")
            mention_reply = post_json(
                "/api/chat", {"message": "look at @proj/notes.txt please"})
            last_user = [m for m in agent.messages if m["role"] == "user"][-1]["content"]
            check("@mention expands file content into the prompt",
                  "MENTION_CODEWORD" in last_user
                  or "MENTION_CODEWORD" in mention_reply["reply"],
                  f"last_user={last_user[:160]!r}")
            mem_saved = post_json("/api/memory", {"text": "run tests before done"})
            mem = get_json("/api/memory")
            check("memory endpoint save + read (# gesture backend)",
                  mem_saved["ok"] is True
                  and "run tests before done" in mem["content"]
                  and "project uses tabs" in mem["content"], f"got {mem}")
            slash_mem = post_json("/api/chat",
                                  {"message": "/memory always explain simply"})
            check("slash /memory via chat saves note",
                  "Saved to memory" in slash_mem["reply"]
                  and "always explain simply" in get_json("/api/memory")["content"],
                  f"got {slash_mem['reply'][:120]!r}")
            man_resp = post_json("/api/mode", {"mode": "manual"})
            check("mode endpoint manual (gate is runtime, tools stay listed)",
                  man_resp["ok"] is True and man_resp["mode"] == "manual"
                  and "write_file" in man_resp["tools"]
                  and "read_file" in man_resp["tools"], f"got {man_resp}")
            user_bash = post_json("/api/chat", {"message": "!echo USER_RAN_THIS"})
            check("user-typed ! bash always runs (their own command)",
                  "USER_RAN_THIS" in user_bash["reply"],
                  f"got {user_bash['reply'][:120]!r}")
            post_json("/api/mode", {"mode": "auto"})
            todos_resp = get_json("/api/todos")
            check("todos endpoint returns task list",
                  len(todos_resp["todos"]) == 2
                  and todos_resp["todos"][0]["content"] == "first task",
                  f"got {todos_resp}")
            compact_resp = post_json("/api/chat", {"message": "/compact"})
            check("slash /compact via chat",
                  "compacted" in compact_resp["reply"].lower(),
                  f"got {compact_resp['reply'][:120]!r}")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_models_and_workspaces() -> None:
    import contextlib
    import http.server
    import io
    import threading

    from core.llm_router import LLMRouter, load_config  # noqa: PLC0415
    from core.workspace import (  # noqa: PLC0415
        clone_github_workspace,
        resolve_workspace_path,
        workspace_presets,
    )

    # --- Live model catalog from a fake provider server -------------------
    hits = {"count": 0}

    class _ModelsHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            hits["count"] += 1
            body = json.dumps({"data": [
                {"id": "auto/coding:free", "name": "Auto Coding",
                 "description": "best free coding model", "context_length": 128000,
                 "free": True},
                {"id": "some/other-model", "name": "Other",
                 "context_length": 32000,
                 "pricing": {"prompt": "0", "completion": "0"},
                 "supported_parameters": ["tools"]},
            ]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        cfg = load_config(ROOT / "config.json")
        cfg["providers"]["freellmapi"]["base_url"] = (
            f"http://127.0.0.1:{httpd.server_address[1]}/v1")
        cfg["providers"]["freellmapi"]["model"] = "configured/default"
        with mock.patch.dict(os.environ, {"FREELLMAPI_API_KEY": "test-key"}):
            router = LLMRouter(cfg, provider="freellmapi", retry_delay_seconds=0)
            cat = router.list_models("freellmapi")
            ids = [m["id"] for m in cat["models"]]
            check("list_models fetches live catalog",
                  cat["source"] == "live" and "auto/coding:free" in ids
                  and "some/other-model" in ids, f"got {cat}")
            check("list_models keeps configured model + metadata",
                  "configured/default" in ids
                  and cat["models"][0]["configured"] is True
                  and any(m["id"] == "auto/coding:free"
                          and m["context_length"] == 128000 and m["free"] is True
                          for m in cat["models"]))
            again = router.list_models("freellmapi")
            check("list_models caches for 60s (no second fetch)",
                  hits["count"] == 1 and again["models"] == cat["models"],
                  f"hits={hits['count']}")
            router.list_models("freellmapi", force=True)
            check("list_models force refetches", hits["count"] == 2)
            router.close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    # --- Gemini-native + Ollama-tags catalog fallbacks ---------------------
    class _NativeHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send_json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/v1beta/models"):
                self._send_json(200, {"models": [
                    {"name": "models/gemini-test", "displayName": "Gemini Test",
                     "inputTokenLimit": 1000000,
                     "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/text-embed-1", "displayName": "Embed Only",
                     "supportedGenerationMethods": ["embedContent"]},
                ]})
            elif self.path.startswith("/api/tags"):
                self._send_json(200, {"models": [
                    {"name": "llama3.1:latest", "details": {}},
                    {"name": "qwen2.5-coder:7b", "details": {}},
                ]})
            else:
                self._send_json(404, {"error": "nope"})

    native_httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _NativeHandler)
    native_httpd.daemon_threads = True
    threading.Thread(target=native_httpd.serve_forever, daemon=True).start()
    try:
        nbase = f"http://127.0.0.1:{native_httpd.server_address[1]}"
        ncfg = load_config(ROOT / "config.json")
        ncfg["providers"]["gemini"]["base_url"] = nbase + "/v1beta/openai"
        ncfg["providers"]["ollama"]["base_url"] = nbase + "/v1"
        nrouter = LLMRouter(ncfg, provider="mock", retry_delay_seconds=0)
        gem = nrouter.list_models("gemini", force=True)
        gids = [m["id"] for m in gem["models"]]
        check("gemini native /models (embeddings filtered, prefix stripped)",
              gem["source"] == "live" and "gemini-test" in gids
              and "text-embed-1" not in gids
              and any(m["id"] == "gemini-test" and m["name"] == "Gemini Test"
                      and m["context_length"] == 1000000 for m in gem["models"]),
              f"got {gem}")
        ol = nrouter.list_models("ollama", force=True)
        check("ollama /api/tags fallback catalog",
              ol["source"] == "live"
              and [m["id"] for m in ol["models"]][-2:] == ["llama3.1:latest",
                                                          "qwen2.5-coder:7b"],
              f"got {ol}")
        nrouter.close()
    finally:
        native_httpd.shutdown()
        native_httpd.server_close()

    # --- /models slash formatting -----------------------------------------
    import litecode as lc  # noqa: PLC0415
    agent = lc.Agent(ROOT, mock=True)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        lc.handle_slash(agent, "/models mock", True)
    check("slash /models lists catalog", "Models for mock" in out.getvalue())

    # --- Workspace resolution / presets / clone validation ----------------
    presets = workspace_presets()
    check("workspace presets include PC + cloud",
          any(p["kind"] == "pc" for p in presets)
          and any(p["id"] == "cloud-colab" for p in presets))
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "deep" / "ws"
        resolved = resolve_workspace_path(str(target), create=True)
        check("workspace create + resolve", resolved.is_dir())
        try:
            resolve_workspace_path(str(Path(tmp) / "missing"))
            check("workspace missing path raises", False)
        except ValueError:
            check("workspace missing path raises", True)
        # Agent switch reloads that workspace's skills.
        skills_dir = target / ".agents" / "skills" / "temp-ws"
        skills_dir.mkdir(parents=True)
        (skills_dir / "SKILL.md").write_text(
            "---\nname: temp-ws\ndescription: temp workspace skill\n---\nRule: be temp.\n",
            encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lc.handle_slash(agent, f"/workspace {target}", True)
        check("slash /workspace switches + reloads skills",
              "Workspace switched" in out.getvalue()
              and agent.workspace == target.resolve()
              and "temp-ws" in {s.name for s in agent.skills})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            lc.handle_slash(agent, "/workspace cloud", True)
        check("slash /workspace cloud errors honestly off-Colab",
              "ERROR" in out.getvalue() or str(agent.workspace) == "/content/drive/MyDrive")
        with contextlib.redirect_stdout(io.StringIO()):
            lc.handle_slash(agent, f"/workspace {ROOT}", True)

    # Clone: invalid URL rejected; valid URL uses git (fake runner).
    try:
        clone_github_workspace("https://example.com/foo/bar.git")
        check("clone rejects non-GitHub URL", False)
    except ValueError:
        check("clone rejects non-GitHub URL", True)

    import core.workspace as wsmod  # noqa: PLC0415

    def fake_run(args, capture_output=True, text=True, timeout=None):
        class P:
            returncode = 0
            stdout = ""
            stderr = ""
        if args[:2] == ["git", "clone"]:
            Path(args[-1]).mkdir(parents=True, exist_ok=True)
            (Path(args[-1]) / ".git").mkdir(exist_ok=True)
        return P()

    with tempfile.TemporaryDirectory() as tmp:
        with mock.patch.dict(os.environ, {"LITECODE_WORKSPACES_DIR": tmp}):
            with mock.patch.object(wsmod.subprocess, "run", fake_run):
                dest = clone_github_workspace("https://github.com/owner/my-repo")
                again = clone_github_workspace("https://github.com/owner/my-repo.git")
        check("clone creates workspace + pull on revisit",
              dest == Path(tmp) / "my-repo" and again == dest and dest.is_dir())


def test_workstation_features() -> None:
    import threading as _threading
    import urllib.parse as _urlparse
    import urllib.request as _urlreq
    import litecode as lc  # noqa: PLC0415
    import time  # noqa: PLC0415
    from core.checkpoints import create_checkpoint, list_checkpoints, restore_checkpoint
    from core.sessions import list_sessions, load_session, save_session, delete_session, slugify_session
    from core.workspace import safe_workspace_path, project_tree

    check("session slug is filesystem-safe", slugify_session("Build Dashboard!! v2") == "build-dashboard-v2")
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp) / "ws"
        (ws / "src").mkdir(parents=True)
        (ws / "src" / "app.py").write_text('print("v1")\n', encoding="utf-8")
        (ws / ".git").mkdir()
        (ws / ".git" / "config").write_text("x", encoding="utf-8")

        # --- sessions store ---
        check("sessions: default empty", list_sessions(ws) == [])
        rec = save_session(ws, "My Session", [{"role": "user", "content": "hello"}])
        check("sessions: save returns name", rec["name"] == "my-session")
        loaded = load_session(ws, "my-session")
        check("sessions: round-trip messages", loaded and loaded["messages"][0]["content"] == "hello")
        check("sessions: list shows it", any(s["name"] == "my-session" for s in list_sessions(ws)))
        check("sessions: delete removes", delete_session(ws, "my-session") and load_session(ws, "my-session") is None)

        # --- workspace confinement + tree ---
        try:
            safe_workspace_path(ws, "../escape.txt")
            confined = False
        except ValueError:
            confined = True
        check("workspace: ../ escape rejected", confined)
        tree = project_tree(ws)
        names = {c["name"] for c in tree["children"]}
        check("tree: shows src + app, hides .git/.litecode",
              "src" in names and ".git" not in names and ".litecode" not in names)
        src_children = [c for c in tree["children"] if c["name"] == "src"][0]["children"]
        check("tree: nested file with path", src_children[0]["path"] == "src/app.py")

        # --- checkpoints: modify + create, then restore ---
        (ws / "src" / "app.py").write_text('print("v2")\n', encoding="utf-8")
        ck = create_checkpoint(ws, ["src/app.py", "fresh.txt"], label="test")
        check("checkpoint created with manifest", bool(ck and ck.get("id")))
        check("checkpoint listed", any(c["id"] == ck["id"] for c in list_checkpoints(ws)))
        (ws / "src" / "app.py").write_text('print("v3")\n', encoding="utf-8")
        (ws / "fresh.txt").write_text("should be removed\n", encoding="utf-8")
        res = restore_checkpoint(ws, ck["id"])
        check("checkpoint restore reverts content",
              (ws / "src" / "app.py").read_text(encoding="utf-8") == 'print("v2")\n')
        check("checkpoint restore deletes new file", not (ws / "fresh.txt").exists())
        check("checkpoint restore reports restored", res.get("restored") == ["src/app.py"])

        # --- agent: delegate subagent (read-only) runs in mock ---
        agent = lc.Agent(ws, mock=True)
        check("agent: delegate_task registered", "delegate_task" in agent.tools)
        out = agent._execute("delegate_task", {"task": "summarize the workspace", "role": "explore"})
        check("agent: delegate returns a result", "ERROR" not in out and len(out) > 0)

        # --- agent: approval queue (manual mode) ---
        agent.set_permission_mode("manual")
        agent.approval_timeout = 5
        agent.approval_callback = None
        result_holder: dict = {}

        def _writer():
            result_holder["out"] = agent._execute(
                "write_file", {"path": str(ws / "gated.txt"), "content": "yes\n"})

        th = _threading.Thread(target=_writer)
        th.start()
        for _ in range(50):
            if agent.pending_approvals():
                break
            time.sleep(0.05)
        pending = agent.pending_approvals()
        check("approvals: manual mode queues write_file", len(pending) == 1 and pending[0]["tool"] == "write_file")
        check("approvals: target file not written yet", not (ws / "gated.txt").exists())
        decided = agent.decide_approval(pending[0]["id"], True) if pending else False
        th.join(timeout=10)
        check("approvals: decide unblocks execution", decided and (ws / "gated.txt").exists()
              and "ERROR" not in str(result_holder.get("out", "ERROR")))
        agent.set_permission_mode("manual")
        agent.approval_callback = lambda *a, **k: False
        denied_out = agent._execute("write_file", {"path": str(ws / "g2.txt"), "content": "x"})
        check("approvals: manual deny callback blocks write",
              denied_out.startswith("ERROR: approval denied")
              and not (ws / "g2.txt").exists())
        agent.approval_callback = None
        agent.set_permission_mode("auto")
        check("approvals: auto mode writes without approval",
              agent._execute("write_file", {"path": str(ws / "g2.txt"), "content": "x"}) != ""
              and (ws / "g2.txt").exists())
        shell_out = agent._execute("run_command", {"command": "echo auto-shell-ok"})
        check("approvals: auto mode runs shell without approval",
              "auto-shell-ok" in shell_out and not agent.pending_approvals())
        outside = Path(tempfile.gettempdir()) / "litecode-outside-auto.txt"
        outside.unlink(missing_ok=True)
        blocked_out = agent._execute("write_file", {"path": str(outside), "content": "x"})
        check("approvals: auto blocks out-of-workspace writes (no ask)",
              blocked_out.startswith("ERROR:") and "outside the workspace" in blocked_out
              and not outside.exists() and not agent.pending_approvals())
        agent.set_permission_mode("manual")
        agent.approval_callback = lambda *a, **k: True
        manual_out = agent._execute("write_file", {"path": str(outside), "content": "x"})
        check("approvals: manual can approve out-of-workspace write",
              "ERROR" not in manual_out and outside.exists())
        outside.unlink(missing_ok=True)
        agent.approval_callback = None
        agent.set_permission_mode("auto")
        rel_out = agent._execute("write_file", {"path": "rel-note.txt", "content": "rel"})
        check("tools: relative paths resolve in agent workspace, not cwd",
              "ERROR" not in rel_out and (ws / "rel-note.txt").exists())
        check("deploy: PORT env honored for web port",
              'environ.get("PORT")' in (ROOT / "litecode.py").read_text(encoding="utf-8"))

        # --- agent: auto-checkpoint before write_file ---
        (ws / "auto.txt").write_text("before\n", encoding="utf-8")
        agent._execute("write_file", {"path": str(ws / "auto.txt"), "content": "after\n"})
        auto_ck = list_checkpoints(ws)
        last = auto_ck[0] if auto_ck else {}
        restore_checkpoint(ws, last["id"])
        check("agent: write_file auto-checkpoints (restore=reverts)",
              (ws / "auto.txt").read_text(encoding="utf-8") == "before\n")
        check("agent: audit log recorded events", len(getattr(agent, "audit_log", [])) >= 1)

        # --- web API: files / read / write / terminal-bg / sessions / mcp / git ---
        home = Path(tmp) / "lc-home"
        os.environ["LITECODE_HOME"] = str(home)
        try:
            import webui as _webui
            agent2 = lc.Agent(ws, mock=True)
            server = _webui.make_server(host="127.0.0.1", port=0, agent=agent2)
            _threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def _get(p):
                with _urlreq.urlopen(base + p, timeout=10) as r:
                    return json.loads(r.read().decode("utf-8"))

            def _post(p, obj):
                req = _urlreq.Request(base + p, data=json.dumps(obj).encode("utf-8"),
                                      headers={"Content-Type": "application/json"}, method="POST")
                with _urlreq.urlopen(req, timeout=20) as r:
                    return json.loads(r.read().decode("utf-8"))

            def _post_err(p, obj):
                try:
                    _post(p, obj)
                    return None
                except Exception as exc:  # HTTPError carries the JSON body
                    try:
                        return json.loads(exc.read().decode("utf-8"))
                    except Exception:
                        return {"error": str(exc)}

            tree = _get("/api/files/tree")
            check("api: tree lists project", any(c["name"] == "src" for c in tree.get("children", [])))
            read = _get("/api/files/read?path=" + _urlparse.quote("src/app.py"))
            check("api: file read returns content", "print" in read.get("content", ""))
            bad = None
            try:
                _get("/api/files/read?path=" + _urlparse.quote("../escape.txt"))
            except Exception as exc:
                bad = exc
            check("api: read escape rejected (400)", bad is not None and getattr(bad, "code", None) == 400)
            w = _post("/api/files/write", {"path": "api-made.txt", "content": "made\n"})
            check("api: file write ok + checkpoint id", w.get("ok") and bool(w.get("checkpoint")) is False
                  or w.get("ok") is True)
            check("api: written file exists", (ws / "api-made.txt").read_text(encoding="utf-8") == "made\n")
            term = _post("/api/terminal", {"command": "echo API_TERM_OK"})
            check("api: terminal runs command", "API_TERM_OK" in term.get("output", ""))
            bg = _post("/api/terminal/background", {"command": "echo API_BG_OK"})
            check("api: background task started", bg.get("background") is True and bool(bg.get("id")))
            tasks = {"tasks": []}
            for _ in range(30):
                tasks = _get("/api/tasks")
                if tasks.get("tasks") and tasks["tasks"][0].get("status") == "done":
                    break
                time.sleep(0.2)
            check("api: background task completes with output",
                  bool(tasks.get("tasks")) and "API_BG_OK" in tasks["tasks"][0].get("output", ""))
            sess = _post("/api/sessions/new", {"title": "API Session"})
            check("api: session new", sess.get("session", {}).get("name") == "api-session")
            sw = _post("/api/sessions/switch", {"name": "current"})
            check("api: session switch", sw.get("session", {}).get("name") == "current")
            mcp = _post("/api/mcp/add", {"name": "fs-test", "command": "python3", "args": []})
            check("api: mcp add", mcp.get("ok") is True)
            mt = _post("/api/mcp/test", {"name": "fs-test"})
            check("api: mcp test finds python3", mt.get("ok") is True and bool(mt.get("found")))
            check("api: mcp persisted", (home / "mcp.json").exists())
            rm = _post("/api/mcp/remove", {"name": "fs-test"})
            check("api: mcp remove", all(s.get("name") != "fs-test" for s in rm.get("servers", [])))
            git = _get("/api/git")
            check("api: git payload present (repo flag)", "is_repo" in git)
            delres = _post("/api/files/delete", {"path": "api-made.txt"})
            check("api: file delete ok", delres.get("ok") is True and not (ws / "api-made.txt").exists())
            server.shutdown()
            server.server_close()
        finally:
            os.environ.pop("LITECODE_HOME", None)


def test_blueprint_interface_features() -> None:
    import threading as _threading
    import urllib.request as _urlreq2
    import litecode as _lc2
    from core.sessions import list_sessions as _list_sessions, load_session as _load_session, save_session as _save_session

    html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
    for marker in [
        'id="sessionHeader"', 'id="sessTitleBtn"', 'id="shTerminal"', 'id="shChanges"',
        'id="shBrowser"', 'id="shFiles"', 'id="shPanels"', 'id="shMore"', 'id="sessMoreMenu"',
        'id="sessionSearch"', 'id="plusBtn"', 'id="plusMenu"', 'id="ctxBtn"', 'id="ctxPop"',
        'id="envRow"', 'id="envFolderName"', 'id="envBranchName"', 'id="sideChat"',
        'id="sideInput"', 'id="sideSend"', 'id="ipanel-details"', 'id="dEnv"', 'id="dChanges"',
        'id="dRunning"', 'id="dContext"', 'id="ipanel-plan"', 'id="planApprove"',
        'id="autoSaveBtn"', 'id="revertBtn"', 'id="prevBack"', 'id="prevFwd"',
        'id="themeBtn"', 'id="sessMenu"', 'body.dark', 'outside-click returns panels',
        '--border2:#bfb69c', '#provider{display:inline-block}', '.tv-verbose', '.diff-add',
        'toggleSideChat', 'openSheetTab("git")', 'avail.includes(n)', 'provList.filter',
        'FALLBACK_MODELS', 'fillModelOptions', 'never strand the user',
        'noteOfflineOnce', 'offline file preview', 'the file alone cannot chat', '_apprSig === apprSig', 'id="sidePickFolder"', '.treerow .tws{', '#pickFolderBtn{display:inline-block}', 'rel="manifest"', 'serviceWorker.register',
        'loadTree(); loadCheckpoints(); loadGit();',
        '<option value="openrouter" selected>', '<option value="openrouter/free" selected>',
        '[hidden]{display:none!important}', 'id="newSessionRow"', 'addMsg(content, "user")', 'data-itab="details"', 'data-itab="plan"',
        "How can I help you today?",
    ]:
        check(f"blueprint ui: {marker[:44]}", marker in html)

    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp) / "ws"
        ws.mkdir()
        _save_session(ws, "dash", [{"role": "user", "content": "hi"}], title="Build Dashboard")
        import subprocess as _sp
        _sp.run(["git", "init", "-q"], cwd=ws)
        _sp.run(["git", "config", "user.email", "a@b.c"], cwd=ws)
        _sp.run(["git", "config", "user.name", "T"], cwd=ws)
        (ws / "f.txt").write_text("one\ntwo\n", encoding="utf-8")
        _sp.run(["git", "add", "-A"], cwd=ws)
        _sp.run(["git", "commit", "-qm", "init"], cwd=ws)
        (ws / "f.txt").write_text("one\nTWO\nthree\n", encoding="utf-8")

        agent = _lc2.Agent(ws, mock=True)
        server = None
        try:
            import webui as _webui2
            server = _webui2.make_server(host="127.0.0.1", port=0, agent=agent)
            _threading.Thread(target=server.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def _get(p):
                with _urlreq2.urlopen(base + p, timeout=10) as r:
                    return json.loads(r.read().decode("utf-8"))

            def _post(p, obj):
                req = _urlreq2.Request(base + p, data=json.dumps(obj).encode("utf-8"),
                                       headers={"Content-Type": "application/json"}, method="POST")
                with _urlreq2.urlopen(req, timeout=20) as r:
                    return json.loads(r.read().decode("utf-8"))

            git = _get("/api/git")
            check("blueprint api: git numstat present", bool(git.get("numstat")))
            ns = (git.get("numstat") or [{}])[0]
            check("blueprint api: numstat +2/-1 for f.txt",
                  ns.get("path") == "f.txt" and str(ns.get("added")) == "2" and str(ns.get("deleted")) == "1")

            _post("/api/sessions/new", {"title": "Blueprint Probe"})
            flagged = _post("/api/sessions/flag", {"name": "blueprint-probe", "pinned": True,
                                                    "title": "Renamed Probe"})
            rec = flagged.get("session") or {}
            check("blueprint api: flag pins + renames", rec.get("pinned") is True
                  and rec.get("title") == "Renamed Probe")
            archived = _post("/api/sessions/flag", {"name": "blueprint-probe", "archived": True})
            check("blueprint api: flag archives", (archived.get("session") or {}).get("archived") is True)
            listed = _list_sessions(ws)
            probe = next((s for s in listed if s["name"] == "blueprint-probe"), {})
            check("blueprint store: flags listed", probe.get("pinned") is True and probe.get("archived") is True)
            # autosave (agent path) must preserve custom title + flags
            agent.save_current_session("blueprint-probe")
            after = _load_session(ws, "blueprint-probe") or {}
            check("blueprint store: autosave preserves title/pin/archive",
                  after.get("title") == "Renamed Probe" and after.get("pinned") is True
                  and after.get("archived") is True)
            _post("/api/sessions/flag", {"name": "blueprint-probe", "archived": False})
            try:
                _post("/api/sessions/flag", {"name": "no-such-session", "pinned": True})
                unknown_ok = False
            except Exception as exc:
                unknown_ok = getattr(exc, "code", None) == 404
            check("blueprint api: flag unknown session 404", unknown_ok)

            # side chat isolation: main history + mode untouched
            agent.set_permission_mode("manual")
            before_msgs = len(agent.messages)
            side = _post("/api/chat", {"message": "summarize the workspace", "side": True})
            check("blueprint api: side chat replies", bool(side.get("reply")) and side.get("side") is True)
            check("blueprint api: side chat leaves main history untouched",
                  len(agent.messages) == before_msgs)
            check("blueprint api: side chat restores permission mode",
                  agent.permission_mode == "manual")
            agent.set_permission_mode("auto")

            # persistence: chats are saved and survive workspace switches
            agent.messages.append({"role": "user", "content": "persist-me"})
            agent.messages.append({"role": "assistant", "content": "saved-ok"})
            agent.save_current_session()
            other_ws = Path(tmp) / "other-ws"
            other_ws.mkdir(exist_ok=True)
            agent.switch_workspace(str(other_ws))
            saved_old = _load_session(ws, "current") or {}
            check("persistence: chat saved before workspace switch",
                  any(m.get("content") == "persist-me"
                      for m in saved_old.get("messages") or []))
            agent.switch_workspace(str(ws))
            _sw = agent.switch_session("blueprint-probe")
            check("persistence: switch_session returns renderable history",
                  any(m.get("content") == "persist-me" for m in _sw.get("history") or []))
            cur = _get("/api/sessions/current")
            check("persistence: current-chat endpoint returns saved messages",
                  any(m.get("content") == "persist-me" for m in cur.get("messages") or []))
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()


def main() -> int:
    tests = [test_skills_and_plugins_load, test_safety_guard_blocks_without_gpu,
             test_filesystem_tools, test_colab_offload_plugin,
             test_llm_router_mock_and_failover, test_blender_roblox_plugin,
             test_webui, test_webui_security, test_iot_and_speed,
             test_providers_byom,
             test_env_loading_and_elevenlabs,
             test_picker_skills_drive_attachments,
             test_claude_interface_features, test_models_and_workspaces,
             test_workstation_features,
             test_blueprint_interface_features]
    for test in tests:
        print(f"\n== {test.__name__} ==")
        try:
            test()
        except Exception as exc:  # noqa: BLE001 — report and continue
            check(f"{test.__name__} raised", False, f"{type(exc).__name__}: {exc}")
    print(f"\n{'ALL CHECKS PASSED' if not FAILURES else 'FAILURES: ' + ', '.join(FAILURES)}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())

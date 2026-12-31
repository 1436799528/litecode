"""Plugin: ElevenLabs speech — text-to-speech + transcription.

ElevenLabs is a speech API (not a chat LLM), so it lives here as
agent tools rather than a chat provider:

* ``list_elevenlabs_voices()`` — voices on the account (id/name/lang).
* ``text_to_speech(text, output_path, voice_id, model_id)`` — POST
  /text-to-speech/{voice_id}, saves MP3 audio.
* ``transcribe_audio(audio_path, model_id)`` — POST /speech-to-text
  (multipart upload, stdlib-encoded), returns the transcript text.

Key from ``ELEVENLABS_API_KEY`` (.env auto-loaded); endpoint/voice
defaults from the ``elevenlabs`` section of config.json. Stdlib only.
"""
from __future__ import annotations

import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

_DEFAULT_VOICE = "21m00Tcm4TlvDq8ikWAM"  # Rachel — a stock ElevenLabs voice
_DEFAULT_MODEL = "eleven_multilingual_v2"


def _config() -> dict:
    try:
        from core.llm_router import load_config, load_env_files
        load_env_files()
        cfg = load_config(_ROOT / "config.json")
        section = cfg.get("elevenlabs", {}) if isinstance(cfg, dict) else {}
        return section if isinstance(section, dict) else {}
    except Exception:
        return {}


def _api_key(cfg: dict) -> str | None:
    env_name = cfg.get("api_key_env", "ELEVENLABS_API_KEY")
    return os.environ.get(env_name) or os.environ.get("ELEVENLABS_API_KEY")


def _base_url(cfg: dict) -> str:
    return str(cfg.get("base_url", "https://api.elevenlabs.io/v1")).rstrip("/")


def _voice_id(cfg: dict, override: str = "") -> str:
    if override:
        return override
    env_name = cfg.get("default_voice_id_env", "ELEVENLABS_VOICE_ID")
    return os.environ.get(env_name) or cfg.get("default_voice_id") or _DEFAULT_VOICE


def _request(method: str, path: str, cfg: dict, key: str,
             body: bytes | None = None, content_type: str = "application/json",
             accept: str = "application/json", timeout: float = 60) -> bytes:
    req = urllib.request.Request(
        _base_url(cfg) + path, data=body, method=method,
        headers={"xi-api-key": key, "Content-Type": content_type,
                 "Accept": accept})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400] if exc.fp else ""
        raise RuntimeError(f"ElevenLabs HTTP {exc.code}: {detail}") from exc


def _multipart(fields: dict[str, str], files: dict[str, Path]) -> tuple[bytes, str]:
    boundary = "----LiteCode" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8"))
    for name, path in files.items():
        mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"; filename="{path.name}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
        chunks.append(path.read_bytes())
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def list_elevenlabs_voices() -> str:
    """List ElevenLabs voices available on the account (id, name, language)."""
    cfg = _config()
    key = _api_key(cfg)
    if not key:
        return "ERROR: no ElevenLabs API key — set ELEVENLABS_API_KEY (.env or export)."
    try:
        data = json.loads(_request("GET", "/voices", cfg, key).decode("utf-8"))
    except Exception as exc:
        return f"ERROR: listing voices failed: {exc}"
    voices = []
    for voice in data.get("voices", []):
        labels = voice.get("labels") or {}
        voices.append({
            "voice_id": voice.get("voice_id"),
            "name": voice.get("name"),
            "category": voice.get("category"),
            "language": labels.get("language") or labels.get("accent") or "",
        })
    return json.dumps({"count": len(voices), "voices": voices}, indent=2)


def text_to_speech(text: str, output_path: str = "speech.mp3",
                   voice_id: str = "", model_id: str = "") -> str:
    """Synthesize speech audio (MP3) from text using ElevenLabs TTS."""
    cfg = _config()
    key = _api_key(cfg)
    if not key:
        return "ERROR: no ElevenLabs API key — set ELEVENLABS_API_KEY (.env or export)."
    text = (text or "").strip()
    if not text:
        return "ERROR: text is empty."
    if len(text) > 5000:
        return ("ERROR: text is longer than 5000 chars — split it into "
                "smaller chunks (ElevenLabs bills per character).")
    voice = _voice_id(cfg, voice_id)
    model = model_id or cfg.get("default_model_id") or _DEFAULT_MODEL
    payload = json.dumps({
        "text": text,
        "model_id": model,
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }).encode("utf-8")
    try:
        audio = _request("POST", f"/text-to-speech/{voice}", cfg, key,
                         body=payload, accept="audio/mpeg", timeout=120)
    except Exception as exc:
        return f"ERROR: text-to-speech failed: {exc}"
    out = Path(output_path)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(audio)
    except OSError as exc:
        return f"ERROR: cannot write audio to {output_path}: {exc}"
    return (f"Speech saved to {out} ({len(audio)} bytes, voice={voice}, "
            f"model={model}). Play it or ask transcribe_audio to check it.")


def transcribe_audio(audio_path: str, model_id: str = "scribe_v1") -> str:
    """Transcribe an audio file to text using ElevenLabs speech-to-text."""
    cfg = _config()
    key = _api_key(cfg)
    if not key:
        return "ERROR: no ElevenLabs API key — set ELEVENLABS_API_KEY (.env or export)."
    src = Path(audio_path)
    if not src.is_file():
        return f"ERROR: audio file not found: {audio_path}"
    try:
        body, content_type = _multipart(
            {"model_id": model_id or "scribe_v1"}, {"file": src})
        data = json.loads(_request(
            "POST", "/speech-to-text", cfg, key, body=body,
            content_type=content_type, timeout=180).decode("utf-8"))
    except Exception as exc:
        return f"ERROR: transcription failed: {exc}"
    return json.dumps({
        "audio_file": str(src),
        "model_id": model_id or "scribe_v1",
        "language": data.get("language_code"),
        "text": data.get("text", ""),
    }, indent=2)


def register_tools():
    return [list_elevenlabs_voices, text_to_speech, transcribe_audio]

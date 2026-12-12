"""Shared helpers for Earth Rover Mini tools.

All tools talk to the local Earth Rovers SDK (frodobots earth-rovers-sdk),
which must be running (default: http://localhost:8001).

The SDK proxies commands to the physical rover over WebRTC/RTM via a
headless Chrome session, so tools here are simple HTTP calls.
"""
from __future__ import annotations

import base64
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

import requests

DEFAULT_SDK_URL = os.getenv("ROVER_SDK_URL", "http://localhost:8001")
DEFAULT_TIMEOUT = float(os.getenv("ROVER_HTTP_TIMEOUT", "60"))

# Agent turn-direction sign. The SDK/hardware already matches the agent's
# +angular=left convention, so NO inversion by default (1). The dashboard's
# manual WASD/joystick path uses its own DASH_TURN_SIGN (it was observed
# reversed there). Override here with ROVER_TURN_SIGN=-1 only if the AGENT's
# turns are reversed.
TURN_SIGN = float(os.getenv("ROVER_TURN_SIGN", "1"))


def apply_turn_sign(angular: float) -> float:
    """Correct angular for this rover's physical turn direction."""
    return angular * TURN_SIGN


def sdk_url(path: str) -> str:
    base = os.getenv("ROVER_SDK_URL", DEFAULT_SDK_URL).rstrip("/")
    return f"{base}{path}"


def sdk_get(path: str, timeout: float = DEFAULT_TIMEOUT, **params) -> requests.Response:
    return requests.get(sdk_url(path), params=params or None, timeout=timeout)


def _thinker_drive_blocked(path: str, body: Optional[Dict[str, Any]]) -> bool:
    """True when this process is the thinker persona, owner turned its drive OFF,
    and the request would move the rover (a zero/zero stop frame is always allowed)."""
    if os.getenv("SCOUT_PERSONA") != "thinker" or path.rstrip("/") != "/control":
        return False
    cmd = (body or {}).get("command") or {}
    if not cmd.get("linear") and not cmd.get("angular"):
        return False
    try:
        from .persona_flags import flag
        return not flag("thinker_drive")
    except Exception:
        return False


# Owner emergency stop, shared by every persona process through the mounted .memory dir:
# the dashboard's STOP writes {"until": <epoch>} and, until then, any agent /control frame that
# would move the rover is refused (stop frames always pass; the owner's manual drive in the
# dashboard does not go through here, so the human keeps control).
_ESTOP_FILE = Path(__file__).resolve().parent.parent / ".memory" / "estop.json"


def estop(seconds: float = 5.0, actor: str = "dashboard") -> float:
    """Hold every agent's motion for `seconds`. Returns the epoch it lasts until."""
    import json as _json
    until = time.time() + max(0.0, float(seconds))
    try:
        _ESTOP_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _ESTOP_FILE.with_suffix(".tmp")
        tmp.write_text(_json.dumps({"until": until, "by": str(actor)[:64]}))
        os.replace(tmp, _ESTOP_FILE)
    except Exception:
        pass
    return until


def estop_remaining() -> float:
    """Seconds left on the owner's emergency stop (0 when none)."""
    import json as _json
    try:
        return max(0.0, float(_json.loads(_ESTOP_FILE.read_text()).get("until", 0)) - time.time())
    except Exception:
        return 0.0


# Rover speaker "busy" window, shared through .memory like the estop. rover_speak (TTS through
# the SDK's /speak) plays outside the voice agent's audio path, so without this the voice
# agent's mic hears that speech and the model answers its own words.
_SPEAKER_FILE = Path(__file__).resolve().parent.parent / ".memory" / "speaker_busy.json"
_speaker_cache = {"mtime": -1.0, "until": 0.0}


def mark_speaker_busy(seconds: float, by: str = "tts") -> float:
    """Announce that the rover speaker plays something for the next `seconds`."""
    import json as _json
    until = time.time() + max(0.0, float(seconds))
    try:
        _SPEAKER_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _SPEAKER_FILE.with_suffix(".tmp")
        tmp.write_text(_json.dumps({"until": until, "by": str(by)[:64]}))
        os.replace(tmp, _SPEAKER_FILE)
    except Exception:
        pass
    return until


def speaker_busy_until() -> float:
    """Epoch until which the rover speaker is known to be playing TTS (0 if unknown)."""
    import json as _json
    try:
        m = _SPEAKER_FILE.stat().st_mtime
        if m != _speaker_cache["mtime"]:
            _speaker_cache["until"] = float(_json.loads(_SPEAKER_FILE.read_text()).get("until", 0))
            _speaker_cache["mtime"] = m
        return _speaker_cache["until"]
    except Exception:
        return 0.0


def tts_seconds(text: str) -> float:
    """Rough spoken length of `text` (2.6 words/s) plus playback start-up."""
    return 0.8 + max(1.0, len(str(text).split()) / 2.6)


def _moves(path: str, body: Optional[Dict[str, Any]]) -> bool:
    cmd = (body or {}).get("command") or {}
    return path.rstrip("/") == "/control" and bool(cmd.get("linear") or cmd.get("angular"))


def sdk_post(path: str, json: Optional[Dict[str, Any]] = None,
             timeout: float = DEFAULT_TIMEOUT) -> requests.Response:
    if _thinker_drive_blocked(path, json):
        raise RuntimeError("thinker drive is OFF (owner switch in dashboard → Personas); /control refused")
    if _moves(path, json):
        left = estop_remaining()
        if left > 0:
            raise RuntimeError(f"owner pressed STOP in the dashboard — motion refused for {left:.0f}s more; "
                               "do not retry, tell the owner you stopped")
    return requests.post(sdk_url(path), json=json, timeout=timeout)


def detect_image_format(data: bytes) -> str:
    """Detect image format from magic bytes (SDK may emit png/jpeg/webp)."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return "jpeg"  # safe default


def b64_to_image_block(b64_data: str) -> Dict[str, Any]:
    """Decode base64 frame → Strands/Converse inline image content block."""
    raw = base64.b64decode(b64_data)
    return {"image": {"format": detect_image_format(raw), "source": {"bytes": raw}}}


def error_result(msg: str) -> Dict[str, Any]:
    return {"status": "error", "content": [{"text": msg}]}


def ok_result(text: str, extra_content: Optional[list] = None) -> Dict[str, Any]:
    content = [{"text": text}]
    if extra_content:
        content.extend(extra_content)
    return {"status": "success", "content": content}

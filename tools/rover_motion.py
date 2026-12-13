"""🕹️ Earth Rover motion tools — drive, turn, stop, lamp.

Motion is NON-BLOCKING: rover_move hands its segment to the drive engine (tools/_drive_engine.py)
and returns at once while the wheels keep turning, so the agent can think, look and talk as the
rover drives. A newer move replaces the current one without a stop in between; the rover stops
by itself when the segment ends. wait=True blocks until the move is done and returns the AFTER
frame once the camera has caught up.

Safety model:
  * linear/angular clamped to [-1, 1], duration 0.1-10 s per segment
  * every /control frame goes through sdk_post: the owner's STOP and the thinker switch apply,
    and a refusal clears the plan (it does not resume after the STOP hold)
  * rover_stop halts at once
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict

from strands import tool

from ._drive_engine import ENGINE, Segment
from ._rover_common import (
    _thinker_drive_blocked, b64_to_image_block, error_result, estop_remaining, ok_result, sdk_get,
)

logger = logging.getLogger(__name__)

SETTLE_S = float(os.getenv("SCOUT_MOVE_SETTLE_S", "0.8"))   # camera lags the wheels by ~0.6 s


def _clamp(v: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(v)))


def gate_refusal(linear: float, angular: float) -> str:
    """Why a moving command would be refused right now ('' if it would pass)."""
    if not (linear or angular):
        return ""
    if _thinker_drive_blocked("/control", {"command": {"linear": linear, "angular": angular}}):
        return "thinker drive is OFF (owner switch in dashboard → Personas); motion refused"
    left = estop_remaining()
    if left > 0:
        return (f"owner pressed STOP in the dashboard — motion refused for {left:.0f}s more; "
                "do not retry, tell the owner you stopped")
    return ""


def previous_problem() -> str:
    """A refusal or failure of the previous motion, reported once."""
    err = ENGINE.take_error()
    return f"\n⚠️ The previous motion ended early: {err}" if err else ""


def _capture_frame(camera: str = "front") -> tuple[str, dict] | None:
    """Best-effort camera grab. Returns (label, image_block) or None."""
    try:
        resp = sdk_get(f"/v2/{camera}", timeout=3)
        if resp.status_code != 200:
            return None
        b64 = resp.json().get(f"{camera}_frame")
        if not b64:
            return None
        return camera, b64_to_image_block(b64)
    except Exception:
        return None


def _capture_views(both: bool = False) -> list[dict]:
    """Snap front (and optionally rear) frames. Returns list of content blocks."""
    cams = ["front", "rear"] if both else ["front"]
    out: list[dict] = []
    for cam in cams:
        snap = _capture_frame(cam)
        if snap:
            out.append({"text": f"[{snap[0]}]"})
            out.append(snap[1])
    return out


@tool
def rover_move(
    linear: float = 0.0,
    angular: float = 0.0,
    duration: float = 1.0,
    wait: bool = False,
    capture: str = "auto",
) -> Dict[str, Any]:
    """Drive one segment. Returns AT ONCE while the rover keeps driving.

    The wheels keep turning for `duration` seconds in the background while you think, look
    or talk. Calling rover_move again REPLACES the current motion seamlessly (no stop in
    between), so steer by sending the next command whenever you like. The rover stops by
    itself when the segment ends; rover_stop halts at once.

    Args:
        linear: Forward/backward speed, -1.0 (full reverse) to 1.0 (full forward).
        angular: Turn rate, -1.0 (full right) to 1.0 (full left).
        duration: Seconds to drive (0.1-10).
        wait: False (default) = return immediately. True = block until the segment is done,
            let the camera catch up (~1 s) and return the AFTER frame.
        capture: "auto" (AFTER frame only when wait=True), "front", "both" or "off".

    Returns:
        Dict with status and summary (plus camera frames when requested).
    """
    linear, angular = _clamp(linear), _clamp(angular)
    duration = max(0.1, min(10.0, float(duration)))
    capture = (capture or "auto").lower()
    if capture == "auto":
        capture = "front" if wait else "off"
    both = capture == "both"
    refusal = gate_refusal(linear, angular)
    if refusal:
        return error_result(refusal)
    note = previous_problem()
    seg = Segment.make(linear, angular, duration)
    try:
        st = ENGINE.submit([seg], mode="replace")
    except Exception as e:
        return error_result(f"Move failed: {e}")

    if not wait:
        extra = []
        if capture in ("front", "both"):
            frames = _capture_views(both=both)
            if frames:
                extra = [{"text": "📷 as the move starts:"}, *frames]
        return ok_result(
            f"🛞 Driving linear={seg.linear:+.2f} angular={seg.angular:+.2f} for {seg.duration:.1f}s — "
            "returning now, the wheels keep turning. Send the next rover_move any time to change "
            "course (no stop in between); rover_stop halts." + note,
            extra_content=extra or None,
        )

    outcome = ENGINE.wait_plan(st["gen"], timeout=seg.duration + 3.0)
    err = ENGINE.take_error()
    if err:
        return error_result(f"Move stopped early: {err}" + note)
    if outcome == "replaced":
        return ok_result(f"Move linear={seg.linear:+.2f} angular={seg.angular:+.2f} was replaced by a newer "
                         "command before it finished." + note)
    time.sleep(SETTLE_S)
    extra = []
    if capture in ("front", "both"):
        frames = _capture_views(both=both)
        if frames:
            extra = [{"text": "📷 AFTER move (camera caught up):"}, *frames]
    return ok_result(
        f"Drove linear={seg.linear:+.2f} angular={seg.angular:+.2f} for {seg.duration:.1f}s, then stopped." + note,
        extra_content=extra or None,
    )


@tool
def rover_stop() -> Dict[str, Any]:
    """STOP — halt all rover motion now and clear anything still planned.

    Returns:
        Dict with status.
    """
    if ENGINE.stop("rover_stop"):
        return ok_result("Rover stopped.")
    return error_result("Stop frame failed to send (still retrying) — the rover may still be moving!")


@tool
def rover_lamp(on: bool = True) -> Dict[str, Any]:
    """Toggle the rover's headlamp (works while driving, without interrupting the motion).

    Args:
        on: True to switch lamp on, False to switch off.

    Returns:
        Dict with status.
    """
    try:
        ENGINE.set_lamp(on)
        return ok_result(f"Lamp {'ON' if on else 'OFF'}.")
    except Exception as e:
        return error_result(f"Lamp command failed: {e}")

"""🛣️ Earth Rover navigation — a whole route in one call, driven without stops in between.

One tool call → many segments. The plan goes to the drive engine (tools/_drive_engine.py) and the
call returns at once while the rover drives it: segments flow into each other with no stop
between them (a "pause" step is an intentional stop), and the rover stops once at the end.
wait=True blocks until the route is done, with optional camera looks along the way.

Safety model (shared with rover_move):
  * every step's linear/angular clamped to [-1, 1], duration 0.1-10 s, at most 32 steps
  * every /control frame goes through sdk_post (owner STOP, thinker switch); a refusal clears
    the rest of the route
  * a newer motion command replaces the route; rover_stop halts at once
"""
from __future__ import annotations

import logging
import math
import time
from typing import Any, Dict, List, Optional, Tuple

from strands import tool

from ._drive_engine import ENGINE, MAX_SEGMENTS, Segment
from ._rover_common import b64_to_image_block, error_result, ok_result, sdk_get

logger = logging.getLogger(__name__)


def _clamp(v: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(v)))


# Named speed presets → magnitude scalar in [0,1]. Lets the agent reason in
# semantic terms ("crawl into a doorway", "fast down a clear hallway") instead
# of guessing raw float magnitudes. Applied as a SCALE on a step's linear/angular.
SPEED_PRESETS = {
    "crawl":  0.20,
    "slow":   0.35,
    "normal": 0.55,
    "fast":   0.80,
    "max":    1.00,
}
DEFAULT_SPEED = "normal"


def _speed_scale(speed) -> float:
    """Resolve a speed token (name or float) to a [0,1] magnitude scale."""
    if speed is None:
        return SPEED_PRESETS[DEFAULT_SPEED]
    if isinstance(speed, (int, float)):
        return _clamp(float(speed), 0.0, 1.0)
    key = str(speed).strip().lower()
    return SPEED_PRESETS.get(key, SPEED_PRESETS[DEFAULT_SPEED])


def build_segments(steps: Any) -> Tuple[List[Segment], List[str]]:
    """Turn step dicts into engine segments. Returns (segments, problems).

    A step may give raw linear/angular (full control), or a named/float "speed" that scales its
    direction. A step's "pause" becomes a zero-velocity segment after it (an intentional stop).
    """
    if not isinstance(steps, list) or not steps:
        return [], ["needs a non-empty 'steps' list"]
    if len(steps) > MAX_SEGMENTS:
        return [], [f"too many steps ({len(steps)}); cap at {MAX_SEGMENTS} per call"]
    segs: List[Segment] = []
    problems: List[str] = []
    for idx, raw in enumerate(steps, start=1):
        if not isinstance(raw, dict):
            problems.append(f"step {idx} is not a dict")
            continue
        try:
            raw_lin = float(raw.get("linear", 0.0))
            raw_ang = float(raw.get("angular", 0.0))
            if "speed" in raw and (raw_lin or raw_ang):      # direction scaled by a named speed
                scale = _speed_scale(raw.get("speed"))
                mag = math.hypot(raw_lin, raw_ang) or 1.0
                lin, ang = (raw_lin / mag) * scale, (raw_ang / mag) * scale
            else:
                lin, ang = raw_lin, raw_ang
            label = str(raw.get("label", "") or f"step {idx}")
            segs.append(Segment.make(lin, ang, raw.get("duration", 1.0), label))
            pause = max(0.0, min(5.0, float(raw.get("pause", 0.0) or 0.0)))
            if pause > 0:
                segs.append(Segment.make(0.0, 0.0, pause, f"pause after {label}"))
        except (TypeError, ValueError) as e:
            problems.append(f"step {idx}: {e}")
    return segs[:MAX_SEGMENTS], problems


def _grab_camera_frame(camera: str = "front") -> Optional[Dict[str, Any]]:
    """Best-effort camera grab between steps. Returns image block or None."""
    try:
        resp = sdk_get(f"/v2/{camera}", timeout=3)
        if resp.status_code != 200:
            return None
        b64 = resp.json().get(f"{camera}_frame")
        if not b64:
            return None
        return b64_to_image_block(b64)
    except Exception as e:
        logger.debug(f"Mid-sequence camera grab failed: {e}")
        return None


@tool
def rover_navigate(
    steps: List[Dict[str, Any]],
    default_speed: Any = "normal",
    look_every_n_steps: int = 0,
    look_camera: str = "front",
    stop_on_error: bool = True,
    wait: bool = False,
) -> Dict[str, Any]:
    """Drive a whole route in ONE call. Returns AT ONCE while the rover drives it.

    Steps flow into each other without stopping (a "pause" step is an intentional stop) and the
    rover stops once at the end. While it drives you can keep thinking, look with rover_see,
    or send a new rover_move / rover_navigate — which replaces the rest of the route at once.

    Args:
        steps: List of step dicts. Each step:
            {
                "linear":   float,  # -1..1 forward/back (or DIRECTION if speed given)
                "angular":  float,  # -1..1 turn (or DIRECTION if speed given)
                "speed":    str|float,  # OPTIONAL named speed or 0..1 magnitude.
                                        # names: crawl(0.20) slow(0.35) normal(0.55)
                                        #        fast(0.80) max(1.00). When set, the
                                        #        step's linear/angular are treated as
                                        #        DIRECTION and scaled to this speed.
                "duration": float,  # 0.1..10 seconds, default 1.0
                "pause":    float,  # optional stop after the step (default 0)
                "label":    str,    # optional human-readable name
            }
        default_speed: Kept for compatibility: give a step its own "speed" to scale it; steps
            with raw linear/angular and no "speed" use those values as they are.
        look_every_n_steps: With wait=True, capture a camera frame every N steps (0 = off).
        look_camera: "front" or "rear" — camera for the looks and the AFTER frame.
        stop_on_error: If True (default), refuse the whole route when a step is malformed.
        wait: False (default) = return immediately. True = block until the route is done and
            return the AFTER frame (plus any looks).

    Returns:
        Dict with status, the planned route, and camera frames when waiting.

    Example:
        rover_navigate(steps=[
            {"linear": 0.8, "angular": 0.0, "duration": 3, "label": "down the hall"},
            {"linear": 0.5, "angular": 0.7, "duration": 1.5, "label": "curve left"},
            {"linear": 0.8, "angular": 0.0, "duration": 2, "label": "into the kitchen"},
        ])
    """
    from .rover_motion import SETTLE_S, gate_refusal, previous_problem

    segs, problems = build_segments(steps)
    if problems and (stop_on_error or not segs):
        return error_result("rover_navigate: " + "; ".join(problems))
    moving = [s for s in segs if s.linear or s.angular]
    refusal = gate_refusal(moving[0].linear, moving[0].angular) if moving else ""
    if refusal:
        return error_result(refusal)
    note = previous_problem()
    try:
        st = ENGINE.submit(segs, mode="replace")
    except Exception as e:
        return error_result(f"Route failed to start: {e}")
    total = sum(s.duration for s in segs)
    route = "\n".join(f"  {i}. {s.describe()}" for i, s in enumerate(segs, start=1))
    skipped = f"\n(skipped: {'; '.join(problems)})" if problems else ""

    if not wait:
        return ok_result(
            f"🛣️ Driving a {len(segs)}-segment route ({total:.1f}s) — returning now, the wheels keep "
            f"turning. A new rover_move / rover_navigate replaces the rest; rover_stop halts.\n{route}"
            + skipped + note)

    extra: List[Dict[str, Any]] = []
    deadline = time.time() + total + 5.0
    looked = 0
    outcome = "timeout"
    while time.time() < deadline:
        outcome = ENGINE.wait_plan(st["gen"], timeout=0.2)
        if outcome != "timeout":
            break
        if look_every_n_steps > 0:
            s_now = ENGINE.status()
            done = len(segs) - len(s_now["queued"]) - (1 if s_now["current"] else 0)
            if done >= (looked + 1) * look_every_n_steps and done < len(segs):
                looked = done // look_every_n_steps
                frame = _grab_camera_frame(look_camera)
                if frame:
                    extra += [{"text": f"📷 Look after step {done}:"}, frame]
    err = ENGINE.take_error()
    if err:
        return error_result(f"Route stopped early: {err}\n{route}" + note)
    if outcome == "replaced":
        return ok_result("Route was replaced by a newer motion command before it finished.\n" + route + note,
                         extra_content=extra or None)
    time.sleep(SETTLE_S)
    after = _grab_camera_frame(look_camera)
    if after:
        extra += [{"text": "📷 AFTER the route (camera caught up):"}, after]
    return ok_result(f"🛣️ Drove the {len(segs)}-segment route ({total:.1f}s), then stopped.\n{route}"
                     + skipped + note, extra_content=extra or None)

"""⚡ rover_async — a motion queue on top of the drive engine.

Every motion tool is non-blocking now (rover_move, rover_navigate return at once); this tool adds
explicit queue control: append legs behind the current motion, jump the queue, replace it, see
what is running, or clear it. All of it is the same engine (tools/_drive_engine.py), so legs flow
into each other without stops, the owner's STOP and the thinker switch apply to every frame, and
pose stays live while the rover drives.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from strands import tool

from ._drive_engine import ENGINE
from ._rover_common import error_result, ok_result

logger = logging.getLogger(__name__)

_MODES = {"normal": "queue", "urgent": "urgent", "interrupt": "replace"}


def _summary(st: Dict[str, Any]) -> str:
    cur = st.get("current")
    now = (f"current: linear={cur['linear']:+.2f} angular={cur['angular']:+.2f} "
           f"[{cur['label'] or '-'}] {cur['remaining_s']:.1f}s left") if cur else "current: none"
    return (f"⚡ {'MOVING' if st['moving'] else 'idle'} | {now} | queued={len(st['queued'])} "
            f"| plan left {st['plan_remaining_s']:.1f}s")


@tool
def rover_async(action: str = "status",
                steps: Optional[List[Dict[str, Any]]] = None,
                priority: str = "normal") -> Dict[str, Any]:
    """⚡ Motion queue control — line up legs while the rover drives.

    Returns AT ONCE. The rover keeps driving across your turns while you look, think and add
    the next leg. (rover_move and rover_navigate are non-blocking too; use this when you want
    to append to what is already running, or to inspect it.)

    Actions:
        queue   → add legs [{linear, angular, duration, speed?, pause?, label}, ...].
        status  → what is running and what is queued.
        stop    → clear everything and halt now.
        start   → no-op (kept for compatibility; the engine is always ready).

    Args:
        action: "queue" | "status" | "stop" | "start".
        steps: list of leg dicts (for action='queue').
        priority: "normal" (append after what is queued), "urgent" (start now, keep the rest
                  queued after it) or "interrupt" (replace everything with these legs).

    Returns:
        Dict with status, summary, and the engine state as JSON.
    """
    from .rover_motion import gate_refusal, previous_problem
    from .rover_navigate import build_segments

    action = (action or "status").lower().strip()

    if action == "stop":
        ok = ENGINE.stop("rover_async stop")
        return ok_result("⚡ Motion stopped, queue cleared.") if ok else \
            error_result("Stop frame failed to send (still retrying) — the rover may still be moving!")

    if action == "start":
        return ok_result("⚡ The drive engine is always ready.")

    if action == "queue":
        segs, problems = build_segments(steps)
        if problems:
            return error_result("rover_async: " + "; ".join(problems))
        moving = [s for s in segs if s.linear or s.angular]
        refusal = gate_refusal(moving[0].linear, moving[0].angular) if moving else ""
        if refusal:
            return error_result(refusal)
        note = previous_problem()
        mode = _MODES.get((priority or "normal").lower(), "queue")
        st = ENGINE.submit(segs, mode=mode)
        st.pop("gen", None)
        return ok_result(
            f"⚡ Queued {len(segs)} leg(s) [{', '.join(s.label for s in segs)}] @ {priority}. "
            f"{_summary(st)}. Returning now — the rover is moving; look, think and queue the next leg."
            + note,
            extra_content=[{"json": st}],
        )

    st = ENGINE.status()
    return ok_result(_summary(st), extra_content=[{"json": st}])

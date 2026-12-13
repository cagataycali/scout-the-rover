"""🛞 Drive engine — the one loop that holds the wheels.

Every agent motion tool (rover_move, rover_navigate, rover_async, rover_stop) hands its plan to
this engine and returns at once. A background thread streams /control at ``SCOUT_DRIVE_HZ``
(default 10) through ``tools._rover_common.sdk_post`` — so the owner's STOP and the thinker
switch still apply — and moves straight from one segment to the next without stopping between
them. The wheels stop once: when the plan runs out, on ``rover_stop``, or when a gate refuses.

* A new plan **replaces** the current one seamlessly (``mode="replace"``), or waits behind it
  (``mode="queue"``). The model can keep thinking, looking and talking while the rover drives.
* **Owner STOP latches.** A refused frame clears the whole plan, so the rover does not resume
  when the 5 s hold ends; the refusal is reported on the agent's next motion call.
* **Newest commander wins across processes.** Each plan stamps ``.memory/drive_lease.json``; an
  engine that sees a newer stamp from another process (another persona, the owner's joystick)
  drops its plan without sending a stop, so two drivers never fight over the wheels.
* Every tick feeds ``ACTION_STATE`` (the recorder's action stream) and the dead-reckoning pose.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

logger = logging.getLogger(__name__)

HZ = max(2.0, float(os.getenv("SCOUT_DRIVE_HZ", "10")))
STOP_FRAMES = 3                       # a stop is fire-and-forget over WebRTC: send it a few times
POST_TIMEOUT = float(os.getenv("SCOUT_DRIVE_POST_TIMEOUT_S", "1.5"))
MAX_SEGMENT_S = 10.0
MAX_SEGMENTS = 32

LEASE_FILE = Path(__file__).resolve().parent.parent / ".memory" / "drive_lease.json"


def _clamp(v: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(v)))


@dataclass
class Segment:
    linear: float
    angular: float
    duration: float
    label: str = ""

    @classmethod
    def make(cls, linear: float = 0.0, angular: float = 0.0, duration: float = 1.0,
             label: str = "") -> "Segment":
        return cls(_clamp(linear), _clamp(angular),
                   max(0.1, min(MAX_SEGMENT_S, float(duration))), str(label or "").strip()[:40])

    def describe(self) -> str:
        tag = f" [{self.label}]" if self.label else ""
        return f"linear={self.linear:+.2f} angular={self.angular:+.2f} {self.duration:.1f}s{tag}"


def write_lease(owner: str, path: Optional[Path] = None) -> float:
    """Claim the wheels for `owner` (any process). Returns the stamp written."""
    ts = time.time()
    path = path or LEASE_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"id": owner, "ts": ts}))
        os.replace(tmp, path)
    except Exception:
        pass
    return ts


def _default_post(linear: float, angular: float, lamp: Optional[int]) -> None:
    from ._rover_common import apply_turn_sign, sdk_post
    command: Dict[str, Any] = {"linear": linear, "angular": apply_turn_sign(angular)}
    if lamp is not None:
        command["lamp"] = 1 if lamp else 0
    resp = sdk_post("/control", json={"command": command}, timeout=POST_TIMEOUT)
    if resp.status_code != 200:
        raise RuntimeError(f"/control HTTP {resp.status_code}: {resp.text[:200]}")


def _default_action(linear: float, angular: float, lamp: Optional[int]) -> None:
    from ._recorder_engine import ACTION_STATE
    ACTION_STATE.set(linear, angular, lamp=float(lamp) if lamp is not None else None, source="agent")


def _default_pose(linear: float, angular: float, dt: float) -> None:
    from .rover_pose import integrate_move
    integrate_move(linear, angular, dt)


class DriveEngine:
    """Process-wide motion executive. Thread-safe; the loop thread starts on first use."""

    def __init__(self, post: Callable[[float, float, Optional[int]], None] = _default_post,
                 on_action: Callable[[float, float, Optional[int]], None] = _default_action,
                 on_pose: Callable[[float, float, float], None] = _default_pose,
                 hz: float = HZ, lease_file: Optional[Path] = LEASE_FILE,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self._post, self._on_action, self._on_pose = post, on_action, on_pose
        self._period = 1.0 / hz
        self._lease_file = lease_file
        self._clock, self._sleep = clock, sleep
        self._cv = threading.Condition()
        self._thread: Optional[threading.Thread] = None
        self._plan: Deque[Segment] = collections.deque()
        self._cur: Optional[Segment] = None
        self._seg_end = 0.0
        self._last_pose_t = 0.0
        self._stop_frames = 0
        self._lamp: Optional[int] = None
        self._gen = 0                      # bumps on every new plan / stop
        self._last_error = ""
        self._history: Deque[Dict[str, Any]] = collections.deque(maxlen=12)
        self._idle = threading.Event()
        self._idle.set()
        self._listeners: List[Callable[[str], None]] = []
        persona = os.getenv("SCOUT_PERSONA") or Path(sys.argv[0] or "agent").stem or "agent"
        self.owner = f"{persona}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self._lease_ts = 0.0
        self._lease_seen = (-1.0, "", 0.0)     # (mtime, id, ts) cache

    # ── public API ────────────────────────────────────────────────────────
    def submit(self, segments: List[Segment], mode: str = "replace") -> Dict[str, Any]:
        """Start (replace) or append (queue) a plan. Returns at once with the new status."""
        segs = [s for s in segments if isinstance(s, Segment)][:MAX_SEGMENTS]
        if not segs:
            raise ValueError("no segments")
        with self._cv:
            if mode == "replace":
                if self._cur is not None or self._plan:
                    self._note(self._cur, "replaced")
                self._plan.clear()
                self._cur = None
            elif mode == "urgent":
                if self._cur is not None:
                    self._note(self._cur, "replaced")
                    self._cur = None
                self._plan.extendleft(reversed(segs))
                segs = []
            self._plan.extend(segs)
            self._stop_frames = 0
            self._gen += 1
            self._idle.clear()
            self._lease_ts = write_lease(self.owner, self._lease_file) if self._lease_file else time.time()
            self._ensure_thread()
            self._cv.notify_all()
            gen = self._gen
        self._emit("moving")
        st = self.status()
        st["gen"] = gen
        return st

    def stop(self, reason: str = "stopped") -> bool:
        """Halt now: clear the plan and send stop frames (stop frames pass every gate).
        Returns False if the immediate stop frame could not be sent (the loop keeps trying)."""
        with self._cv:
            if self._cur is not None:
                self._note(self._cur, reason)
            for s in self._plan:
                self._note(s, reason, ran=0.0)
            self._plan.clear()
            self._cur = None
            self._stop_frames = STOP_FRAMES
            self._gen += 1
            self._ensure_thread()
            self._cv.notify_all()
        try:                                      # one frame right away, the loop repeats it
            self._post(0.0, 0.0, None)
            self._on_action(0.0, 0.0, None)
            return True
        except Exception as e:
            logger.warning("drive stop frame failed: %s", e)
            return False

    def set_lamp(self, on: bool) -> bool:
        """Switch the lamp. While driving it rides on the next frame; returns True if queued."""
        with self._cv:
            if self._cur is not None or self._plan:
                self._lamp = 1 if on else 0
                return True
        self._post(0.0, 0.0, 1 if on else 0)
        self._on_action(0.0, 0.0, 1 if on else 0)
        return False

    def take_error(self) -> str:
        """The last refusal/failure, once (so the next tool result can report it)."""
        with self._cv:
            err, self._last_error = self._last_error, ""
            return err

    def moving(self) -> bool:
        with self._cv:
            return self._cur is not None or bool(self._plan)

    def remaining_s(self) -> float:
        with self._cv:
            left = max(0.0, self._seg_end - self._clock()) if self._cur is not None else 0.0
            return left + sum(s.duration for s in self._plan)

    def wait_idle(self, timeout: float) -> bool:
        return self._idle.wait(max(0.0, timeout))

    def wait_plan(self, gen: int, timeout: float) -> str:
        """Block until plan `gen` finishes ("done") or something replaces it ("replaced")."""
        deadline = self._clock() + max(0.0, timeout)
        with self._cv:
            while True:
                if self._gen != gen:
                    return "replaced"
                if self._cur is None and not self._plan:
                    return "done"
                left = deadline - self._clock()
                if left <= 0:
                    return "timeout"
                self._cv.wait(min(left, 0.25))

    def status(self) -> Dict[str, Any]:
        with self._cv:
            cur = None
            if self._cur is not None:
                cur = {"linear": self._cur.linear, "angular": self._cur.angular,
                       "label": self._cur.label,
                       "remaining_s": round(max(0.0, self._seg_end - self._clock()), 2)}
            return {
                "moving": cur is not None or bool(self._plan),
                "current": cur,
                "queued": [s.describe() for s in self._plan],
                "plan_remaining_s": round((cur["remaining_s"] if cur else 0.0)
                                          + sum(s.duration for s in self._plan), 2),
                "last_error": self._last_error,
                "recent": list(self._history)[-5:],
            }

    def add_listener(self, fn: Callable[[str], None]) -> None:
        """fn("moving" | "idle") on plan start and when the wheels come to rest (any thread)."""
        self._listeners.append(fn)

    # ── internals ─────────────────────────────────────────────────────────
    def _emit(self, what: str) -> None:
        for fn in list(self._listeners):
            try:
                fn(what)
            except Exception as e:
                logger.warning("drive listener failed: %s", e)

    def _note(self, seg: Optional[Segment], outcome: str, ran: Optional[float] = None) -> None:
        if seg is None:
            return
        if ran is None:
            ran = max(0.0, seg.duration - max(0.0, self._seg_end - self._clock()))
        self._history.append({"segment": seg.describe(), "outcome": outcome, "ran_s": round(ran, 2)})

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="scout-drive", daemon=True)
            self._thread.start()

    def _lease_lost(self) -> str:
        """Id of a newer commander in another process, or ''."""
        if not self._lease_file:
            return ""
        try:
            mtime = self._lease_file.stat().st_mtime
            if mtime != self._lease_seen[0]:
                d = json.loads(self._lease_file.read_text())
                self._lease_seen = (mtime, str(d.get("id", "")), float(d.get("ts", 0.0)))
            _, who, ts = self._lease_seen
            if who and who != self.owner and ts > self._lease_ts:
                return who
        except Exception:
            pass
        return ""

    def _pose(self, seg: Segment, now: float) -> None:
        dt = now - self._last_pose_t
        self._last_pose_t = now
        if dt > 0:
            try:
                self._on_pose(seg.linear, seg.angular, min(dt, 1.0))
            except Exception:
                pass

    def _run(self) -> None:
        next_t = self._clock()
        while True:
            with self._cv:
                while self._cur is None and not self._plan and self._stop_frames <= 0:
                    if not self._idle.is_set():
                        self._idle.set()
                        self._cv.notify_all()
                        threading.Thread(target=self._emit, args=("idle",), daemon=True).start()
                    self._cv.wait()
                    next_t = self._clock()
                now = self._clock()
                if self._cur is not None and now >= self._seg_end:
                    self._pose(self._cur, self._seg_end)
                    self._note(self._cur, "done", ran=self._cur.duration)
                    self._cur = None
                if self._cur is None and self._plan:
                    self._cur = self._plan.popleft()
                    self._seg_end = now + self._cur.duration
                    self._last_pose_t = now
                if self._cur is None and self._stop_frames <= 0 and self._history \
                        and self._history[-1]["outcome"] == "done" and not self._idle.is_set():
                    self._stop_frames = STOP_FRAMES       # plan ran out: stop once
                seg, lamp = self._cur, self._lamp
                self._lamp = None
                gen = self._gen
            if seg is not None:
                who = self._lease_lost()
                if who:
                    with self._cv:
                        if self._gen == gen:
                            self._note(self._cur, f"yielded to {who.split(':')[0]}")
                            for s in self._plan:
                                self._note(s, "yielded", ran=0.0)
                            self._plan.clear()
                            self._cur = None
                            self._gen += 1
                            self._cv.notify_all()
                    logger.info("🛞 drive: yielded the wheels to %s", who)
                    continue
            lin, ang = (seg.linear, seg.angular) if seg is not None else (0.0, 0.0)
            try:
                self._post(lin, ang, lamp)
                self._on_action(lin, ang, lamp)
                if seg is not None:
                    with self._cv:
                        if self._cur is seg:
                            self._pose(seg, min(self._clock(), self._seg_end))
            except Exception as e:
                with self._cv:
                    self._last_error = str(e)
                    if self._gen == gen:              # never wipe a plan that arrived meanwhile
                        if self._cur is not None:
                            self._note(self._cur, "refused")
                        for s in self._plan:
                            self._note(s, "refused", ran=0.0)
                        self._plan.clear()
                        self._cur = None
                        self._gen += 1
                        self._stop_frames = STOP_FRAMES if seg is not None else self._stop_frames - 1
                    self._cv.notify_all()
                logger.warning("🛞 drive: %s", e)
            else:
                if seg is None:
                    with self._cv:
                        self._stop_frames -= 1
            next_t += self._period
            delay = next_t - self._clock()
            if delay > 0:
                self._sleep(delay)
            else:
                next_t = self._clock()


ENGINE = DriveEngine()

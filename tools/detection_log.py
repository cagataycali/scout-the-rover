"""👁️ Detection log: every detection Scout's camera models make, with the time of the frame.

The detector (yolo_detector.py, its own container) appends each result here; any process can
read it back by time. One SQLite file in .memory (shared by every container), WAL mode, one
writer. Rows:

    ts         capture time of the frame (epoch seconds, the media hub's stamp)
    cam        front | rear
    backend    yolo | locate
    n          number of boxes
    classes    ",chair,person,"  (sorted, unique; LIKE '%,person,%' finds a class)
    dets       JSON [{"cls", "conf", "xyxy"}, ...]
    latency_s  frame capture → detection done

A scene that does not change (same classes, every box within _MOVE_PX) is written once and
then only every HEARTBEAT_S, so a parked rover does not fill the disk; a reader carries each row
forward until the next one for that camera. Rows older than SCOUT_DETECTIONS_KEEP_DAYS are
pruned.

When an episode stops, the recorder calls export_episode(): the episode's detections go next to
its parquet as detections/episode_<NNNNNN>.jsonl, each row with the episode frame it falls on,
so the dataset carries them wherever it is copied.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

HEARTBEAT_S = 10.0
_MOVE_PX = 40.0                   # boxes that move less than this count as "the same scene"
KEEP_DAYS = float(os.getenv("SCOUT_DETECTIONS_KEEP_DAYS", "14"))

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS detections (
    ts        REAL NOT NULL,
    cam       TEXT NOT NULL,
    backend   TEXT,
    n         INTEGER NOT NULL,
    classes   TEXT NOT NULL,
    dets      TEXT NOT NULL,
    latency_s REAL
);
CREATE INDEX IF NOT EXISTS idx_det_ts ON detections(ts);
"""


_DEFAULT_DB = Path(__file__).resolve().parent.parent / ".memory" / "detections.sqlite"


def db_path() -> Path:
    p = Path(os.getenv("SCOUT_DETECTIONS_DB") or _DEFAULT_DB)
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _connect(path: Optional[Path] = None) -> sqlite3.Connection:
    c = sqlite3.connect(str(path or db_path()), timeout=10, check_same_thread=False)
    c.executescript(_SCHEMA)
    return c


def _classes(dets: List[dict]) -> str:
    names = sorted({str(d.get("cls", "?")) for d in dets})
    return "," + ",".join(names) + "," if names else ","


def _boxes(dets: List[dict]) -> List[Tuple[str, Tuple[float, ...]]]:
    return sorted((str(d.get("cls", "?")), tuple(float(v) for v in (d.get("xyxy") or [])[:4])) for d in dets)


def _same_scene(a: List[dict], b: List[dict]) -> bool:
    """Same classes, and each box (matched in order within its class) moved under _MOVE_PX."""
    ba, bb = _boxes(a), _boxes(b)
    if [c for c, _ in ba] != [c for c, _ in bb]:
        return False
    return all(len(x) == len(y) and all(abs(u - v) < _MOVE_PX for u, v in zip(x, y))
               for (_, x), (_, y) in zip(ba, bb))


class DetectionLog:
    """The writer side (one per detector process; thread-safe)."""

    def __init__(self, path: Optional[Path] = None, clock=time.time, heartbeat_s: float = HEARTBEAT_S,
                 keep_days: float = KEEP_DAYS):
        self._path = path
        self._clock = clock
        self._heartbeat = heartbeat_s
        self._keep_s = keep_days * 86400.0
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._last: Dict[str, Tuple[List[dict], float]] = {}  # cam -> (dets written, ts written)
        self._pruned = 0.0
        self.written = 0
        self.skipped = 0

    def _c(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = _connect(self._path)
        return self._conn

    def record(self, cam: str, ts: Optional[float], dets: List[dict], backend: str = "yolo") -> bool:
        """Log one detection result; False when it only repeated the scene (or failed)."""
        now = self._clock()
        ts = float(ts) if ts else now
        with self._lock:
            last = self._last.get(cam)
            if last and ts - last[1] < self._heartbeat and _same_scene(last[0], dets):
                self.skipped += 1
                return False
            try:
                c = self._c()
                c.execute("INSERT INTO detections(ts, cam, backend, n, classes, dets, latency_s) VALUES(?,?,?,?,?,?,?)",
                          (ts, cam, backend, len(dets), _classes(dets), json.dumps(dets, separators=(",", ":")),
                           round(max(0.0, now - ts), 3)))
                if now - self._pruned > 3600:
                    self._pruned = now
                    c.execute("DELETE FROM detections WHERE ts < ?", (now - self._keep_s,))
                c.commit()
            except Exception as e:
                print(f"👁️ detection log write failed: {e}", flush=True)
                return False
            self._last[cam] = (list(dets), ts)
            self.written += 1
            return True


def _rows(c: sqlite3.Connection, sql: str, args: tuple) -> List[dict]:
    out = []
    for ts, cam, backend, n, classes, dets, lat in c.execute(sql, args):
        out.append({"ts": ts, "cam": cam, "backend": backend, "n": n,
                    "classes": [x for x in classes.split(",") if x], "dets": json.loads(dets), "latency_s": lat})
    return out


def between(t0: float, t1: float, cam: Optional[str] = None, carry: bool = False,
            path: Optional[Path] = None) -> List[dict]:
    """Rows with t0 <= ts <= t1, oldest first. carry=True adds, per camera, the last row before
    t0 (the scene that was still in view at t0) when it is newer than t0 - HEARTBEAT_S - 1."""
    c = _connect(path)
    try:
        where, args = "ts >= ? AND ts <= ?", [t0, t1]
        if cam:
            where += " AND cam = ?"
            args.append(cam)
        rows = _rows(c, f"SELECT ts, cam, backend, n, classes, dets, latency_s FROM detections WHERE {where} ORDER BY ts",
                     tuple(args))
        if carry:
            cams = [cam] if cam else [r[0] for r in c.execute("SELECT DISTINCT cam FROM detections WHERE ts >= ? AND ts < ?",
                                                                (t0 - HEARTBEAT_S - 1, t0))]
            before = []
            for k in cams:
                before += _rows(c, "SELECT ts, cam, backend, n, classes, dets, latency_s FROM detections "
                                   "WHERE cam = ? AND ts < ? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                                (k, t0, t0 - HEARTBEAT_S - 1))
            rows = sorted(before, key=lambda r: r["ts"]) + rows
        return rows
    finally:
        c.close()


def last_seen(cls: str, since_s: float = 86400.0, path: Optional[Path] = None) -> Optional[dict]:
    """The most recent row that contains class `cls` within the last `since_s`."""
    c = _connect(path)
    try:
        rows = _rows(c, "SELECT ts, cam, backend, n, classes, dets, latency_s FROM detections "
                        "WHERE classes LIKE ? AND ts >= ? ORDER BY ts DESC LIMIT 1",
                     (f"%,{cls},%", time.time() - since_s))
        return rows[0] if rows else None
    finally:
        c.close()


def export_episode(dataset_root, episode_index: int, start_ts: float, stop_ts: float, fps: float,
                   path: Optional[Path] = None) -> Optional[Path]:
    """Write the episode's detections to <dataset_root>/detections/episode_<NNNNNN>.jsonl.

    One JSON row per detection: frame (episode frame index), t (seconds into the episode), ts
    (wall clock), cam, backend, dets. The scene already in view when the episode started comes
    first, on frame 0. Returns the file, or None when there was nothing to write.
    """
    try:
        rows = between(start_ts, stop_ts, carry=True, path=path)
    except Exception as e:
        print(f"👁️ detection export skipped: {e}", flush=True)
        return None
    if not rows:
        return None
    out = Path(dataset_root) / "detections" / f"episode_{int(episode_index):06d}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".jsonl.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            t = max(0.0, r["ts"] - start_ts)
            f.write(json.dumps({"frame": int(round(t * fps)), "t": round(t, 3), "ts": r["ts"], "cam": r["cam"],
                                "backend": r["backend"], "dets": r["dets"]}, separators=(",", ":")) + "\n")
    os.replace(tmp, out)
    return out

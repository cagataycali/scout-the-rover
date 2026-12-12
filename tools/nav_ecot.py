"""nav-ECoT stage A: measured-motion labels for scout's LeRobot episodes.

Scout's ECoT sidecars record what the agent *said*; this module computes what the rover
*did*, from the telemetry the recorder already logs, so later stages (depth, landmarks, VLM
narration) can only describe facts that the wheels and gyro confirm.

Per frame it writes:
  pose            odometry (x, y, yaw) in the episode's start frame (x forward, y left)
  v, w            measured forward speed (m/s, signed) and yaw rate (rad/s, + = left)
  move            measured motion over the next MOVE_HORIZON_S: speed class × turn class,
                  plus a short language primitive ("forward slow, slight left")
  waypoints       robot-frame (x, y, yaw) at +0.5 s … +4.0 s (8 points, 2 Hz), with a mask
  cmd_executed    whether a non-zero command produced wheel motion within the lag window
Per episode: distance, net displacement, rotation, moving share, command→wheel lag, and
hindsight point goals. Mirroring (left↔right) for augmentation is `mirror_frame_labels` +
`mirror_state_action`.

Calibration (fitted from 33,493 thinker frames, 2026-09-17 … 10-27; see CALIBRATION):
  * SDK `speed` is km/h and equals 0.01696 × wheel rpm exactly (corr 1.000) → wheel radius
    ≈ 4.5 cm, top speed ≈ 0.67 m/s. Positive rpm = forward. Front/rear rpm are identical
    per side, so there is one left and one right reading.
  * gyro.z is yaw in deg/s (gravity is on accel.z), + = counter-clockwise (left), matching
    the action convention (+angular = left). The compass `orientation.deg` is unusable
    indoors (corr −0.28 with turning), so heading comes from the gyro.
  * effective skid-steer track ≈ 0.205 m (median of wheel-Δv / gyro yaw; IQR 0.16–0.30),
    used only when the gyro sample is missing. Provisional until a tape-measured spin test.

Usage:
  python -m tools.nav_ecot label datasets/<repo>/<agent> [--out DIR]
  python -m tools.nav_ecot label-all datasets/            # every LeRobot root below
Writes <out>/nav_ecot/frames.parquet, episodes.jsonl and summary.json (default out = root).
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# ── calibration ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Calibration:
    kmh_per_rpm: float = 0.01696      # SDK speed (km/h) per wheel rpm
    track_m: float = 0.205            # effective skid-steer track (wheel-yaw fallback)
    gyro_deg_s: bool = True           # gyro.z units
    fps: float = 10.0

    @property
    def mps_per_rpm(self) -> float:
        return self.kmh_per_rpm / 3.6


CALIBRATION = Calibration()

# observation.state indices (tools/_recorder_engine.py STATE_NAMES)
I_SPEED, I_ANG_CMD, I_ORIENT = 0, 1, 3
I_GYRO = (15, 16, 17)
I_ACCEL = (12, 13, 14)
I_RPM_FL, I_RPM_FR, I_RPM_RL, I_RPM_RR = 21, 22, 23, 24
I_LAMP = 9
I_MAG_Y = 19

MOVE_HORIZON_S = 1.5
WAYPOINT_DT_S = 0.5
N_WAYPOINTS = 8
MOVING_MPS = 0.03          # below this the rover counts as stopped
SPIN_DEG = 15.0            # stopped but turned more than this → rotate in place
MAX_LAG_FRAMES = 20        # command→wheel lag search window (2 s)


# ── odometry ────────────────────────────────────────────────────────────────
def wheel_speeds(state: np.ndarray, cal: Calibration = CALIBRATION) -> Tuple[np.ndarray, np.ndarray]:
    """Left/right wheel ground speed (m/s, signed) from per-wheel rpm (front/rear averaged)."""
    left = (state[:, I_RPM_FL] + state[:, I_RPM_RL]) / 2.0
    right = (state[:, I_RPM_FR] + state[:, I_RPM_RR]) / 2.0
    return left * cal.mps_per_rpm, right * cal.mps_per_rpm


def gyro_bias(state: np.ndarray, still: np.ndarray) -> float:
    """Median gyro.z while the wheels are still (deg/s); 0 when there is no still frame."""
    gz = state[still, I_GYRO[2]]
    gz = gz[np.isfinite(gz)]
    return float(np.median(gz)) if gz.size >= 5 else 0.0


def integrate_odometry(state: np.ndarray, cal: Calibration = CALIBRATION) -> Dict[str, np.ndarray]:
    """Dead-reckon one episode. Returns v (m/s), w (rad/s), x, y, yaw (start frame)."""
    n = len(state)
    vl, vr = wheel_speeds(state, cal)
    v = (vl + vr) / 2.0
    still = (np.abs(vl) < 1e-6) & (np.abs(vr) < 1e-6)
    gz = state[:, I_GYRO[2]].astype(np.float64) - gyro_bias(state, still)
    w_gyro = np.deg2rad(gz) if cal.gyro_deg_s else gz
    w_wheel = (vr - vl) / cal.track_m
    has_gyro = np.any(state[:, list(I_GYRO)] != 0, axis=1)
    w = np.where(has_gyro, w_gyro, w_wheel)
    w = np.where(still & (np.abs(w) < np.deg2rad(3.0)), 0.0, w)   # gyro noise while parked
    dt = 1.0 / cal.fps
    x = np.zeros(n); y = np.zeros(n); yaw = np.zeros(n)
    for i in range(1, n):
        yaw_mid = yaw[i - 1] + 0.5 * w[i - 1] * dt          # midpoint (2nd order) integration
        x[i] = x[i - 1] + v[i - 1] * math.cos(yaw_mid) * dt
        y[i] = y[i - 1] + v[i - 1] * math.sin(yaw_mid) * dt
        yaw[i] = yaw[i - 1] + w[i - 1] * dt
    return {"v": v, "w": w, "x": x, "y": y, "yaw": yaw}


def to_robot_frame(x0: float, y0: float, yaw0: float, x: np.ndarray, y: np.ndarray, yaw: np.ndarray):
    dx, dy = x - x0, y - y0
    c, s = math.cos(-yaw0), math.sin(-yaw0)
    return c * dx - s * dy, s * dx + c * dy, _wrap(yaw - yaw0)


def _wrap(a):
    return (np.asarray(a) + np.pi) % (2 * np.pi) - np.pi


# ── motion primitives ───────────────────────────────────────────────────────
def speed_class(v_mean: float) -> str:
    if abs(v_mean) < MOVING_MPS:
        return "stop"
    if v_mean < 0:
        return "reverse"
    return "slow" if v_mean < 0.25 else "fast"


def turn_class(dyaw_deg: float) -> str:
    a = abs(dyaw_deg)
    side = "left" if dyaw_deg > 0 else "right"
    if a < 10:
        return "straight"
    if a < 30:
        return f"slight {side}"
    if a < 75:
        return side
    return f"sharp {side}"


def move_primitive(v_mean: float, dyaw_deg: float) -> Tuple[str, str, str]:
    """(speed_class, turn_class, language) for the measured motion over the horizon."""
    sc = speed_class(v_mean)
    if sc == "stop":
        if abs(dyaw_deg) >= SPIN_DEG:
            side = "left" if dyaw_deg > 0 else "right"
            return sc, f"spin {side}", f"rotate in place {side}"
        return sc, "straight", "stop"
    tc = turn_class(dyaw_deg)
    verb = {"slow": "forward slow", "fast": "forward fast", "reverse": "reverse"}[sc]
    return sc, tc, verb if tc == "straight" else f"{verb}, {tc}"


# ── command execution / lag ─────────────────────────────────────────────────
def command_lag_frames(action: np.ndarray, v: np.ndarray, w: np.ndarray) -> Optional[int]:
    """Frames between commands and measured response (cross-correlation of |cmd| and |motion|)."""
    cmd = np.abs(action[:, 0]) + np.abs(action[:, 1])
    resp = np.abs(v) / 0.67 + np.abs(w) / 2.0
    if (cmd > 0).sum() < 5 or (resp > 0).sum() < 5:
        return None
    scores = []
    for lag in range(0, MAX_LAG_FRAMES + 1):
        a, b = cmd[: len(cmd) - lag], resp[lag:]
        scores.append(float(np.dot(a, b)) / max(1, len(a)))
    return int(np.argmax(scores))


def executed_mask(action: np.ndarray, v: np.ndarray, w: np.ndarray, lag: int) -> np.ndarray:
    """For each frame with a non-zero command: did the wheels move within lag+5 frames after it?"""
    n = len(action)
    moving = (np.abs(v) >= MOVING_MPS) | (np.abs(w) >= np.deg2rad(10))
    out = np.full(n, np.nan)
    cmd = (np.abs(action[:, 0]) + np.abs(action[:, 1])) > 0
    win = lag + 5
    csum = np.concatenate([[0], np.cumsum(moving)])
    for i in np.where(cmd)[0]:
        j = min(n, i + win + 1)
        out[i] = 1.0 if csum[j] - csum[i] > 0 else 0.0
    return out


# ── per-episode labelling ───────────────────────────────────────────────────
def label_episode(ep: pd.DataFrame, cal: Calibration = CALIBRATION) -> Tuple[pd.DataFrame, dict]:
    ep = ep.sort_values("frame_index").reset_index(drop=True)
    state = np.stack(ep["observation.state"].to_numpy()).astype(np.float64)
    action = np.stack(ep["action"].to_numpy()).astype(np.float64)
    n = len(ep)
    od = integrate_odometry(state, cal)
    v, w, x, y, yaw = od["v"], od["w"], od["x"], od["y"], od["yaw"]

    h = max(1, int(round(MOVE_HORIZON_S * cal.fps)))
    k = int(round(WAYPOINT_DT_S * cal.fps))
    rows = []
    for i in range(n):
        j = min(n - 1, i + h)
        seg = slice(i, max(i + 1, j))
        v_mean = float(np.mean(v[seg]))
        dyaw = float(np.rad2deg(_wrap(yaw[j] - yaw[i])))
        sc, tc, lang = move_primitive(v_mean, dyaw)
        idx = np.array([i + k * (m + 1) for m in range(N_WAYPOINTS)])
        mask = idx < n
        idx_c = np.minimum(idx, n - 1)
        wx, wy, wyaw = to_robot_frame(x[i], y[i], yaw[i], x[idx_c], y[idx_c], yaw[idx_c])
        rows.append({
            "episode_index": int(ep["episode_index"].iloc[i]),
            "frame_index": int(ep["frame_index"].iloc[i]),
            "timestamp": float(ep["timestamp"].iloc[i]),
            "odom.x": x[i], "odom.y": y[i], "odom.yaw": yaw[i],
            "meas.v": v[i], "meas.w": w[i],
            "move.speed": sc, "move.turn": tc, "move.text": lang,
            "move.v_mean": v_mean, "move.dyaw_deg": dyaw,
            "waypoints": np.stack([wx, wy, wyaw], axis=1).astype(np.float32).ravel().tolist(),
            "waypoints.mask": mask.tolist(),
            "cmd.linear": action[i, 0], "cmd.angular": action[i, 1],
        })
    fr = pd.DataFrame(rows)
    lag = command_lag_frames(action, v, w)
    fr["cmd.executed"] = executed_mask(action, v, w, lag if lag is not None else 9)

    dist = float(np.sum(np.abs(v)) / cal.fps)
    disp = float(math.hypot(x[-1], y[-1]))
    rot = float(np.rad2deg(np.sum(np.abs(w)) / cal.fps))
    goals = hindsight_goals(x, y, yaw, cal)
    lamp_bad = int(np.sum((state[:, I_LAMP] != 0) & (state[:, I_LAMP] != 1)))
    ex = fr["cmd.executed"].dropna()
    summ = {
        "episode_index": int(ep["episode_index"].iloc[0]),
        "frames": n, "seconds": n / cal.fps,
        "distance_m": round(dist, 3), "displacement_m": round(disp, 3),
        "rotation_deg": round(rot, 1),
        "moving_share": round(float(np.mean((np.abs(v) >= MOVING_MPS) | (np.abs(w) >= np.deg2rad(10)))), 3),
        "cmd_frames": int(((np.abs(action) > 0).any(axis=1)).sum()),
        "cmd_executed_share": round(float(ex.mean()), 3) if len(ex) else None,
        "cmd_lag_ms": None if lag is None else int(lag * 1000 / cal.fps),
        "end_pose": [round(x[-1], 3), round(y[-1], 3), round(float(yaw[-1]), 3)],
        "hindsight_goals": goals,
        "data_issues": {"lamp_state_corrupt_frames": lamp_bad},
        "move_histogram": fr["move.text"].value_counts().to_dict(),
    }
    return fr, summ


def hindsight_goals(x, y, yaw, cal: Calibration = CALIBRATION, min_disp=0.3, max_goals=4) -> List[dict]:
    """Point goals relabelled from the episode's own future: (start frame, goal frame, goal in the
    start frame's robot frame). Picks starts every 2 s, goal = the farthest later pose ≥ min_disp."""
    out = []
    n = len(x)
    step = int(2 * cal.fps)
    for i in range(0, n, step):
        gx, gy, gyaw = to_robot_frame(x[i], y[i], yaw[i], x[i:], y[i:], yaw[i:])
        d = np.hypot(gx, gy)
        j = int(np.argmax(d))
        if d[j] >= min_disp:
            out.append({"from_frame": i, "to_frame": i + j,
                        "goal_xy": [round(float(gx[j]), 3), round(float(gy[j]), 3)],
                        "goal_yaw": round(float(gyaw[j]), 3), "distance_m": round(float(d[j]), 3)})
        if len(out) >= max_goals:
            break
    return out


# ── mirroring (augmentation) ────────────────────────────────────────────────
_SWAP = {"left": "right", "right": "left"}


def mirror_text(t: str) -> str:
    return " ".join(_SWAP.get(wd, wd) for wd in t.split(" ")) if isinstance(t, str) else t


def mirror_state_action(state: np.ndarray, action: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Left↔right mirror of one frame's 27-d state and 2-d action (images must be flipped too).
    Negates angular velocity, yaw-rate/roll axes and lateral accel; swaps left/right wheels."""
    s = np.array(state, dtype=np.float64, copy=True)
    a = np.array(action, dtype=np.float64, copy=True)
    a[..., 1] = -a[..., 1]
    s[..., I_ANG_CMD] = -s[..., I_ANG_CMD]
    s[..., I_ACCEL[1]] = -s[..., I_ACCEL[1]]          # lateral accel
    s[..., I_GYRO[0]] = -s[..., I_GYRO[0]]            # roll rate
    s[..., I_GYRO[2]] = -s[..., I_GYRO[2]]            # yaw rate
    fl, fr = s[..., I_RPM_FL].copy(), s[..., I_RPM_FR].copy()
    rl, rr = s[..., I_RPM_RL].copy(), s[..., I_RPM_RR].copy()
    s[..., I_RPM_FL], s[..., I_RPM_FR], s[..., I_RPM_RL], s[..., I_RPM_RR] = fr, fl, rr, rl
    s[..., I_MAG_Y] = -s[..., I_MAG_Y]                # lateral magnetic field
    s[..., I_ORIENT] = (360.0 - s[..., I_ORIENT]) % 360.0   # compass heading reflects (h → 360 − h)
    return s, a


def mirror_frame_labels(row: dict) -> dict:
    """Mirror one label row from frames.parquet (y, yaw, w and turn words flip)."""
    r = dict(row)
    for key in ("odom.y", "odom.yaw", "meas.w", "move.dyaw_deg", "cmd.angular"):
        if key in r and r[key] is not None:
            r[key] = -r[key]
    wp = np.asarray(r.get("waypoints", []), dtype=np.float32).reshape(-1, 3)
    if wp.size:
        wp[:, 1] *= -1; wp[:, 2] *= -1
        r["waypoints"] = wp.ravel().tolist()
    for key in ("move.turn", "move.text"):
        r[key] = mirror_text(r.get(key))
    return r


# ── dataset I/O ─────────────────────────────────────────────────────────────
def load_frames(root: Path) -> pd.DataFrame:
    files = sorted(glob.glob(str(root / "data" / "**" / "*.parquet"), recursive=True))
    if not files:
        raise FileNotFoundError(f"no data/**/*.parquet under {root}")
    cols = ["observation.state", "action", "timestamp", "frame_index", "episode_index"]
    return pd.concat([pd.read_parquet(f, columns=cols) for f in files], ignore_index=True)


def label_dataset(root: Path, out: Optional[Path] = None, cal: Calibration = CALIBRATION) -> dict:
    root = Path(root)
    info = json.loads((root / "meta" / "info.json").read_text())
    cal = Calibration(**{**asdict(cal), "fps": float(info.get("fps", cal.fps))})
    df = load_frames(root)
    out_dir = Path(out or root) / "nav_ecot"
    out_dir.mkdir(parents=True, exist_ok=True)
    frames, eps = [], []
    for _, ep in df.groupby("episode_index", sort=True):
        fr, summ = label_episode(ep, cal)
        frames.append(fr); eps.append(summ)
    allf = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    allf.to_parquet(out_dir / "frames.parquet", index=False)
    with open(out_dir / "episodes.jsonl", "w") as f:
        for e in eps:
            f.write(json.dumps(e) + "\n")
    lags = [e["cmd_lag_ms"] for e in eps if e["cmd_lag_ms"] is not None]
    ex = [e["cmd_executed_share"] for e in eps if e["cmd_executed_share"] is not None]
    summary = {
        "dataset": str(root), "episodes": len(eps), "frames": int(len(allf)),
        "hours": round(len(allf) / cal.fps / 3600, 3),
        "moving_hours": round(float(sum(e["moving_share"] * e["seconds"] for e in eps)) / 3600, 3),
        "distance_m": round(sum(e["distance_m"] for e in eps), 1),
        "rotation_deg": round(sum(e["rotation_deg"] for e in eps), 0),
        "cmd_lag_ms_median": None if not lags else int(np.median(lags)),
        "cmd_lag_ms_p90": None if not lags else int(np.percentile(lags, 90)),
        "cmd_executed_share_mean": None if not ex else round(float(np.mean(ex)), 3),
        "hindsight_goals": sum(len(e["hindsight_goals"]) for e in eps),
        "move_histogram": allf["move.text"].value_counts().to_dict() if len(allf) else {},
        "lamp_state_corrupt_frames": sum(e["data_issues"]["lamp_state_corrupt_frames"] for e in eps),
        "calibration": asdict(cal),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def find_roots(base: Path) -> List[Path]:
    return sorted(p.parent.parent for p in Path(base).glob("**/meta/info.json")
                  if json.loads(p.read_text()).get("total_frames", 0) > 0)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.nav_ecot", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("label", help="label one LeRobot dataset root")
    a.add_argument("root"); a.add_argument("--out")
    b = sub.add_parser("label-all", help="label every non-empty LeRobot root below a folder")
    b.add_argument("base"); b.add_argument("--out", help="mirror outputs under this folder")
    args = ap.parse_args(argv)
    if args.cmd == "label":
        print(json.dumps(label_dataset(Path(args.root), Path(args.out) if args.out else None), indent=2))
        return 0
    base = Path(args.base)
    for root in find_roots(base):
        out = Path(args.out) / root.relative_to(base) if args.out else None
        s = label_dataset(root, out)
        print(f"{root.relative_to(base)}: {s['episodes']} eps, {s['hours']} h "
              f"(moving {s['moving_hours']} h), {s['distance_m']} m, lag p50 {s['cmd_lag_ms_median']} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())

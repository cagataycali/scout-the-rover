"""nav-ECoT stage A: odometry, motion primitives, waypoints, mirroring."""
import math

import numpy as np
import pandas as pd

from tools import nav_ecot as ne

CAL = ne.CALIBRATION


def _episode(n, rpm_l, rpm_r, gz_deg_s, action=(0.0, 0.0)):
    st = np.zeros((n, 27)); st[:, 14] = 1.0
    st[:, ne.I_RPM_FL] = st[:, ne.I_RPM_RL] = rpm_l
    st[:, ne.I_RPM_FR] = st[:, ne.I_RPM_RR] = rpm_r
    st[:, ne.I_GYRO[2]] = gz_deg_s
    st[:, 0] = np.abs((rpm_l + rpm_r) / 2) * CAL.kmh_per_rpm
    return pd.DataFrame({
        "observation.state": list(st), "action": [np.array(action, dtype=float)] * n,
        "timestamp": np.arange(n) / 10.0, "frame_index": np.arange(n), "episode_index": 0,
    })


def test_straight_drive_distance_and_primitive():
    rpm = 0.5 / CAL.mps_per_rpm                     # 0.5 m/s
    fr, summ = ne.label_episode(_episode(50, rpm, rpm, 0.0, (0.6, 0.0)))
    assert abs(summ["distance_m"] - 2.5) < 0.06         # 50 frames × 0.1 s × 0.5 m/s
    assert abs(fr["odom.y"].iloc[-1]) < 1e-6
    assert fr["move.text"].iloc[0] == "forward fast"
    wp = np.array(fr["waypoints"].iloc[0]).reshape(-1, 3)
    assert np.allclose(wp[:, 0], 0.25 * np.arange(1, 9), atol=1e-3)    # 0.5 m/s × 0.5 s steps
    assert summ["cmd_executed_share"] == 1.0


def test_spin_left_in_place():
    fr, summ = ne.label_episode(_episode(30, -40, 40, 90.0))      # +90 deg/s, wheels opposite
    assert fr["move.text"].iloc[0] == "rotate in place left"
    assert abs(math.degrees(fr["odom.yaw"].iloc[-1]) - 261) < 2      # 29 steps × 9°
    assert summ["distance_m"] < 0.01


def test_command_not_executed_is_flagged():
    fr, summ = ne.label_episode(_episode(40, 0, 0, 0.0, (0.5, 0.0)))
    assert summ["cmd_executed_share"] == 0.0
    assert fr["move.text"].iloc[0] == "stop"


def test_mirroring_is_an_involution_and_flips_turns():
    rng = np.random.default_rng(0)
    s, a = rng.normal(size=27), rng.normal(size=2)
    s[ne.I_ORIENT] = 30.0
    s2, a2 = ne.mirror_state_action(*ne.mirror_state_action(s, a))
    assert np.allclose(s, s2) and np.allclose(a, a2)
    m, ma = ne.mirror_state_action(s, a)
    assert ma[1] == -a[1] and m[ne.I_RPM_FL] == s[ne.I_RPM_FR] and m[ne.I_GYRO[2]] == -s[ne.I_GYRO[2]]
    row = {"move.text": "forward slow, slight left", "move.turn": "slight left", "odom.y": 1.0,
           "waypoints": [1.0, 0.2, 0.1] * 8}
    mr = ne.mirror_frame_labels(row)
    assert mr["move.text"] == "forward slow, slight right" and mr["odom.y"] == -1.0
    assert np.allclose(np.array(mr["waypoints"]).reshape(-1, 3)[:, 1], -0.2)


def test_hindsight_goal_points_at_future_pose():
    rpm = 0.3 / CAL.mps_per_rpm
    _, summ = ne.label_episode(_episode(40, rpm, rpm, 0.0))
    g = summ["hindsight_goals"][0]
    assert g["from_frame"] == 0 and g["goal_xy"][0] > 1.0 and abs(g["goal_xy"][1]) < 1e-6

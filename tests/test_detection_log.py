"""The detection log: every detection stored with the frame's time, and exported per episode."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import detection_log as dl  # noqa: E402

PERSON = {"cls": "person", "conf": 0.9, "xyxy": [100.0, 50.0, 300.0, 400.0]}
CHAIR = {"cls": "chair", "conf": 0.6, "xyxy": [400.0, 200.0, 520.0, 380.0]}


class _Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def test_every_change_is_logged_with_its_frame_time_and_a_still_scene_only_on_heartbeat(tmp_path):
    db = tmp_path / "det.sqlite"
    clk = _Clock(1000.5)
    log = dl.DetectionLog(path=db, clock=clk)
    assert log.record("front", 1000.0, [PERSON]) is True
    assert log.record("front", 1000.4, [dict(PERSON, xyxy=[105.0, 52.0, 302.0, 401.0])]) is False   # same scene
    assert log.record("rear", 1000.4, []) is True                                               # other camera
    assert log.record("front", 1000.8, [PERSON, CHAIR]) is True                                 # a chair came in
    assert log.record("front", 1005.0, [PERSON, CHAIR]) is False
    assert log.record("front", 1011.0, [PERSON, CHAIR]) is True                                 # heartbeat
    rows = dl.between(999.0, 1020.0, path=db)
    assert [(r["ts"], r["cam"], r["n"]) for r in rows] == [
        (1000.0, "front", 1), (1000.4, "rear", 0), (1000.8, "front", 2), (1011.0, "front", 2)]
    assert rows[2]["classes"] == ["chair", "person"] and rows[2]["dets"][1]["cls"] == "chair"
    assert rows[0]["latency_s"] == 0.5
    assert dl.between(999.0, 1020.0, cam="rear", path=db)[0]["n"] == 0
    assert (log.written, log.skipped) == (4, 2)


def test_last_seen_finds_a_class_by_name(tmp_path, monkeypatch):
    db = tmp_path / "det.sqlite"
    log = dl.DetectionLog(path=db)
    now = dl.time.time()
    log.record("front", now - 30, [CHAIR])
    log.record("front", now - 10, [PERSON])
    hit = dl.last_seen("chair", path=db)
    assert hit and hit["ts"] == now - 30
    assert dl.last_seen("dog", path=db) is None
    assert dl.last_seen("chai", path=db) is None                       # whole names only


def test_an_episode_gets_its_detections_on_its_own_frames(tmp_path):
    db = tmp_path / "det.sqlite"
    log = dl.DetectionLog(path=db, clock=_Clock(2000.0))
    log.record("front", 1995.0, [CHAIR])               # already in view when the episode starts
    log.record("front", 2001.5, [CHAIR, PERSON])
    log.record("rear", 2003.0, [])
    log.record("front", 2020.0, [PERSON])              # after the episode
    out = dl.export_episode(tmp_path / "ds", 7, start_ts=2000.0, stop_ts=2010.0, fps=10.0, path=db)
    assert out == tmp_path / "ds" / "detections" / "episode_000007.jsonl"
    rows = [json.loads(x) for x in out.read_text().splitlines()]
    assert [(r["frame"], r["cam"], [d["cls"] for d in r["dets"]]) for r in rows] == [
        (0, "front", ["chair"]), (15, "front", ["chair", "person"]), (30, "rear", [])]
    assert rows[1]["t"] == 1.5 and rows[1]["ts"] == 2001.5
    assert dl.export_episode(tmp_path / "ds", 8, 3000.0, 3010.0, 10.0, path=db) is None   # nothing seen


def test_old_rows_are_pruned(tmp_path):
    db = tmp_path / "det.sqlite"
    clk = _Clock(10 * 86400.0)
    log = dl.DetectionLog(path=db, clock=clk, keep_days=1)
    log._pruned = clk.t                                # pretend a prune just ran
    log.record("front", clk.t - 3 * 86400, [PERSON])
    clk.t += 4000                                      # an hour later: the next write prunes
    log.record("front", clk.t, [CHAIR])
    assert [r["n"] for r in dl.between(0, clk.t + 1, path=db)] == [1]
    assert dl.between(0, clk.t + 1, path=db)[0]["classes"] == ["chair"]

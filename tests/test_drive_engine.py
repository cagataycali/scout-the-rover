"""The drive engine: non-blocking motion with seamless replacement, one stop at the end,
latching refusals and newest-commander-wins across processes. No rover: /control is a fake."""
import json
import threading
import time

import pytest

from tools._drive_engine import DriveEngine, Segment, write_lease
import tools._drive_engine as de


class FakeRover:
    def __init__(self, refuse_moving: str = ""):
        self.frames = []
        self.lock = threading.Lock()
        self.refuse_moving = refuse_moving

    def post(self, linear, angular, lamp):
        if self.refuse_moving and (linear or angular):
            raise RuntimeError(self.refuse_moving)
        with self.lock:
            self.frames.append((round(linear, 2), round(angular, 2), lamp))

    def moving_runs(self):
        """Collapse the frame log into runs of identical commands."""
        runs = []
        for f in self.frames:
            key = f[:2]
            if not runs or runs[-1] != key:
                runs.append(key)
        return runs


def _engine(rover, tmp_path, hz=50.0):
    return DriveEngine(post=rover.post, on_action=lambda *a: None, on_pose=lambda *a: None,
                       hz=hz, lease_file=tmp_path / "drive_lease.json")


def test_submit_returns_at_once_then_drives_and_stops_once(tmp_path):
    rover = FakeRover()
    eng = _engine(rover, tmp_path)
    t0 = time.monotonic()
    st = eng.submit([Segment.make(0.6, 0.0, 0.3)])
    assert time.monotonic() - t0 < 0.1 and st["moving"]
    assert eng.wait_idle(2.0)
    runs = rover.moving_runs()
    assert runs[0] == (0.6, 0.0) and runs[-1] == (0.0, 0.0) and len(runs) == 2
    stops = [f for f in rover.frames if f[:2] == (0.0, 0.0)]
    assert len(stops) == de.STOP_FRAMES


def test_replace_has_no_stop_in_between(tmp_path):
    rover = FakeRover()
    eng = _engine(rover, tmp_path)
    eng.submit([Segment.make(0.5, 0.0, 1.0)])
    time.sleep(0.1)
    eng.submit([Segment.make(0.0, 0.7, 0.2)], mode="replace")
    assert eng.wait_idle(2.0)
    assert rover.moving_runs() == [(0.5, 0.0), (0.0, 0.7), (0.0, 0.0)]


def test_queue_flows_segment_to_segment(tmp_path):
    rover = FakeRover()
    eng = _engine(rover, tmp_path)
    eng.submit([Segment.make(0.4, 0.0, 0.15), Segment.make(0.4, 0.5, 0.15)])
    eng.submit([Segment.make(-0.3, 0.0, 0.15)], mode="queue")
    assert eng.status()["queued"]
    assert eng.wait_idle(2.0)
    assert rover.moving_runs() == [(0.4, 0.0), (0.4, 0.5), (-0.3, 0.0), (0.0, 0.0)]


def test_refusal_clears_the_plan_and_is_reported_once(tmp_path):
    rover = FakeRover(refuse_moving="owner pressed STOP")
    eng = _engine(rover, tmp_path)
    eng.submit([Segment.make(0.8, 0.0, 1.0), Segment.make(0.8, 0.0, 1.0)])
    assert eng.wait_idle(1.0)                        # did not keep trying for 2 s
    assert not eng.moving()
    assert "owner pressed STOP" in eng.take_error()
    assert eng.take_error() == ""
    assert rover.frames and all(f[:2] == (0.0, 0.0) for f in rover.frames)   # only stop frames went out
    assert any(h["outcome"] == "refused" for h in eng.status()["recent"])


def test_stop_halts_now(tmp_path):
    rover = FakeRover()
    eng = _engine(rover, tmp_path)
    eng.submit([Segment.make(0.9, 0.0, 5.0)])
    time.sleep(0.1)
    assert eng.stop("test")
    assert eng.wait_idle(1.0)
    assert rover.frames[-1][:2] == (0.0, 0.0)
    assert not eng.moving()


def test_newer_commander_in_another_process_wins(tmp_path):
    rover = FakeRover()
    eng = _engine(rover, tmp_path)
    eng.submit([Segment.make(0.7, 0.0, 3.0)])
    time.sleep(0.1)
    de_lease = tmp_path / "drive_lease.json"
    de_lease.write_text(json.dumps({"id": "owner:joystick", "ts": time.time() + 1}))
    assert eng.wait_idle(1.0)
    assert any("yielded to owner" in h["outcome"] for h in eng.status()["recent"])
    assert all(f[:2] != (0.0, 0.0) for f in rover.frames)    # yields without a stop: the owner drives


def test_wait_plan_reports_done_and_replaced(tmp_path):
    rover = FakeRover()
    eng = _engine(rover, tmp_path)
    gen = eng.submit([Segment.make(0.3, 0.0, 0.2)])["gen"]
    assert eng.wait_plan(gen, 2.0) == "done"
    gen = eng.submit([Segment.make(0.3, 0.0, 2.0)])["gen"]
    threading.Timer(0.1, lambda: eng.submit([Segment.make(0.0, 0.3, 0.1)])).start()
    assert eng.wait_plan(gen, 2.0) == "replaced"
    eng.wait_idle(2.0)


def test_lamp_rides_on_a_driving_frame(tmp_path):
    rover = FakeRover()
    eng = _engine(rover, tmp_path)
    eng.submit([Segment.make(0.5, 0.0, 0.3)])
    assert eng.set_lamp(True) is True
    assert eng.wait_idle(2.0)
    assert any(f == (0.5, 0.0, 1) for f in rover.frames)


def test_segment_clamps():
    s = Segment.make(3, -3, 99, "x" * 99)
    assert (s.linear, s.angular, s.duration) == (1.0, -1.0, 10.0) and len(s.label) == 40


def test_rover_move_refuses_during_owner_stop_without_driving(monkeypatch):
    pytest.importorskip("strands")
    import tools.rover_motion as rm
    calls = []
    monkeypatch.setattr(rm, "estop_remaining", lambda: 4.0)
    monkeypatch.setattr(rm.ENGINE, "submit", lambda *a, **k: calls.append(a))
    res = rm.rover_move(linear=0.8, duration=2)
    assert res["status"] == "error" and "STOP" in res["content"][0]["text"] and not calls


def test_rover_move_returns_immediately(monkeypatch, tmp_path):
    pytest.importorskip("strands")
    import tools.rover_motion as rm
    rover = FakeRover()
    eng = _engine(rover, tmp_path)
    monkeypatch.setattr(rm, "ENGINE", eng)
    monkeypatch.setattr(rm, "estop_remaining", lambda: 0.0)
    t0 = time.monotonic()
    res = rm.rover_move(linear=0.6, angular=0.2, duration=2.0)
    assert time.monotonic() - t0 < 0.3
    assert res["status"] == "success" and "returning now" in res["content"][0]["text"]
    assert eng.moving()
    eng.stop("test")
    eng.wait_idle(1.0)


def test_navigate_builds_one_flowing_route():
    pytest.importorskip("strands")
    from tools.rover_navigate import build_segments
    segs, problems = build_segments([
        {"linear": 0.8, "duration": 2, "label": "hall"},
        {"linear": 1, "angular": 1, "speed": "slow", "duration": 1, "pause": 0.5},
        "junk",
    ])
    assert problems == ["step 3 is not a dict"]
    assert [s.label for s in segs] == ["hall", "step 2", "pause after step 2"]
    assert segs[2].linear == segs[2].angular == 0.0
    assert abs((segs[1].linear ** 2 + segs[1].angular ** 2) ** 0.5 - 0.35) < 1e-6


def test_write_lease_is_atomic_json(tmp_path, monkeypatch):
    monkeypatch.setattr(de, "LEASE_FILE", tmp_path / "lease.json")
    ts = write_lease("voice:1:abc")
    d = json.loads((tmp_path / "lease.json").read_text())
    assert d == {"id": "voice:1:abc", "ts": ts}

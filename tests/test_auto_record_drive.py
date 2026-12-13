"""Motion tools return before the wheels stop, so the per-turn recorder must not cut the episode
at the end of the turn: it finishes once the rover is at rest, and a turn that starts while the
rover still drives continues the same episode."""
import threading
import time

import pytest


class FakeRecorder:
    def __init__(self):
        self.starts, self.stops, self.recording = [], 0, False

    def status(self):
        return {"recording": self.recording}

    def start_episode(self, task):
        self.starts.append(task)
        self.recording = True
        return {"ok": True}

    def stop_episode(self):
        self.stops += 1
        self.recording = False
        return {"ok": True, "episode_index": 0, "frames": 10}


class FakeDrive:
    def __init__(self):
        self.is_moving = False
        self.idle = threading.Event()

    def moving(self):
        return self.is_moving

    def wait_idle(self, timeout):
        return self.idle.wait(timeout)

    def arrive(self):
        self.is_moving = False
        self.idle.set()


def _wait(pred, timeout=2.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def test_episode_spans_the_drive_not_the_turn(monkeypatch):
    agent = pytest.importorskip("agent")
    import tools._drive_engine as de
    from tools._recorder_engine import ACTION_STATE

    drive, recorder = FakeDrive(), FakeRecorder()
    monkeypatch.setattr(de, "ENGINE", drive)
    monkeypatch.setenv("SCOUT_MOVE_SETTLE_S", "0")
    monkeypatch.setattr("tools.persona_flags.flag", lambda name: True, raising=False)
    rec = agent._AutoRecorder()
    rec._enabled = True
    rec._get_engine = lambda: recorder

    rec.begin_turn("drive to the door")
    ACTION_STATE.set(0.8, 0.0, source="agent")
    drive.is_moving = True
    rec.end_turn()                                  # turn over, wheels still turning
    assert recorder.stops == 0

    rec.begin_turn("now turn left")                 # still driving: same episode
    assert recorder.starts == ["drive to the door"]
    rec.end_turn()
    assert recorder.stops == 0

    drive.arrive()
    assert _wait(lambda: recorder.stops == 1)
    time.sleep(0.1)
    assert recorder.stops == 1                      # finished exactly once


def test_turn_at_rest_finishes_immediately(monkeypatch):
    agent = pytest.importorskip("agent")
    import tools._drive_engine as de
    from tools._recorder_engine import ACTION_STATE

    drive, recorder = FakeDrive(), FakeRecorder()
    monkeypatch.setattr(de, "ENGINE", drive)
    monkeypatch.setattr("tools.persona_flags.flag", lambda name: True, raising=False)
    rec = agent._AutoRecorder()
    rec._enabled = True
    rec._get_engine = lambda: recorder
    rec.begin_turn("spin")
    ACTION_STATE.set(0.0, 0.9, source="agent")
    rec.end_turn()
    assert recorder.stops == 1

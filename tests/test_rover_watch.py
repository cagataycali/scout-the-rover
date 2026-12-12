"""rover_watch: the MediaHub's RAM window, clip freezing, video_read serving, the Astra loop, budget + log."""
import base64
import io
import json
import wave

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

import media_hub  # noqa: E402
import importlib  # noqa: E402

rw = importlib.import_module("tools.rover_watch")   # the module; tools.rover_watch is the tool


def _jpeg(color=(200, 30, 30), size=(64, 36), mark=0):
    im = Image.new("RGB", size, color)
    im.putpixel((mark % size[0], 0), (255, 255, 255))     # real frames never repeat byte for byte
    b = io.BytesIO()
    im.save(b, "JPEG")
    return b.getvalue()


def _sample(stream, ts, payload, meta=None):
    return media_hub.Sample(stream, ts, 0, payload, meta or {})


# ── MediaHub short-term memory ──────────────────────────────────────────────
def test_history_thins_to_fps_and_forgets_after_window():
    h = media_hub._History(seconds=30, fps=4)
    for i in range(400):                                   # 40 s at 10 fps
        h.add(_sample("front", 1000 + i * 0.1, "x"))
    assert 110 <= len(h) <= 125                            # ~4 fps x 30 s, older evicted
    w = h.window(8, now=1040)
    assert 28 <= len(w) <= 36 and all(s.ts >= 1032 for s in w)
    assert h.window(8, now=1040 + 120) == []               # stream stopped: nothing stale


def test_hub_streams_keep_history_for_cameras_mic_and_telemetry():
    hub = media_hub.MediaHub()
    assert {k for k, v in hub.streams.items() if v.history is not None} == {"front", "rear", "mic", "data"}
    hub.streams["front"].publish("abc")
    assert [s.payload for s in hub.window("front", 5)] == ["abc"]
    assert hub.window("detections", 5) == []


# ── clip ────────────────────────────────────────────────────────────────────
def _fake_window(n_front=16, fps=4.0, with_mic=True, t0=5000.0):
    front = [{"ts": t0 + i / fps, "meta": {},
              "payload": base64.b64encode(_jpeg((220, 20, 20) if i < n_front // 2 else (20, 20, 220), mark=i)).decode()}
             for i in range(n_front)]
    rate = 16000
    chunk = b"\x10\x00" * (rate // 10)                    # 0.1 s chunks
    mic = [{"ts": t0 + 0.1 * (k + 1), "payload": base64.b64encode(chunk).decode(), "meta": {"rate": rate}}
           for k in range(int(n_front / fps * 10))] if with_mic else []
    return lambda stream, seconds: {"front": front, "rear": [], "mic": mic}[stream]


def test_freeze_clip_aligns_frames_and_audio():
    clip = rw.freeze_clip(["front"], 4, True, window=_fake_window())
    v = clip.videos["front"]
    assert len(v.frames) == 16 and (v.width, v.height) == (64, 36)
    assert v.frames[0][0] == 0.0 and abs(clip.duration - 4.0) < 0.01
    assert clip.audio is not None and len(clip.audio) == 2 * int(clip.duration * clip.rate)
    assert clip.audio_video == "front"
    meta = clip.metadata("front")
    assert meta["has_audio"] is True and meta["width"] == 64 and abs(meta["source_fps"] - 4.0) < 0.01


def test_freeze_clip_sound_only_and_empty():
    clip = rw.freeze_clip([], 4, True, window=_fake_window())
    assert not clip.videos and clip.audio and abs(clip.duration - 4.0) < 0.01
    assert rw.freeze_clip(["front"], 4, True, window=lambda s, n: []).videos == {}


def test_read_segment_samples_resizes_and_returns_wav():
    clip = rw.freeze_clip(["front"], 4, True, window=_fake_window())
    out = rw.read_segment(clip, {"video_id": "front", "start_seconds": 0, "end_seconds": 4,
                                 "modalities": ["frames", "audio"], "frames": {"fps": 2, "size": {"width": 32, "height": 18}}})
    ts = [f["timestamp_seconds"] for f in out["frames"]]
    assert len(ts) == 8 and ts == sorted(ts) and len(set(ts)) == 8
    img = Image.open(io.BytesIO(base64.b64decode(out["frames"][0]["image_url"].split(",", 1)[1])))
    assert img.size == (32, 18)
    w = wave.open(io.BytesIO(base64.b64decode(out["audio"]["audio_url"].split(",", 1)[1])))
    assert w.getframerate() == 16000 and abs(w.getnframes() / 16000 - 4.0) < 0.01


def test_read_segment_rejects_bad_requests_and_caps_size(monkeypatch):
    clip = rw.freeze_clip(["front"], 4, False, window=_fake_window(with_mic=False))
    base = {"video_id": "front", "start_seconds": 0, "end_seconds": 2, "modalities": ["frames"], "frames": {"fps": 1}}
    assert isinstance(rw.read_segment(clip, {**base, "video_id": "kitchen"}), str)
    assert isinstance(rw.read_segment(clip, {**base, "start_seconds": 3, "end_seconds": 3}), str)
    assert isinstance(rw.read_segment(clip, {**base, "frames": {"fps": 1, "crop": {"x": 0, "y": 0, "width": 999, "height": 5}}}), str)
    monkeypatch.setattr(rw, "MAX_SIDE", 16)
    out = rw.read_segment(clip, {**base, "frames": {"fps": 1, "size": {"width": 640, "height": 360}}})
    img = Image.open(io.BytesIO(base64.b64decode(out["frames"][0]["image_url"].split(",", 1)[1])))
    assert max(img.size) == 16                                # never more than WATCH_MAX_SIDE leaves the robot


# ── the Astra loop ──────────────────────────────────────────────────────────
def _replies(video_id="front"):
    return iter([
        {"status": "completed", "usage": {"input_tokens": 500, "output_tokens": 20},
         "output": [{"id": "rs", "type": "reasoning", "summary": [], "encrypted_content": "e"},
                    {"id": "m", "type": "video_metadata_call", "execution": "client", "video_id": video_id, "call_id": "c1"}]},
        {"status": "completed", "usage": {"input_tokens": 600, "output_tokens": 40},
         "output": [{"id": "r", "type": "video_read_call", "video_id": video_id, "call_id": "c2", "status": "completed",
                     "start_seconds": 0, "end_seconds": 4, "modalities": ["frames", "audio"],
                     "frames": {"fps": 2, "size": {"width": 32, "height": 18}}}]},
        {"status": "completed", "usage": {"input_tokens": 1200, "input_tokens_details": {"cached_tokens": 1000}, "output_tokens": 30},
         "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "It turned blue at 2 s."}]}]},
    ])


def test_ask_astra_serves_calls_statelessly():
    clip = rw.freeze_clip(["front"], 4, True, window=_fake_window())
    replies, bodies = _replies(), []

    def post(body, timeout):
        bodies.append(json.loads(json.dumps(body)))
        return next(replies)

    res = rw.ask_astra(clip, "what changed?", post=post)
    assert res["answer"] == "It turned blue at 2 s." and res["rounds"] == 3
    b = bodies[0]
    assert b["model"] == rw.MODEL and b["store"] is False and b["tools"] == [{"type": "video_read", "execution": "client"}]
    assert {"type": "input_video_reference", "execution": "client", "video_id": "front"} in b["input"][1]["content"]
    last = bodies[2]["input"]
    read = next(i for i in last if i.get("type") == "video_read_call")
    assert read["execution"] == "client"                       # replay needs it even if the model omitted it
    meta = next(i for i in last if i.get("type") == "video_metadata_call_output")
    assert meta["output"]["has_audio"] is True
    out = next(i for i in last if i.get("type") == "video_read_call_output")["output"]
    assert len(out["frames"]) == 8 and out["audio"]["audio_url"].startswith("data:audio/wav;base64,")
    assert res["sent"]["frames"] == 8 and abs(res["sent"]["audio_s"] - 4.0) < 0.01
    assert res["usage"]["input_tokens"] == 2300 and res["usage"]["cached_tokens"] == 1000
    assert abs(res["usd"] - (1300 * 8e-6 + 1000 * 0.4e-6 + 90 * 40e-6)) < 1e-9


def test_ask_astra_refuses_unknown_videos_and_caps_rounds(monkeypatch):
    clip = rw.freeze_clip(["front"], 4, True, window=_fake_window())
    with pytest.raises(RuntimeError, match="did not offer"):
        rw.ask_astra(clip, "q", post=lambda b, t: next(_replies("kitchen_cam")))
    monkeypatch.setattr(rw, "MAX_ROUNDS", 2)
    meta_forever = {"status": "completed", "output": [{"type": "video_metadata_call", "video_id": "front", "call_id": "c"}]}
    with pytest.raises(RuntimeError, match="after 2 reads"):
        rw.ask_astra(clip, "q", post=lambda b, t: meta_forever)


def test_sound_only_sends_input_audio_without_tools():
    clip = rw.freeze_clip([], 4, True, window=_fake_window())
    bodies = []

    def post(body, timeout):
        bodies.append(body)
        return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "a hum"}]}]}

    assert rw.ask_astra(clip, "what's that sound?", post=post)["answer"] == "a hum"
    assert "tools" not in bodies[0]
    part = bodies[0]["input"][1]["content"][1]
    assert part["type"] == "input_audio" and part["audio_url"].startswith("data:audio/wav;base64,")


# ── the tool ────────────────────────────────────────────────────────────────
def _call(tool_obj, **kw):
    fn = getattr(tool_obj, "_tool_func", None) or getattr(tool_obj, "original_function", None) or tool_obj
    return fn(**kw)


def test_tool_logs_every_call_and_enforces_the_hourly_budget(monkeypatch, tmp_path):
    monkeypatch.setattr(rw, "LOG_FILE", tmp_path / "watch_log.jsonl")
    real_freeze, win = rw.freeze_clip, _fake_window()
    monkeypatch.setattr(rw, "freeze_clip", lambda cams, s, a: real_freeze(cams, s, a, window=win))
    monkeypatch.setattr(rw, "_post", lambda body, timeout: {
        "status": "completed", "usage": {"input_tokens": 100, "output_tokens": 10},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "nothing moved"}]}]})
    monkeypatch.setattr(rw, "MAX_PER_HOUR", 2)
    r1 = _call(rw.rover_watch, question="did anything move?", seconds=4, cameras="none")
    assert r1["status"] == "success" and "nothing moved" in r1["content"][0]["text"]
    _call(rw.rover_watch, question="again?", seconds=4, cameras="none")
    r3 = _call(rw.rover_watch, question="third?", seconds=4, cameras="none")
    assert r3["status"] == "error" and "budget" in r3["content"][0]["text"]
    rows = [json.loads(line) for line in (tmp_path / "watch_log.jsonl").read_text().splitlines()]
    assert len(rows) == 2 and rows[0]["ok"] is True and rows[0]["usd"] > 0
    assert "base64" not in json.dumps(rows)                    # the log never holds media


def test_tool_reports_a_sleeping_rover(monkeypatch, tmp_path):
    monkeypatch.setattr(rw, "LOG_FILE", tmp_path / "watch_log.jsonl")
    monkeypatch.setattr(rw, "freeze_clip", lambda cams, s, a: rw.Clip(duration=0.0))
    r = _call(rw.rover_watch, question="what happened?")
    assert r["status"] == "error" and "awake" in r["content"][0]["text"]


def test_a_repeated_placeholder_image_is_not_video(monkeypatch, tmp_path):
    monkeypatch.setattr(rw, "LOG_FILE", tmp_path / "watch_log.jsonl")
    still = base64.b64encode(_jpeg()).decode()
    win = lambda stream, seconds: [{"ts": 100 + i * 0.4, "payload": still, "meta": {"src": "screenshot"}}
                                   for i in range(20)] if stream == "front" else []
    real_freeze = rw.freeze_clip
    assert len(real_freeze(["front"], 8, False, window=win).videos["front"].frames) == 1
    monkeypatch.setattr(rw, "freeze_clip", lambda cams, s, a: real_freeze(cams, s, a, window=win))
    r = _call(rw.rover_watch, question="what happened?", audio=False)
    assert r["status"] == "error" and "isn't streaming" in r["content"][0]["text"]


def test_hub_yields_the_mic_to_voice_and_restarts_a_silent_capture():
    hub = media_hub.MediaHub()
    now = 10_000.0
    assert hub._mic_action(now) == "start"                     # never started
    hub._mic_started, hub._mic_last = True, now
    assert hub._mic_action(now + 1) == "drain"
    assert hub._mic_action(now + media_hub.MIC_RESTART_S + 1) == "start"   # silent: SDK restarted
    hub.publish("mic", "AAAA", {"rate": 24000, "src": "voice"})
    t = media_hub.time.time()
    assert hub._mic_action(t) == "yield"                       # voice owns the mic
    assert hub._mic_action(t + media_hub.MIC_YIELD_S + 0.1) in ("drain", "start")
    assert [s.meta.get("src") for s in hub.window("mic", 5)] == ["voice"]   # shared audio is kept


# ── last move: wheel telemetry ──────────────────────────────────────────────
def _data(ts, moving):
    r = 40 if moving else 0
    return {"ts": ts, "meta": {}, "payload": {"rpms": [[r, r, r, r, ts]] * 2}}


def test_wheel_spans_and_note():
    d = [_data(100 + i * 0.1, 20 <= i < 40 or 60 <= i < 65) for i in range(100)]
    spans = rw.wheel_spans(d)
    assert [(round(a, 1), round(b, 1)) for a, b in spans] == [(102.0, 103.9), (106.0, 106.4)]
    assert rw._wheel_note(spans, 101.0, 105.0) == ("Scout's wheels were turning at 1.0-3.0 s of this clip "
                                                  "(wheel sensors; the video lags them by up to ~1 s).")
    assert rw._wheel_note(spans, 107.0, 109.0) == "Scout's wheels did not turn during this clip."
    assert rw.wheel_spans([{"ts": 1, "payload": "not telemetry"}]) == []


def _live_streams(now, moving):
    """front frames + mic + telemetry for the 20 s before `now`; moving(t) says if the wheels turn."""
    front = [{"ts": now - 20 + i / 4, "meta": {}, "payload": base64.b64encode(_jpeg(mark=i)).decode()} for i in range(80)]
    chunk = base64.b64encode(b"\x10\x00" * 1600).decode()
    mic = [{"ts": now - 20 + 0.1 * (k + 1), "payload": chunk, "meta": {"rate": 16000}} for k in range(200)]
    data = [_data(now - 20 + 0.1 * k, moving(now - 20 + 0.1 * k)) for k in range(200)]
    all_ = {"front": front, "rear": [], "mic": mic, "data": data}
    return lambda stream, seconds: [s for s in all_[stream] if s["ts"] >= now - seconds]


def test_last_move_replays_from_just_before_the_wheels_start_until_they_stop(monkeypatch, tmp_path):
    import time as _t
    now = _t.time()
    monkeypatch.setattr(rw, "LOG_FILE", tmp_path / "watch_log.jsonl")
    monkeypatch.setattr(rw, "_hub_window", _live_streams(now, lambda t: now - 10 <= t < now - 7))
    sent = []
    monkeypatch.setattr(rw, "_post", lambda body, timeout: sent.append(body) or {
        "status": "completed", "usage": {}, "output": [{"type": "message", "content": [{"type": "output_text", "text": "Turned left."}]}]})
    out = _call(rw.rover_watch, question="Did I turn left?", mode="last_move", seconds=3)
    assert out["status"] == "success" and "the last move (3.0 s of driving)" in out["content"][0]["text"]
    row = json.loads((tmp_path / "watch_log.jsonl").read_text().splitlines()[-1])
    assert 11.0 <= row["seconds"] <= 12.5                        # 1.5 s before the wheels .. now
    texts = [c.get("text", "") for c in sent[0]["input"][1]["content"]]
    assert texts[1].startswith("Scout's wheels were turning at 1.5-") # the move, on the clip's clock
    assert row["clip_frames"]["front"] <= 4 * 8 + 1                 # clip ends 2 s after the wheels stop


def test_last_move_without_a_move_says_so(monkeypatch, tmp_path):
    import time as _t
    monkeypatch.setattr(rw, "LOG_FILE", tmp_path / "watch_log.jsonl")
    monkeypatch.setattr(rw, "_hub_window", _live_streams(_t.time(), lambda t: False))
    out = _call(rw.rover_watch, question="What did I do?", mode="last_move")
    assert out["status"] == "error" and "haven't turned" in out["content"][0]["text"]


# ── recordings ──────────────────────────────────────────────────────────────
def _mp4(path, colors, fps=10, size=(64, 48)):
    av = pytest.importorskip("av")
    import numpy as np
    from fractions import Fraction
    path.parent.mkdir(parents=True, exist_ok=True)
    with av.open(str(path), "w") as c:
        st = c.add_stream("mpeg4", rate=fps)
        st.width, st.height, st.pix_fmt = size[0], size[1], "yuv420p"
        for i, col in enumerate(colors):
            fr = av.VideoFrame.from_ndarray(np.full((size[1], size[0], 3), col, np.uint8), format="rgb24")
            fr.pts, fr.time_base = i, Fraction(1, fps)
            for pkt in st.encode(fr):
                c.mux(pkt)
        for pkt in st.encode():
            c.mux(pkt)


@pytest.fixture
def lerobot(tmp_path, monkeypatch):
    """datasets/day1/thinker: 2 episodes of 2 s packed in one front mp4, a WAV for episode 1, commands."""
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    monkeypatch.setattr(rw, "REPO", tmp_path)
    ds = tmp_path / "datasets" / "day1" / "thinker"
    (ds / "meta" / "episodes" / "chunk-000").mkdir(parents=True)
    (ds / "meta" / "info.json").write_text(json.dumps({
        "fps": 10, "total_episodes": 2, "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"}))
    _mp4(ds / "videos" / "observation.images.front" / "chunk-000" / "file-000.mp4", [(220, 20, 20)] * 20 + [(20, 20, 220)] * 20)
    col = "videos/observation.images.front"
    pd.DataFrame([{"episode_index": e, "tasks": ["[thinker] explore"], "length": 20, f"{col}/chunk_index": 0,
                   f"{col}/file_index": 0, f"{col}/from_timestamp": 2.0 * e, f"{col}/to_timestamp": 2.0 * e + 2}
                  for e in (0, 1)]).to_parquet(ds / "meta" / "episodes" / "chunk-000" / "file-000.parquet")
    (ds / "data" / "chunk-000").mkdir(parents=True)
    pd.DataFrame([{"episode_index": e, "timestamp": k / 10, "action": [0.5 if (e == 1 and k < 10) else 0.0, 0.0]}
                  for e in (0, 1) for k in range(20)]).to_parquet(ds / "data" / "chunk-000" / "file-000.parquet")
    (ds / "audio").mkdir()
    with wave.open(str(ds / "audio" / "episode_000001.wav"), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        w.writeframes(b"\x20\x00" * 32000)
    return tmp_path


def test_recording_episode_has_its_video_sound_and_commands(lerobot):
    clip = rw.load_recording("day1/thinker", ["front"])                       # latest episode
    v = clip.videos["front"]
    assert clip.label == "datasets/day1/thinker episode 1" and 18 <= len(v.frames) <= 20
    assert v.frames[0][0] == pytest.approx(0.0, abs=0.06) and v.frames[-1][0] < 2.0
    r, g, b = Image.open(io.BytesIO(v.frames[0][1])).convert("RGB").getpixel((32, 24))
    assert b > r                                                              # episode 1 is the blue half of the file
    assert clip.audio is not None and len(clip.audio) == 2 * int(clip.duration * 16000)
    assert "RECORDING" in clip.context and '"[thinker] explore"' in clip.context
    assert "0.0-1.0 s: linear +0.50, angular +0.00" in clip.context
    first = rw.load_recording("datasets/day1/thinker", ["front"], episode=0, start=1.0, seconds=0.5)
    assert len(first.videos["front"].frames) in (5, 6) and first.audio is None
    assert "not commanded to move" in first.context


def test_recordings_stay_inside_datasets_and_captures(lerobot):
    (lerobot / "secret.mp4").write_bytes(b"x")
    for bad in ("../secret.mp4", str(lerobot / "secret.mp4"), "/etc/passwd", "datasets/../secret.mp4"):
        with pytest.raises(ValueError, match="No recording"):
            rw.load_recording(bad, ["front"])
    with pytest.raises(ValueError, match=r"datasets/day1/thinker \(2 episodes\)"):
        rw.load_recording("nope", ["front"])
    with pytest.raises(ValueError, match="Pick one of: datasets/day1/thinker"):
        rw.load_recording("day1", ["front"])
    with pytest.raises(ValueError, match="0-1"):
        rw.load_recording("day1/thinker", ["front"], episode=7)


def test_tool_watches_a_plain_video_file(lerobot, monkeypatch, tmp_path):
    _mp4(lerobot / "captures" / "clip.mp4", [(20, 200, 20)] * 30)
    monkeypatch.setattr(rw, "LOG_FILE", tmp_path / "watch_log.jsonl")
    sent = []
    monkeypatch.setattr(rw, "_post", lambda body, timeout: sent.append(body) or {
        "status": "completed", "usage": {}, "output": [{"type": "message", "content": [{"type": "output_text", "text": "Green."}]}]})
    out = _call(rw.rover_watch, question="What colour?", source="captures/clip.mp4")
    assert out["status"] == "success" and "watched captures/clip.mp4" in out["content"][0]["text"]
    refs = [c for c in sent[0]["input"][1]["content"] if c["type"] == "input_video_reference"]
    assert [c["video_id"] for c in refs] == ["video"]
    assert _call(rw.rover_watch, question="x", source="captures/clip.mp4", mode="next")["status"] == "error"

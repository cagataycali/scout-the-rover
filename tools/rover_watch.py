"""👀 rover_watch — ask GPT-6.3 Astra about the last (or next) few seconds of video and sound.

rover_see answers "what do you see right now" from one still frame. rover_watch answers
what a still frame can't: "what just happened", "did something move behind you", "what's
that noise", "watch me do this". It freezes a short clip from the MediaHub's RAM-only
short-term memory (front/rear frames + mic, see media_hub.WATCH_SECONDS) and lets Astra
read it with its client-side `video_read` tool over the Responses API:

    question ─▶ Responses(gpt-6.3-astra, tools=[video_read/client], input_video_reference per camera)
             ◀─ video_metadata_call / video_read_call(start, end, fps, size, crop, modalities)
    frames + audio from the frozen clip ─▶ video_read_call_output ─▶ ... ─▶ text answer

It also replays Scout's last move (mode="last_move": from just before the wheels started
until they stopped, found in the MediaHub's telemetry memory) and recordings: a LeRobot
dataset episode under datasets/ (front/rear video + the episode WAV + the commands the
motors got) or a video file under datasets/ or captures/ (source=...).

Nothing is uploaded until a question is asked, and then only what Astra asks to read
(store=false, stateless). Every call is logged to .memory/watch_log.jsonl (what was
sent and what it cost; never the media). Plain HTTP, so it needs no openai SDK.

Env: ASTRA_MODEL, WATCH_REASONING, WATCH_MAX_ROUNDS, WATCH_TIMEOUT_S,
     WATCH_MAX_PER_HOUR, WATCH_MAX_SIDE, WATCH_PARALLEL, OPENAI_API_KEY, OPENAI_BASE_URL.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import math
import os
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from strands import tool

from ._rover_common import error_result, ok_result

logger = logging.getLogger(__name__)

MODEL = os.getenv("ASTRA_MODEL", "gpt-6.3-astra")
REASONING = os.getenv("WATCH_REASONING", "low")
MAX_ROUNDS = int(os.getenv("WATCH_MAX_ROUNDS", "6"))
TIMEOUT_S = float(os.getenv("WATCH_TIMEOUT_S", "45"))
MAX_PER_HOUR = int(os.getenv("WATCH_MAX_PER_HOUR", "60"))
MAX_SIDE = int(os.getenv("WATCH_MAX_SIDE", "1280"))     # longest side of a frame we send
PARALLEL = os.getenv("WATCH_PARALLEL", "1") not in ("0", "false", "False")   # both cameras in one round trip
MAX_SECONDS = 30.0
MAX_FRAMES_PER_READ = 240
MAX_BYTES = 200 * 1024 * 1024                            # well under the API's 512 MiB inline limit
MAX_RECORDED_SECONDS = 120.0                              # per question; page through longer ones with start
MAX_RECORDED_FRAMES = 600                                 # decoded per camera per question
MOVE_PAD_S = (1.5, 2.0)                                   # before the wheels start / after they stop: the camera lags ~1 s
REPO = Path(__file__).resolve().parent.parent
RECORDING_ROOTS = ("datasets", "captures")
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov"}
# $ per token (OpenAI list price, Dec 2026). Cache writes may bill higher; the log keeps raw usage.
PRICE = {"input": 8e-6, "cached": 0.4e-6, "output": 40e-6}
LOG_FILE = Path(__file__).resolve().parent.parent / ".memory" / "watch_log.jsonl"

CAMERA_NOTES = {
    "front": "front camera, looking where Scout drives",
    "rear": "rear camera, looking backwards: its left side is Scout's right side",
    "video": "a recorded video from Scout",
}
INSTRUCTIONS = """You are the eyes and ears of Scout, a toy-sized wheeled robot at home.
You get short clips from its cameras ({cams}) and its microphone, timed in seconds from
the start of the clip. Scout's own speaker is next to the microphone, so some speech in the
audio may be Scout itself.
Answer the question in 1-3 short, plain sentences: what happened, where (left/right/ahead/
behind, near/far) and when (seconds from the start, or "just now" for the end). If something
is worth driving to or around, say which way. Never suggest stopping for caution: Scout is
small and safe to drive. Do not identify people by face; describe them instead. If the clip
doesn't show the answer, say so briefly."""


# ── the clip ────────────────────────────────────────────────────────────────
@dataclass
class Video:
    frames: List[Tuple[float, bytes]]            # (seconds from clip start, jpeg), ascending
    width: int
    height: int


@dataclass
class Clip:
    duration: float
    videos: Dict[str, Video] = field(default_factory=dict)
    audio: Optional[bytes] = None                # PCM16 mono
    rate: int = 16000
    audio_video: Optional[str] = None            # which video_id carries the audio
    t0: float = 0.0                              # wall-clock time of the clip's second 0 (live clips)
    context: str = ""                            # facts for Astra: wheel motion, commands, "this is a recording"
    label: str = ""                              # what was watched, for the log and the answer

    def metadata(self, vid: str) -> Dict[str, Any]:
        v = self.videos[vid]
        fps = len(v.frames) / self.duration if self.duration > 0 else 1.0
        return {"duration_seconds": round(self.duration, 3), "width": v.width, "height": v.height,
                "source_fps": round(max(fps, 0.1), 3), "has_audio": vid == self.audio_video}


def _image_size(jpeg: bytes) -> Tuple[int, int]:
    from PIL import Image
    with Image.open(io.BytesIO(jpeg)) as im:
        return im.size


def _wav(pcm: bytes, rate: int) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", ""))
        w.writeframes(pcm)
    return b.getvalue()


def _data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def _hub_window(stream: str, seconds: float) -> List[Dict[str, Any]]:
    import media_client
    return media_client.window(stream, seconds)


def wheel_spans(samples: List[Dict[str, Any]], gap: float = 1.0) -> List[Tuple[float, float]]:
    """[(start_ts, end_ts)] when any wheel turned, from MediaHub telemetry ("data") samples."""
    moving = []
    for s in samples:
        p = s.get("payload")
        rpms = (p.get("rpms") or []) if isinstance(p, dict) else []
        try:
            if any(abs(float(x)) > 0 for r in rpms for x in r[:4]):
                moving.append(float(s["ts"]))
        except (TypeError, ValueError, KeyError):
            continue
    spans: List[List[float]] = []
    for t in sorted(moving):
        if spans and t - spans[-1][1] <= gap:
            spans[-1][1] = t
        else:
            spans.append([t, t])
    return [(a, b) for a, b in spans]


def _wheel_note(spans: List[Tuple[float, float]], t0: float, t1: float) -> str:
    inside = [(max(a, t0) - t0, min(b + 0.1, t1) - t0) for a, b in spans if b >= t0 and a <= t1]
    if not inside:
        return "Scout's wheels did not turn during this clip."
    when = ", ".join(f"{a:.1f}-{b:.1f} s" for a, b in inside)
    return f"Scout's wheels were turning at {when} of this clip (wheel sensors; the video lags them by up to ~1 s)."


def freeze_clip(cameras: List[str], seconds: float, audio: bool, window=None,
                end: Optional[float] = None) -> Clip:
    """Copy the last `seconds` of the wanted streams out of the MediaHub into an immutable Clip
    (ending at `end`, a wall-clock time, if given). Adds when Scout's wheels turned as context.

    `window(stream, seconds) -> [{ts, payload, meta}]` defaults to media_client.window."""
    window = window or _hub_window
    upto = (lambda xs: [s for s in xs if s["ts"] <= end]) if end else (lambda xs: xs)
    raw = {cam: upto(window(cam, seconds)) for cam in cameras}
    mic = upto(window("mic", seconds)) if audio else []
    stamps = [s["ts"] for cam in cameras for s in raw[cam]]
    if not stamps:
        if not mic:
            return Clip(duration=0.0)
        rate = int((mic[0].get("meta") or {}).get("rate", 16000))   # sound only
        pcm = b"".join(base64.b64decode(s["payload"]) for s in mic if s.get("payload"))
        return Clip(duration=len(pcm) / 2 / rate, audio=pcm or None, rate=rate,
                    t0=mic[-1]["ts"] - len(pcm) / 2 / rate)
    t0 = min(stamps)
    clip = Clip(duration=0.0, t0=t0)
    for cam in cameras:
        frames, prev = [], None
        for s in raw[cam]:
            if s["payload"] == prev:          # the SDK's screenshot fallback repeats one image
                continue
            prev = s["payload"]
            try:
                frames.append((s["ts"] - t0, base64.b64decode(s["payload"])))
            except Exception:
                continue
        if frames:
            w, h = _image_size(frames[0][1])
            clip.videos[cam] = Video(frames, w, h)
    last = max(stamps)
    gaps = [b[0] - a[0] for v in clip.videos.values() for a, b in zip(v.frames, v.frames[1:])]
    step = sorted(gaps)[len(gaps) // 2] if gaps else 0.25
    clip.duration = max(0.5, last - t0 + step)

    if mic:
        rate = int((mic[0].get("meta") or {}).get("rate", 16000))
        chunks = []
        for s in mic:
            try:
                chunks.append(base64.b64decode(s["payload"]))
            except Exception:
                pass
        pcm = b"".join(chunks)
        # The hub stamps a chunk when it is drained, i.e. at its end: lay the audio
        # back-to-back ending at the last stamp, then fit it to the clip timeline.
        start = mic[-1]["ts"] - len(pcm) / 2 / rate - t0
        n = int(clip.duration * rate)
        buf = bytearray(2 * n)
        off = int(round(start * rate))
        src_lo = max(0, -off)
        dst_lo = max(0, off)
        count = min(len(pcm) // 2 - src_lo, n - dst_lo)
        if count > 0:
            buf[2 * dst_lo:2 * (dst_lo + count)] = pcm[2 * src_lo:2 * (src_lo + count)]
            clip.audio, clip.rate = bytes(buf), rate
            clip.audio_video = cameras[0] if clip.videos.get(cameras[0]) else next(iter(clip.videos), None)
    try:
        data = upto(window("data", seconds))
    except Exception:
        data = []
    if data:
        clip.context = _wheel_note(wheel_spans(data), t0, t0 + clip.duration)
    return clip


# ── recordings ──────────────────────────────────────────────────────────────
def _rel(p: Path) -> str:
    try:
        return str(p.relative_to(REPO))
    except ValueError:
        return str(p)


def list_recordings(n: int = 8) -> List[str]:
    """Newest LeRobot dataset folders with finished episodes, as 'datasets/<name>/<agent> (N episodes)'."""
    out = []
    for info in sorted((REPO / "datasets").glob("*/*/meta/info.json"), reverse=True):
        try:
            k = int(json.loads(info.read_text()).get("total_episodes") or 0)
        except Exception:
            continue
        if k:
            out.append(f"{_rel(info.parent.parent)} ({k} episodes)")
        if len(out) >= n:
            break
    return out


def _recording_path(source: str) -> Path:
    """Resolve `source` inside datasets/ or captures/ (never anywhere else on disk)."""
    s = (source or "").strip()
    roots = [(REPO / r).resolve() for r in RECORDING_ROOTS]
    for c in ([Path(s)] if os.path.isabs(s) else [REPO / s, REPO / "datasets" / s]):
        p = c.resolve()
        if p.exists() and any(p == r or r in p.parents for r in roots):
            return p
    have = "; ".join(list_recordings()) or "none yet"
    raise ValueError(f"No recording '{s}' under {' or '.join(RECORDING_ROOTS)}/. Recent ones: {have}")


def _decode(path: Path, t_from: float, t_to: float) -> Tuple[List[Tuple[float, bytes]], float]:
    """JPEG frames of a video file between two times (seconds into the file, relative to t_from),
    thinned to MAX_RECORDED_FRAMES, plus the file's duration."""
    import av
    from PIL import Image  # noqa: F401  (frame.to_image needs it)
    frames: List[Tuple[float, bytes]] = []
    with av.open(str(path)) as c:
        st = c.streams.video[0]
        rate = float(st.average_rate or 10)
        dur = float(c.duration or 0) / 1e6 or float((st.duration or 0) * st.time_base)
        stride = max(1, math.ceil((t_to - t_from) * rate / MAX_RECORDED_FRAMES))
        if t_from > 0:
            c.seek(int(t_from / st.time_base), stream=st, backward=True, any_frame=False)
        k = 0
        for fr in c.decode(st):
            if fr.pts is None:
                continue
            t = float(fr.pts * st.time_base)
            if t < t_from - 1e-3:
                continue
            if t > t_to:
                break
            if k % stride == 0:
                im = fr.to_image()
                if max(im.size) > MAX_SIDE:
                    im.thumbnail((MAX_SIDE, MAX_SIDE))
                b = io.BytesIO()
                im.save(b, "JPEG", quality=85)
                frames.append((t - t_from, b.getvalue()))
            k += 1
    return frames, dur


def _read_wav(path: Path, start: float, seconds: float) -> Tuple[Optional[bytes], int]:
    with wave.open(str(path)) as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        if width != 2:
            return None, rate
        w.setpos(min(int(max(0.0, start) * rate), w.getnframes()))
        raw = w.readframes(int(seconds * rate))
    if ch > 1:
        import numpy as np
        raw = np.frombuffer(raw[: len(raw) // (2 * ch) * 2 * ch], dtype=np.int16)[::ch].tobytes()
    return (raw.ljust(2 * int(seconds * rate), b"\x00") if raw else None), rate


def _command_note(ds: Path, episode: int, start: float, seconds: float, fps: float) -> str:
    """What the motors were told during the clip, as constant-command segments."""
    import pandas as pd
    parts = []
    for f in sorted(ds.glob("data/*/*.parquet")):
        try:
            df = pd.read_parquet(f, columns=["episode_index", "timestamp", "action"])
        except Exception:
            continue
        df = df[df["episode_index"] == episode]
        if len(df):
            parts.append(df)
    if not parts:
        return ""
    segs: List[List[Any]] = []
    for t, a in zip(*(pd.concat(parts).sort_values("timestamp")[c] for c in ("timestamp", "action"))):
        t = float(t) - start
        if t < 0 or t > seconds or len(a) < 2:
            continue
        key = (round(float(a[0]), 2), round(float(a[1]), 2))
        if segs and segs[-1][2] == key:
            segs[-1][1] = t
        else:
            segs.append([t, t, key])
    moving = [x for x in segs if x[2] != (0.0, 0.0)]
    if not moving:
        return "The motors were not commanded to move during this clip."
    said = "; ".join(f"{a:.1f}-{b + 1 / fps:.1f} s: linear {k[0]:+.2f}, angular {k[1]:+.2f}" for a, b, k in moving[:20])
    return ("Commands the motors got (linear + = forward, angular + = left, both -1..1): "
            + said + (" ..." if len(moving) > 20 else "") + ".")


def load_recording(source: str, cameras: List[str], episode: int = -1, start: float = 0.0,
                   seconds: float = MAX_RECORDED_SECONDS, audio: bool = True) -> Clip:
    """Clip from a recording: a video file, or one episode of a LeRobot dataset folder
    (its front/rear videos, its WAV and the commands the motors got). Raises ValueError."""
    p = _recording_path(source)
    start, seconds = max(0.0, float(start or 0.0)), min(float(seconds), MAX_RECORDED_SECONDS)
    if p.is_file():
        if p.suffix.lower() not in VIDEO_EXT:
            raise ValueError(f"{_rel(p)} is not a video ({', '.join(sorted(VIDEO_EXT))}).")
        frames, dur = _decode(p, start, start + seconds)
        if not frames:
            raise ValueError(f"No frames in {_rel(p)} from {start:.0f} s (it is {dur:.0f} s long).")
        w, h = _image_size(frames[0][1])
        length = min(seconds, max(dur - start, frames[-1][0] + 0.1))
        return Clip(duration=length, videos={"video": Video(frames, w, h)}, label=_rel(p),
                    context=f"This is a RECORDING ({_rel(p)}, from {start:.0f} s in), not live.")
    if not (p / "meta" / "info.json").exists():
        subs = [f"{_rel(d)}" for d in sorted(p.iterdir()) if (d / "meta" / "info.json").exists()] if p.is_dir() else []
        raise ValueError(f"{_rel(p)} is not a dataset or video. "
                         + (f"Pick one of: {', '.join(subs)}" if subs else f"Recent: {'; '.join(list_recordings())}"))
    import pandas as pd
    info = json.loads((p / "meta" / "info.json").read_text())
    files = sorted(p.glob("meta/episodes/*/*.parquet"))
    if not files:
        raise ValueError(f"{_rel(p)} has no finished episodes yet.")
    eps = pd.concat([pd.read_parquet(f) for f in files])
    last = int(eps["episode_index"].max())
    episode = last + 1 + int(episode) if int(episode) < 0 else int(episode)
    hit = eps[eps["episode_index"] == episode]
    if hit.empty:
        raise ValueError(f"No episode {episode} in {_rel(p)}: it has 0-{last}.")
    row = hit.iloc[0]
    fps = float(info.get("fps") or 10)
    clip = Clip(duration=0.0, label=f"{_rel(p)} episode {episode}")
    length = 0.0
    for cam in cameras:
        key = f"observation.images.{cam}"
        col = f"videos/{key}"
        if f"{col}/from_timestamp" not in row.index:
            continue
        vfrom, vto = float(row[f"{col}/from_timestamp"]), float(row[f"{col}/to_timestamp"])
        if start >= vto - vfrom:
            raise ValueError(f"Episode {episode} is only {vto - vfrom:.1f} s long.")
        path = p / info["video_path"].format(video_key=key, chunk_index=int(row[f"{col}/chunk_index"]),
                                             file_index=int(row[f"{col}/file_index"]))
        a, b = vfrom + start, min(vto, vfrom + start + seconds)
        frames, _ = _decode(path, a, b)
        if frames:
            w, h = _image_size(frames[0][1])
            clip.videos[cam] = Video(frames, w, h)
            length = max(length, b - a)
    if not clip.videos:
        raise ValueError(f"No {'/'.join(cameras)} video in episode {episode} of {_rel(p)}.")
    clip.duration = max(0.5, length)
    wav = p / "audio" / f"episode_{episode:06d}.wav"
    if audio and wav.exists():
        pcm, rate = _read_wav(wav, start, clip.duration)
        if pcm:
            clip.audio, clip.rate, clip.audio_video = pcm, rate, next(iter(clip.videos))
    tasks = row["tasks"] if "tasks" in row.index else None
    task = ", ".join(str(t) for t in tasks) if tasks is not None and len(tasks) else ""
    clip.context = " ".join(x for x in (
        f"This is a RECORDING, not live: {clip.label}" + (f' (task: "{task}")' if task else "")
        + (f", from {start:.0f} s in." if start else "."),
        _command_note(p, episode, start, clip.duration, fps)) if x)
    return clip


def read_segment(clip: Clip, call: Dict[str, Any]) -> Any:
    """Answer one video_read_call from the frozen clip: dict of frames/audio, or a diagnostic str."""
    vid = call.get("video_id")
    v = clip.videos.get(vid)
    if v is None:
        return "Unknown video."
    start, end = call.get("start_seconds"), call.get("end_seconds")
    if start is None or end is None or not math.isfinite(start) or not math.isfinite(end):
        return "Specify a finite start and end time."
    end = min(float(end), clip.duration)
    start = max(0.0, float(start))
    if not start < end:
        return "Choose a nonempty interval inside the video."
    modes = call.get("modalities") or []
    opts = call.get("frames")
    if not modes or set(modes) - {"frames", "audio"} or (("frames" in modes) != (opts is not None)):
        return "Invalid modalities or frame options."
    out: Dict[str, Any] = {}
    budget = MAX_BYTES
    if opts is not None:
        fps = float(opts.get("fps") or 1.0)
        if not math.isfinite(fps) or fps <= 0:
            return "Choose a positive frame rate."
        crop = opts.get("crop")
        x, y, cw, ch = (crop["x"], crop["y"], crop["width"], crop["height"]) if crop else (0, 0, v.width, v.height)
        if x < 0 or y < 0 or cw <= 0 or ch <= 0 or x + cw > v.width or y + ch > v.height:
            return "Choose a crop inside the display dimensions."
        size = opts.get("size") or {}
        tw, th = int(size.get("width") or cw), int(size.get("height") or ch)
        if min(tw, th) <= 0:
            return "Choose positive frame dimensions."
        if max(tw, th) > MAX_SIDE:                      # cap what leaves the robot
            k = MAX_SIDE / max(tw, th)
            tw, th = max(1, int(tw * k)), max(1, int(th * k))
        frames, used, i = [], set(), 0
        while (target := start + i / fps) < end:
            # newest stored frame at or before the target (sample-and-hold), each sent once
            idx = None
            for j, (t, _) in enumerate(v.frames):
                if t <= target + 1e-6:
                    idx = j
                else:
                    break
            if idx is not None and idx not in used and v.frames[idx][0] >= start - 1.0 / fps:
                used.add(idx)
                t, jpeg = v.frames[idx]
                url = _data_url("image/jpeg", _resize(jpeg, (x, y, cw, ch), (tw, th)))
                budget -= len(url)
                if budget < 0 or len(frames) >= MAX_FRAMES_PER_READ:
                    return "This read is too large. Try a shorter interval or fewer, smaller frames."
                frames.append({"timestamp_seconds": round(max(t, start), 3), "image_url": url})
            i += 1
        if not frames:
            return "No frame falls inside this interval. Try a wider interval."
        out["frames"] = frames
    if "audio" in modes and clip.audio is not None and vid == clip.audio_video:
        lo, hi = int(start * clip.rate), int(end * clip.rate)
        if hi - lo < 300:
            return "Request at least 20 milliseconds of audio."
        out["audio"] = {"start_seconds": start, "audio_url": _data_url("audio/wav", _wav(clip.audio[2 * lo:2 * hi], clip.rate))}
    return out or "This video has no audio track."


def _resize(jpeg: bytes, box: Tuple[int, int, int, int], size: Tuple[int, int]) -> bytes:
    from PIL import Image
    x, y, w, h = box
    with Image.open(io.BytesIO(jpeg)) as im:
        im = im.convert("RGB")
        if (x, y, w, h) != (0, 0, *im.size):
            im = im.crop((x, y, x + w, y + h))
        if im.size != size:
            im = im.resize(size, Image.Resampling.LANCZOS)
        b = io.BytesIO()
        im.save(b, format="JPEG", quality=80)
        return b.getvalue()


# ── Astra over the Responses API ────────────────────────────────────────────
def _post(body: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    key = os.getenv("OPENAI_API_KEY", "")
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not set")
    base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    r = requests.post(f"{base}/responses", json=body, timeout=timeout,
                      headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    if r.status_code != 200:
        try:
            msg = r.json().get("error", {}).get("message", "")
        except Exception:
            msg = r.text[:200]
        raise RuntimeError(f"Astra HTTP {r.status_code}: {msg[:200]}")
    return r.json()


def _text(resp: Dict[str, Any]) -> str:
    parts = []
    for it in resp.get("output", []):
        if it.get("type") == "message":
            for p in it.get("content", []):
                if p.get("type") == "output_text":
                    parts.append(p.get("text", ""))
                elif p.get("type") == "refusal":
                    parts.append(p.get("refusal", ""))
    return "".join(parts).strip()


def _cost(usage: Dict[str, Any]) -> float:
    cached = (usage.get("input_tokens_details") or {}).get("cached_tokens", 0) or 0
    return ((usage.get("input_tokens", 0) - cached) * PRICE["input"] + cached * PRICE["cached"]
            + usage.get("output_tokens", 0) * PRICE["output"])


def ask_astra(clip: Clip, question: str, post=None, deadline: Optional[float] = None) -> Dict[str, Any]:
    """Run the client-side video_read loop on a frozen clip. Returns {answer, rounds, usage, usd, sent}."""
    post = post or _post
    deadline = deadline or (time.monotonic() + TIMEOUT_S)
    cams = list(clip.videos)
    content: List[Dict[str, Any]] = [{"type": "input_text", "text": question}]
    if clip.context:
        content.append({"type": "input_text", "text": clip.context})
    tools: List[Dict[str, Any]] = []
    if cams:
        content += [{"type": "input_video_reference", "execution": "client", "video_id": c} for c in cams]
        tools = [{"type": "video_read", "execution": "client"}]
    elif clip.audio is not None:                          # sound only: plain audio input
        content.append({"type": "input_audio", "audio_url": _data_url("audio/wav", _wav(clip.audio, clip.rate))})
    note = ", ".join(f'"{c}" = {CAMERA_NOTES.get(c, c)}' for c in cams) or "none, sound only"
    history: List[Dict[str, Any]] = [
        {"role": "developer", "content": [{"type": "input_text", "text": INSTRUCTIONS.format(cams=note)}]},
        {"role": "user", "content": content},
    ]
    total = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0}
    usd, sent = 0.0, {"frames": 0, "audio_s": 0.0, "bytes": 0}
    for rnd in range(1, MAX_ROUNDS + 1):
        left = deadline - time.monotonic()
        if left < 2:
            raise TimeoutError(f"no answer within {TIMEOUT_S:.0f} s")
        body: Dict[str, Any] = {"model": MODEL, "input": history, "store": False,
                                "reasoning": {"effort": REASONING}, "include": ["reasoning.encrypted_content"]}
        if tools:
            body.update(tools=tools, parallel_tool_calls=PARALLEL)
        resp = post(body, left)
        u = resp.get("usage") or {}
        usd += _cost(u)
        total["input_tokens"] += u.get("input_tokens", 0)
        total["cached_tokens"] += (u.get("input_tokens_details") or {}).get("cached_tokens", 0) or 0
        total["output_tokens"] += u.get("output_tokens", 0)
        if resp.get("status", "completed") != "completed":
            raise RuntimeError(f"Astra response {resp.get('status')}")
        calls = [it for it in resp.get("output", []) if it.get("type") in ("video_metadata_call", "video_read_call")]
        if not calls:
            return {"answer": _text(resp) or "(no answer)", "rounds": rnd, "usage": total, "usd": usd, "sent": sent}
        for it in calls:                                  # only our own clips, never a model-chosen source
            if it.get("video_id") not in clip.videos or it.get("file_id") or it.get("execution") not in ("client", None):
                raise RuntimeError("Astra asked for a video we did not offer")
        for it in resp.get("output", []):                 # replay output in order, incl. encrypted reasoning
            it = dict(it)
            if it.get("type") == "video_read_call":
                it["execution"] = "client"
            history.append(it)
        for c in calls:
            if c["type"] == "video_metadata_call":
                history.append({"type": "video_metadata_call_output", "execution": "client",
                                "call_id": c["call_id"], "output": clip.metadata(c["video_id"])})
                continue
            out = read_segment(clip, c) if c.get("status", "completed") == "completed" else "The read call is incomplete."
            if isinstance(out, dict):
                sent["frames"] += len(out.get("frames", []))
                sent["bytes"] += sum(len(f["image_url"]) for f in out.get("frames", []))
                if "audio" in out:
                    sent["audio_s"] += float(c["end_seconds"]) - float(c["start_seconds"])
                    sent["bytes"] += len(out["audio"]["audio_url"])
            history.append({"type": "video_read_call_output", "execution": "client", "call_id": c["call_id"],
                            "status": "completed", "output": out})
    raise RuntimeError(f"no answer after {MAX_ROUNDS} reads")


# ── budget + audit log ──────────────────────────────────────────────────────
def _calls_last_hour(now: float) -> int:
    try:
        n = 0
        for line in LOG_FILE.read_text().splitlines()[-500:]:
            try:
                if json.loads(line).get("ts", 0) > now - 3600:
                    n += 1
            except Exception:
                pass
        return n
    except FileNotFoundError:
        return 0


def _log(row: Dict[str, Any]) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a") as f:
            f.write(json.dumps(row) + "\n")
    except Exception as e:  # pragma: no cover - logging must never break the tool
        logger.warning(f"watch log: {e}")


def _wait_for_own_move() -> None:
    """Motion tools return before the wheels stop: let a move this process started finish (and
    reach the telemetry, ~0.5 s behind) before looking for it."""
    try:
        from ._drive_engine import ENGINE
        if ENGINE.moving():
            ENGINE.wait_idle(min(ENGINE.remaining_s() + 1.0, float(MAX_SECONDS)))
            time.sleep(0.6)
    except Exception:
        pass


@tool
def rover_watch(question: str, seconds: float = 0.0, cameras: str = "front", audio: bool = True,
                mode: str = "recent", source: str = "live", episode: int = -1,
                start: float = 0.0) -> Dict[str, Any]:
    """Watch and listen: ask about the last few seconds of video and sound, the next few, the
    last move Scout made, or a recording.

    Use it for what a single photo can't show: "what just happened?", "did something move
    behind you?", "what's that noise?", "where did the ball go?", "watch me do this", and
    after a rover_move/rover_navigate, "did I get through the door?" (mode="last_move").
    For "what do you see right now" use rover_see instead: it is instant. This takes ~5-15 s,
    so say a few words first ("let me rewind...").

    Args:
        question: what to find out, in plain words.
        seconds: how much to watch. Live: 2-30 (default 8). Recordings: up to 120 from
            `start` (default: the whole episode, up to 120).
        cameras: "front" (default), "rear", "both", or "none" for sound only.
        audio: include the microphone (default True).
        mode: live only. "recent" = the last N seconds (default); "next" = wait N seconds,
            then watch them; "last_move" = replay Scout's last move, from just before the
            wheels started until they stopped (`seconds` is ignored).
        source: "live" (default) = the rover now. Or a recording: a dataset folder such as
            "datasets/scout__earth-rover-mini-20261210/thinker" (an unknown name lists the
            recent ones) or a video file under datasets/ or captures/.
        episode: for a dataset folder, which episode (-1 = the latest).
        start: for recordings, seconds into the episode or video to start watching.

    Returns:
        Dict with status and a short text answer (what happened, where, when).
    """
    t_start = time.time()
    question = (question or "").strip()
    if not question:
        return error_result("Ask a question about what to watch for.")
    cameras = (cameras or "front").lower().strip()
    cams = {"front": ["front"], "rear": ["rear"], "both": ["front", "rear"], "none": []}.get(cameras)
    if cams is None:
        return error_result("cameras must be front, rear, both or none")
    if not cams and not audio:
        return error_result("Nothing to watch: pick a camera or turn audio on.")
    mode = (mode or "recent").lower().strip()
    if mode not in ("recent", "next", "last_move"):
        return error_result("mode must be recent, next or last_move")
    src = (source or "live").strip()
    live = src.lower() in ("", "live")
    if not live and mode != "recent":
        return error_result(f"mode={mode} is for the live rover; for a recording use start and seconds.")
    if _calls_last_hour(t_start) >= MAX_PER_HOUR:
        return error_result(f"Watch budget used up ({MAX_PER_HOUR}/hour). Use rover_see for now.")

    row: Dict[str, Any] = {"ts": t_start, "question": question[:200], "cameras": cameras, "mode": mode,
                           "model": MODEL}
    if not live:
        if not cams:
            return error_result("Recordings are watched with a camera: front, rear or both.")
        try:
            clip = load_recording(src, cams, episode, start,
                                  float(seconds) if seconds and seconds > 0 else MAX_RECORDED_SECONDS, audio)
        except ValueError as e:
            return error_result(str(e))
        except Exception as e:
            return error_result(f"Couldn't read that recording: {e}")
        seconds, what = clip.duration, clip.label
        row.update(source=src, episode=episode, start=start)
    else:
        end = None
        if mode == "last_move":
            _wait_for_own_move()
            spans = wheel_spans(_hub_window("data", MAX_SECONDS))
            if not spans:
                return error_result("Scout's wheels haven't turned in the last 30 s, so there's no move to replay. "
                                    "Use mode='recent' for the last few seconds.")
            a, b = spans[-1]
            end = b + MOVE_PAD_S[1]
            if end > time.time():                       # let the camera catch up with the wheels
                time.sleep(min(end - time.time(), 3.0))
            now = time.time()
            seconds = max(2.0, min(now - (a - MOVE_PAD_S[0]), MAX_SECONDS))
            what = f"the last move ({b - a + 0.1:.1f} s of driving)"
        else:
            seconds = max(2.0, min(float(seconds or 8.0), MAX_SECONDS))
            if mode == "next":
                time.sleep(seconds)
            what = f"{seconds:.0f} s"
        clip = freeze_clip(cams, seconds, audio, end=end) if end else freeze_clip(cams, seconds, audio)
        if cams and not clip.videos:
            return error_result("No recent camera frames in the media hub: is the rover awake and streaming?")
        frozen = [c for c, v in clip.videos.items() if len(v.frames) < 2 and clip.duration >= 2]
        if frozen and len(frozen) == len(clip.videos):
            return error_result(f"The {' and '.join(frozen)} camera shows one unchanging image: the rover's video "
                                "isn't streaming yet (asleep or still connecting). Try rover_see, or wait a moment.")
        if not cams and clip.audio is None:
            return error_result("No recent microphone audio in the media hub.")
    row.update(seconds=round(seconds, 2), audio=bool(clip.audio is not None),
               clip_frames={k: len(v.frames) for k, v in clip.videos.items()})
    try:
        res = ask_astra(clip, question)
    except Exception as e:
        row.update(ok=False, error=str(e)[:200], latency_s=round(time.time() - t_start, 2))
        _log(row)
        return error_result(f"Couldn't watch: {e}")
    row.update(ok=True, rounds=res["rounds"], usage=res["usage"], usd=round(res["usd"], 5),
               sent=res["sent"], latency_s=round(time.time() - t_start, 2), answer=res["answer"][:300])
    _log(row)
    return ok_result(f"{res['answer']}\n(watched {what} {cameras}"
                     f"{' + sound' if clip.audio is not None else ''}, {row['latency_s']:.0f} s, ${res['usd']:.3f})")

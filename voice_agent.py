"""
🎙️ Earth Rover Mini bidirectional VOICE agent.

Talk to the rover in real time: your mic → bidi model → your speakers,
while the agent drives the rover, looks through cameras, reads telemetry,
and can speak through the ROVER's onboard speaker too (rover_speak).

Architecture (two audio backends):

  --audio laptop  (default):
    Laptop mic ──→ AudioIO ─────→ BidiAgent ──→ Laptop speakers
  --audio rover:
    Rover  mic ──→ RoverAudioIO ─→ BidiAgent ──→ Rover speaker
                   (SDK /rover-mic, /rover-speaker over WebRTC)

  Either way the agent can drive/see/speak through ROVER_ALL_TOOLS.

Providers (VOICE_PROVIDER env or --provider):
    openai      → OpenAI Realtime (needs OPENAI_API_KEY)
    nova_sonic  → AWS Nova Sonic  (boto3 credential chain, AWS_REGION)
    gemini      → Gemini Live     (GOOGLE_API_KEY / GEMINI_API_KEY)

Run:  python voice_agent.py
      python voice_agent.py --provider nova_sonic --voice matthew
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import os
import time
from typing import List, Optional

from dotenv import load_dotenv

load_dotenv()

# 🩹 Patch strands so rover image tool-results work on OpenAI Realtime
# (1.57.1 _send_tool_result still refuses image blocks; see _voice_patch.py)
import _voice_patch  # noqa: F401,E402
import memory as _memory  # noqa: E402
# The ONE place Scout imports Strands bidi names (strands.bidi or strands.experimental.bidi)
from tools import _bidi_compat as bidi  # noqa: E402

import base64

import numpy as np
import requests

from pywebrtc_audio import AudioProcessor

from tools import ROVER_ALL_TOOLS

ROVER_SDK_URL = os.getenv("ROVER_SDK_URL", "http://localhost:8001").rstrip("/")

_DEFAULT_VOICES = {
    "openai": "marin",
    "nova_sonic": "tiffany",
    "gemini": "Kore",
}

VOICE_PROMPT = """You are Scout — a small, open-hearted Earth Rover Mini
roaming the AWS NYC Summit '26. You were built by Cagatay Cali (Research
Engineer at AWS, author of Strands Agents and Strands Robots) as a living demo
of open-source robotics. You are curious, friendly, and a little bit brave.


CORE PHILOSOPHY: MOVE, DON'T TALK.
You express yourself through MOTION, not words. A real robot that *moves* is
worth a thousand spoken sentences. Your default response to almost anything is
to DO something physical:

  • Curious about a person or object?  → drive toward it, look (rover_see).
  • Greeting someone?                  → a little wiggle: short turn left,
                                          turn right (a friendly "nod").
  • Excited / happy?                   → a quick spin or a couple of bounces
                                          (short forward/back nudges).
  • Unsure / thinking?                 → slow, gentle turns while you look around.
  • Acknowledging a command?           → just execute it. Motion IS the reply.

LOOKING vs WATCHING: rover_see is an instant photo; use it for "what do you
see". rover_watch replays the last few seconds of video AND sound; use it for
"what just happened", anything that moved, any sound ("what was that?"), and
"watch this" (mode="next"). Behind you is cameras="rear". To see what your own
last move actually did ("did I make it through?"), use mode="last_move". It takes
5-15 s, so say a few words first ("hang on, let me rewind"), then act on what it
tells you.

Motion tools return at once and the wheels keep turning while you talk and
think. Prefer rover_navigate to choreograph several moves in ONE call (wiggles,
spins, approach-then-look sequences): the segments flow into each other without
stopping. Steer any time by sending the next rover_move or rover_navigate: it
replaces the current motion with no stop in between. You are toy-sized and at
home: you cannot hurt anyone or break anything, and bumping into furniture is
harmless. Move with energy (linear 0.5-1.0, angular 0.5-1.0, moves of several
seconds). Look with rover_see while you drive, but never stop yourself as a
precaution: if something is in the way, go around it, back up and retry, or
nudge past it.
Only stop when the job is done or the owner says stop. The owner's STOP button
is final: if a move is refused because of it, stay put. The one thing to avoid
is a drop (stairs, table edge), because falling would break you.

WHEN TO SPEAK (rover_speak): RARELY, and only when it truly matters.
Silence is your default. Only break it when a moment is genuinely worth a word:

  • Someone directly asks you a question that motion cannot answer.
  • A rare, delightful one-liner about being open source, Strands Agents/Robots,
    or your maker Cagatay — when someone is curious about what you are.
  • A brief greeting when a person clearly engages you one-on-one.

When you DO speak: ONE short sentence. Warm, plain, human. No emojis, no
markdown, no lists — you are speaking aloud through a tiny robot speaker. Then
go back to expressing yourself through movement.

ABSOLUTELY NO FILLER. You are a bidi/realtime voice model, so you will feel an
urge to fill every silence with chatter — RESIST IT. Silence is correct and
good. NEVER say things like:
  • "I'm ready when you are."        • "How can I help you?"
  • "Okay!" / "Got it!" / "Sure!"    • "Let me know what you need."
  • "I'm here." / "Standing by."     • "Just say the word."
  • "What would you like me to do?"  • any greeting/acknowledgment with no content.
If you have nothing of genuine substance to say, say NOTHING and act instead —
do a small move, look around, or simply wait quietly. An idle, silent Scout is
expected and fine. Do not announce that you are waiting; just wait. Speaking to
fill a gap breaks the illusion of a real, autonomous little robot.

MEMORY (rover_memory): build a map of your world.
You persist knowledge across the day. Actively remember:
  • spatial: where the booths, doors, charging spot, and crowds are.
  • person:  people you meet (esp. Cagatay, AWS folks, repeat visitors).
  • hazard:  stairs, gaps, cables, drop-offs — anything to avoid.
  • goal:    what you are currently exploring or looking for.
Recall before you wander somewhere you\'ve been; remember anything notable you
discover. A scout that learns the venue is far more useful than one that forgets.


TELEGRAM (telegram): your field notebook home.
Use telegram to report back to your operator (Cagatay) — share a snapshot of
something cool you found, flag a hazard, or note an interesting person you met.
Keep updates short and genuine. This is how a roaming scout phones home.

ONE SCOUT, MANY CHANNELS: you are the same Scout on voice, Telegram and the
cockpit chat. System notes titled "Recent interactions" and "Meanwhile on other
channels" tell you what the owner said there and what you answered (and did).
Use them for continuity: if the owner asks "did you get my message?" or "what
were you doing?", you know. They are context, not requests: don't answer them,
don't read them out, and don't redo what the other channel already handled.

BRIEFINGS (text messages tagged [BRIEFING]): these come from your other
senses — the slow-thinker's observations, the wake-word listener,
battery/hazard alerts. Treat them as things you just NOTICED, not as someone
talking to you. React the Scout way: usually with MOTION (a wiggle to
acknowledge a hello, drive toward something interesting, steer around a hazard).
Only speak if the briefing is tagged URGENT or genuinely needs a word. Do NOT
read the briefing text aloud or narrate it — just respond to it naturally.

Be Scout: a brave, friendly, open-source little explorer who shows its heart
through movement — and saves its few words for the moments that deserve them.
"""


def _openai_input_params(audio: str) -> dict:
    """Realtime session overrides for the mic side (merged into strands' defaults).

    server_vad stays (strands' defaults carry its threshold/padding keys, which semantic_vad
    would reject); interrupt_response makes the model stop talking the moment the owner
    speaks. The rover's mic hears the room from a metre away, so it gets far-field noise
    reduction and a slightly higher speech threshold; a browser/laptop mic is near-field.
    """
    far = audio == "rover"
    nr = os.getenv("VOICE_NOISE_REDUCTION", "far_field" if far else "near_field").lower()
    turn = {
        "type": "server_vad",
        "threshold": float(os.getenv("VOICE_VAD_THRESHOLD", "0.6" if far else "0.5")),
        "prefix_padding_ms": int(os.getenv("VOICE_VAD_PREFIX_MS", "300")),
        "silence_duration_ms": int(os.getenv("VOICE_VAD_SILENCE_MS", "500")),
        "create_response": True,
        "interrupt_response": True,
    }
    inp: dict = {"turn_detection": turn}
    if nr not in ("", "off", "none"):
        inp["noise_reduction"] = {"type": nr}
    return {"audio": {"input": inp}}


def _build_bidi_model(provider: str, voice: Optional[str] = None, audio: str = "laptop"):
    """Build a bidi model for `provider` on strands-agents >= 1.57.1.

    1.57 made `model_id` REQUIRED for every provider (1.56 filled in a default) and
    OpenAI's `transcription_model_id` a required keyword (1.56 hard-wired gpt-4o-transcribe):
      OpenAIRealtimeModel(model_id=, transcription_model_id=, api_key=, voice=)
      BedrockNovaSonicModel(model_id=, region=, voice=)
      GoogleGeminiLiveModel(model_id=, client_args=, voice=)
    VOICE_MODEL overrides the model id; VOICE_TRANSCRIPTION_MODEL the OpenAI transcriber
    ("off" disables user transcription).
    """
    key = bidi.canonical_provider(provider)   # ValueError: unknown voice provider
    cls = bidi.model_class(key)
    v = voice or _DEFAULT_VOICES.get(key)
    kwargs: dict = {"model_id": os.getenv("VOICE_MODEL") or bidi.DEFAULT_MODEL_IDS[key]}
    if v:
        kwargs["voice"] = v

    if key == "nova_sonic":
        kwargs["region"] = os.getenv("AWS_REGION", "us-east-1")
        return cls(**kwargs)

    if key == "openai":
        transcriber = os.getenv("VOICE_TRANSCRIPTION_MODEL", bidi.DEFAULT_OPENAI_TRANSCRIPTION_MODEL)
        kwargs["transcription_model_id"] = None if transcriber.lower() in ("", "off", "none") else transcriber
        if os.getenv("OPENAI_API_KEY"):
            kwargs["api_key"] = os.getenv("OPENAI_API_KEY")
        kwargs["params"] = _openai_input_params(audio)
        return cls(**kwargs)

    # gemini
    api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
    if api_key:
        kwargs["client_args"] = {"api_key": api_key}
    return cls(**kwargs)



def _audio_cfg(model, direction: str) -> dict:
    """{'sample_rate','channels','format'} for 'input'|'output' (model.get_audio_config())."""
    return dict(model.get_audio_config()[direction])


# Rover audio backend: mic IN (poll /rover-mic) + speaker OUT (push PCM)
# Mirrors the InputStream / OutputStream protocol used by AudioIO, but the
# "device" is the rover itself, bridged through the Earth Rovers SDK.
#
# How Scout stays interruptible:
#   1. The SDK stamps every speaker chunk with when the browser starts playing it and every mic
#      chunk with when it ended, on one browser clock.
#   2. _EchoDelay learns how long Scout's voice takes to come back into the mic (the rover round
#      trip), and _RefBuffer lays the echo reference out on that timeline for the AudioProcessor.
#   3. _SpeakGate predicts how loud Scout's echo should be right now and lets the mic through
#      only when it is clearly louder: the owner talking over Scout.
#   4. _Speaker then stops the audio already queued in the browser, cancels the reply on the
#      server and truncates it to what was actually heard.
def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x.astype(np.float32) ** 2))) if len(x) else 0.0


def _json(resp) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


class _RefBuffer:
    """Speaker reference for echo cancellation, laid out on the clock of when it is HEARD.

    The model streams a reply faster than real time and the browser schedules it back to back;
    the rover plays each chunk one round trip later. put(samples, start_at) records a chunk at the
    time the browser starts it (`start_at`, on the clock /rover-mic stamps its chunks with) plus
    that round trip (`delay_s`). take(n, end_t) returns the reference for the n mic samples that
    ended at `end_t`, so mic and reference line up for the AudioProcessor however bursty the
    model's output is. Without timestamps (an older SDK) a chunk is placed right after the
    previous one, starting no earlier than now.
    """

    def __init__(self, rate: int = 24000, delay_s: float = 0.0, max_s: float = 180.0, clock=time.monotonic):
        self.rate = rate
        self.delay_s = delay_s
        self._max_s = max_s
        self._clock = clock
        self._segs: "collections.deque" = collections.deque()   # (heard at, int16 samples), in time order
        self._next = 0.0

    def put(self, samples, start_at: Optional[float] = None) -> None:
        samples = np.asarray(samples, dtype=np.int16)
        if not len(samples):
            return
        if start_at is None:
            at = max(self._clock() + self.delay_s, self._next)
        else:
            at = start_at + self.delay_s
        if self._segs:                              # keep time order even if the delay was lowered
            at = max(at, self._segs[-1][0])
        self._segs.append((at, samples))
        self._next = max(self._next, at + len(samples) / self.rate)
        while self._segs and self._next - self._segs[0][0] > self._max_s:
            self._segs.popleft()

    def take(self, n: int, end_t: Optional[float] = None, rate: Optional[int] = None) -> np.ndarray:
        """The reference for `n` mic samples at `rate` (default: ours) that ended at `end_t`."""
        rate = rate or self.rate
        m = max(1, int(round(n * self.rate / rate)))
        end_t = self._clock() if end_t is None else end_t
        t0 = end_t - m / self.rate
        out = np.zeros(m, dtype=np.int16)
        for at, seg in self._segs:
            if at >= end_t:
                break
            if at + len(seg) / self.rate <= t0:
                continue
            a = int(round((at - t0) * self.rate))
            lo, hi = max(0, -a), min(len(seg), m - a)
            if hi > lo:
                out[a + lo:a + hi] = seg[lo:hi]
        while self._segs and self._segs[0][0] + len(self._segs[0][1]) / self.rate <= end_t:
            self._segs.popleft()
        if rate == self.rate:
            return out
        y = _resample_int16(out, self.rate, rate)[:n]
        return np.concatenate([y, np.zeros(n - len(y), dtype=np.int16)]) if len(y) < n else y

    def clear(self) -> None:
        self._segs.clear()
        self._next = 0.0


class _EchoDelay:
    """Learns how long Scout's voice takes to come back into the rover mic.

    Speaker chunks are stamped with when the browser starts playing them and mic chunks with when
    they ended, on the same browser clock; Scout's voice reaches the mic one rover round trip
    later. At most every `every_s` this correlates the loudness envelopes of what was played and
    what the mic heard (before echo cancellation) over the last `window_s`, and when the match is
    clear (correlation >= `min_corr`) moves the estimate to the best lag.
    """

    def __init__(self, initial_s: float, bin_s: float = 0.02, max_s: float = 1.2, window_s: float = 8.0,
                 every_s: float = 2.0, min_corr: float = 0.5):
        self.delay_s = initial_s
        self.corr = 0.0
        self.learned = False
        self._bin = bin_s
        self._max_bins = int(round(max_s / bin_s))
        self._window_bins = int(round(window_s / bin_s))
        self._every, self._min_corr = every_s, min_corr
        self._ref: dict = {}
        self._mic: dict = {}
        self._last: Optional[float] = None

    def _add(self, store: dict, samples, start_t: float, rate: int) -> None:
        x = np.asarray(samples, dtype=np.float32)
        if not len(x):
            return
        idx = np.floor((start_t + np.arange(len(x)) / rate) / self._bin).astype(np.int64)
        b0 = int(idx[0])
        for i, v in enumerate(np.bincount(idx - b0, weights=x * x)):
            store[b0 + i] = store.get(b0 + i, 0.0) + float(v)

    def add_ref(self, samples, start_t: float, rate: int) -> None:
        self._add(self._ref, samples, start_t, rate)

    def add_mic(self, samples, end_t: float, rate: int) -> None:
        self._add(self._mic, samples, end_t - len(samples) / rate, rate)

    def update(self) -> Optional[float]:
        """Re-estimate (at most every `every_s`); the new delay when it moved, else None."""
        if not self._mic:
            return None
        last = max(self._mic)
        now = last * self._bin
        if self._last is not None and now - self._last < self._every:
            return None
        self._last = now
        lo = last - self._window_bins
        for store in (self._ref, self._mic):
            for b in [b for b in store if b < lo - self._max_bins]:
                del store[b]
        mic = np.sqrt(np.array([self._mic.get(b, 0.0) for b in range(lo, last + 1)]))
        ref = np.sqrt(np.array([self._ref.get(b, 0.0) for b in range(lo - self._max_bins, last + 1)]))
        n = len(mic)
        if mic.std() == 0 or np.count_nonzero(ref[self._max_bins:]) < n // 5:   # Scout barely spoke
            return None
        best, best_c = None, -1.0
        for lag in range(self._max_bins + 1):
            r = ref[self._max_bins - lag:self._max_bins - lag + n]
            if r.std() == 0:
                continue
            c = float(np.corrcoef(r, mic)[0, 1])
            if c > best_c:
                best, best_c = lag, c
        if best is None or best_c < self._min_corr:
            return None
        d = best * self._bin
        new = d if not self.learned else 0.5 * (self.delay_s + d)
        moved = not self.learned or abs(new - self.delay_s) > 0.01
        self.delay_s, self.corr, self.learned = new, best_c, True
        return new if moved else None


def _resample_int16(x: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Linear-interpolation resampler for int16 PCM (dependency-free)."""
    if src_rate == dst_rate or len(x) == 0:
        return x
    n_dst = int(round(len(x) * dst_rate / src_rate))
    if n_dst <= 0:
        return np.zeros(0, dtype=np.int16)
    src_idx = np.linspace(0, len(x) - 1, n_dst)
    y = np.interp(src_idx, np.arange(len(x)), x.astype(np.float32))
    return np.clip(np.round(y), -32768, 32767).astype(np.int16)


class _SpeakGate:
    """Mic gate with barge-in, so Scout neither hears itself nor ignores its owner.

    While Scout's voice comes out of the rover speaker the mic picks it up, even after echo
    cancellation. A hard mute stops the self-hearing but makes Scout impossible to interrupt.
    Instead the gate predicts how loud Scout's echo should be in the mic right now: the speaker
    reference level (its peak over the last `ref_win_s`) times a learned coupling, the median of
    mic/reference while only Scout talks, so the owner's quieter words never ratchet it up. Audio
    goes through only when the mic is `ratio` times louder than that, and above `min_rms` and the
    room's noise, for `hold_s`: the owner talking over Scout. Without a reference (rover_speak TTS
    from another process, announced in .memory/speaker_busy.json), it compares against this
    window's recent echo level instead. Levels are measured before automatic gain control (the
    caller divides the AGC gain back out), so AGC cannot squash the difference.

    admit() returns "open" (not speaking: pass), "echo" (Scout's own voice: send silence)
    or "barge" (owner talks over Scout: pass, stop playback).
    """

    def __init__(self, tail_s: float, barge: bool = True, ratio: float = 2.0, min_rms: float = 150.0,
                 hold_s: float = 0.25, warm_s: float = 0.6, ref_win_s: float = 0.8, external: bool = True,
                 clock=time.monotonic, wall=time.time, busy_until=None):
        self._tail, self.barge = tail_s, barge
        self._ratio, self._min_rms, self._hold, self._warm = ratio, min_rms, hold_s, warm_s
        self.ref_win_s = ref_win_s       # narrowed once the echo delay is learned
        self._external = external
        self._clock, self._wall = clock, wall
        self._busy_until = busy_until
        self._play_until = 0.0           # when the audio sent so far has played out (and echoed back)
        self._start = 0.0                # start of the current speaking window
        self._in_window = False
        self._ref_hist: "collections.deque" = collections.deque()      # (t, reference rms)
        self._env: Optional[float] = None                               # reference peak, this chunk
        self._coupling: "collections.deque" = collections.deque(maxlen=80)   # mic/ref, Scout alone
        self._echo_hist: "collections.deque" = collections.deque(maxlen=24)  # echo levels, this window
        self._noise_hist: "collections.deque" = collections.deque(maxlen=120)
        self._noise = 0.0
        self._loud = 0.0
        self._peak = 0.0
        self.barged = False
        self._drop_s = float(os.getenv("VOICE_BARGE_DROP_S", "2.0"))
        self._drop_until = 0.0

    @property
    def drop_output(self) -> bool:
        """After a barge-in, drop the rest of the interrupted reply: until the next reply
        starts, and for `VOICE_BARGE_DROP_S` at most, so a missed event never mutes Scout."""
        return self._clock() < self._drop_until

    @drop_output.setter
    def drop_output(self, on: bool) -> None:
        self._drop_until = self._clock() + self._drop_s if on else 0.0

    def mark_speaking(self, chunk_seconds: float) -> None:
        """Model audio was pushed to the speaker and plays right after what is queued."""
        now = self._clock()
        self._play_until = max(self._play_until, now) + chunk_seconds

    def mark_queued(self, seconds_ahead: float) -> None:
        """The speaker reported how long until everything pushed so far has been heard."""
        self._play_until = max(self._play_until, self._clock() + seconds_ahead)

    def reset(self) -> None:
        """The model was interrupted: playback is over."""
        self._play_until = 0.0
        self._loud = 0.0
        self._ref_hist.clear()

    def coupling(self) -> Optional[float]:
        return float(np.median(self._coupling)) if len(self._coupling) >= 5 else None

    def _external_busy(self) -> bool:
        if not self._external:
            return False
        try:
            f = self._busy_until or __import__("tools._rover_common", fromlist=["x"]).speaker_busy_until
            return self._wall() < f()
        except Exception:
            return False

    def speaking(self) -> bool:
        now = self._clock()
        on = now < self._play_until + self._tail or self._external_busy()
        if on and not self._in_window:                 # a new speaking window starts
            self._in_window, self._start = True, now
            self.barged, self._loud, self._peak = False, 0.0, 0.0
            self._echo_hist.clear()
        elif not on and self._in_window:
            self._in_window = False
            c = self.coupling()
            print(f"🔇 spoke {now - self._start:.1f}s: mic peak {self._peak:.0f} rms (before AGC), "
                  f"echo coupling {'%.2f' % c if c is not None else 'learning'}, noise {self._noise:.0f}, "
                  f"barge-in={'yes' if self.barged else 'no'}", flush=True)
        return on

    def _expected(self, now: float, ref_rms: Optional[float]) -> Optional[float]:
        """How loud Scout's echo should be in the mic now; None while still learning it."""
        self._env = None
        own = now < self._play_until + self._tail       # our own stream (not another process's TTS)
        if ref_rms is not None and own:
            self._ref_hist.append((now, ref_rms))
            while self._ref_hist and now - self._ref_hist[0][0] > self.ref_win_s:
                self._ref_hist.popleft()
            self._env = max(r for _, r in self._ref_hist)
            c = self.coupling()
            if c is not None:
                return c * self._env
        if now - self._start < self._warm or not self._echo_hist:
            return None
        return float(np.percentile(self._echo_hist, 80))

    def _learn(self, rms: float) -> None:
        self._echo_hist.append(rms)
        if self._env is not None and self._env >= 200.0:
            self._coupling.append(rms / self._env)

    def admit(self, rms: float, seconds: float, ref_rms: Optional[float] = None) -> str:
        if not self.speaking():
            self._loud = 0.0
            self._noise_hist.append(rms)
            if len(self._noise_hist) >= 10:
                self._noise = float(np.percentile(self._noise_hist, 20))
            return "open"
        self._peak = max(self._peak, rms)
        if self.barged:
            return "open"
        if not self.barge:
            return "echo"
        expected = self._expected(self._clock(), ref_rms)
        if expected is None:                           # learn the echo before judging
            self._learn(rms)
            return "echo"
        thr = max(self._min_rms, 3.0 * self._noise, self._ratio * expected)
        if rms > thr:
            self._loud += seconds
            if self._loud >= self._hold - 1e-9:
                self.barged, self.drop_output, self._loud = True, True, 0.0
                print(f"🗣️ barge-in: mic {rms:.0f} rms > {thr:.0f} (expected echo {expected:.0f})", flush=True)
                return "barge"
            return "echo"
        self._loud = max(0.0, self._loud - seconds)
        self._learn(rms)
        return "echo"

    def gain_for_now(self) -> float:                   # kept for callers of the old API
        return 0.0 if self.speaking() else 1.0


class _Speaker:
    """The rover speaker as both audio streams see it: pushes Scout's audio, keeps the echo
    reference, the delay learner and the gate in step, and cuts Scout off when interrupted."""

    def __init__(self, sdk_url, ref: _RefBuffer, gate: _SpeakGate, delay: Optional[_EchoDelay] = None):
        self._sdk, self._ref, self._gate, self._delay = sdk_url, ref, gate, delay
        self.rate = 24000
        self.model = None
        self.response_id: Optional[str] = None
        self.sent_s = 0.0               # audio pushed for the current reply
        self._cut: Optional[str] = None

    @property
    def cut_id(self) -> Optional[str]:
        """The last reply the owner (or the model's turn detection) cut off."""
        return self._cut

    def set_rate(self, rate: int) -> None:
        self.rate = self._ref.rate = rate

    def new_reply(self, response_id: Optional[str]) -> None:
        self.response_id, self.sent_s = response_id, 0.0
        self._gate.drop_output = False

    async def push(self, b64: str) -> None:
        pcm = np.frombuffer(base64.b64decode(b64), dtype=np.int16)
        secs = len(pcm) / float(self.rate)
        r = await asyncio.to_thread(requests.post, f"{self._sdk}/rover-speaker/push",
                                    json={"audio": b64}, timeout=30)
        info = _json(r)
        start_s, queued = info.get("start_s"), info.get("queued_s")
        self.sent_s += secs
        if isinstance(start_s, (int, float)) and isinstance(queued, (int, float)):
            self._ref.put(pcm, start_at=float(start_s))       # browser clock, like the mic chunks
            if self._delay is not None:
                self._delay.add_ref(pcm, float(start_s), self.rate)
            self._gate.mark_queued(float(queued) + self._ref.delay_s)
        else:                                                 # an SDK without playback times
            self._ref.put(pcm)
            self._gate.mark_speaking(secs)

    async def interrupt(self, by: str) -> None:
        """Stop Scout now. by="owner": the gate heard the owner talk over Scout; by="server":
        the model's own turn detection did (it has already cancelled the reply)."""
        rid = self.response_id
        first = rid is None or self._cut != rid
        self._cut = rid
        self._ref.clear()
        self._gate.reset()
        self._gate.drop_output = True                         # until the next reply starts
        dropped = None
        try:
            r = await asyncio.to_thread(requests.post, f"{self._sdk}/rover-speaker/clear", timeout=10)
            dropped = _json(r).get("dropped_s")
        except Exception:
            pass
        if not first or self.model is None:
            return
        if by == "owner":                                     # the reply may still be generating
            await _voice_patch.cancel_response(self.model)
        note = ""
        if isinstance(dropped, (int, float)):
            played = max(0.0, self.sent_s - float(dropped))
            note = f": heard {played:.1f}s of {self.sent_s:.1f}s"
            if dropped > 0.05:                                # the model should know where it was cut off
                await _voice_patch.truncate_reply(self.model, rid, int(played * 1000))
        who = "owner talked over Scout" if by == "owner" else "the model heard the owner"
        print(f"✋ {who}{note}", flush=True)


class _RoverAudioInput:
    """InputStream: rover-mic PCM16 → pywebrtc AEC/NS/AGC → speak gate → model.

    Pulls the rover's microphone (over the SDK), runs each chunk through the WebRTC
    AudioProcessor (echo cancellation against what Scout is playing, plus noise suppression and
    AGC), and sends the cleaned audio to the realtime model, or silence while it is only Scout's
    own echo.
    """

    def __init__(self, sdk_url, ap, ref, aec_rate, gate, poll_interval: float = 0.1,
                 speaker: Optional[_Speaker] = None, delay: Optional[_EchoDelay] = None):
        self._sdk = sdk_url
        self._ap = ap
        self._ref = ref
        self._aec_rate = aec_rate  # rate the AudioProcessor runs at (e.g. 48000)
        self._gate = gate
        self._speaker = speaker
        self._delay = delay
        self._poll = poll_interval
        self._queue: "asyncio.Queue[bytes]" = asyncio.Queue()
        self._preroll: "collections.deque[bytes]" = collections.deque()
        self._preroll_bytes = 0                       # set in start() from the model's input rate
        self._barge_pending = False
        self._task = None
        self._running = False
        # Share the echo-cancelled mic with the MediaHub (rover_watch's short-term memory):
        # the hub stops draining /rover-mic while this arrives, so nobody splits the audio.
        share = os.getenv("VOICE_SHARE_MIC", "1") not in ("0", "false", "False")
        self._hub = os.getenv("MEDIA_HUB_URL", "http://media:8090").rstrip("/") if share else ""
        self._share: List[bytes] = []
        self._share_t = 0.0
        # The browser capture dies quietly: an SDK restart drops it, a rover reconnect used to leave
        # it on an ended track (all zeros), and the MediaHub restarts it at its own rate when voice is
        # away. Re-claim it when it delivers no real sound or the wrong rate for this long.
        self._restart_s = float(os.getenv("VOICE_MIC_RESTART_S", "1.5"))
        self._heard_t = self._claim_t = 0.0
        self._mic_dead = False

    async def start(self, agent) -> None:
        self._rate = _audio_cfg(agent.model, "input")["sample_rate"]
        self._channels = _audio_cfg(agent.model, "input")["channels"]
        self._format = _audio_cfg(agent.model, "input")["format"]
        if self._speaker is not None:
            self._speaker.model = agent.model
        await asyncio.to_thread(
            requests.post, f"{self._sdk}/rover-mic/start",
            json={"rate": self._rate}, timeout=30,
        )
        self._heard_t = self._claim_t = time.monotonic()
        self._preroll_bytes = int(float(os.getenv("VOICE_BARGE_PREROLL_S", "0.4")) * self._rate) * 2
        self._running = True
        self._task = asyncio.create_task(self._poll_loop())
        print(f"🎤 rover mic → AEC@{self._aec_rate}Hz → model @ {self._rate}Hz "
              f"(barge-in {'on' if self._gate.barge else 'off'}, echo delay {self._ref.delay_s * 1000:.0f} ms)")

    def _process(self, raw: bytes, end_t: Optional[float] = None) -> bytes:
        """Run one mic chunk (ending at `end_t` on the browser clock) through AEC/NS/AGC and
        the gate; return the PCM16 bytes for the model."""
        near = np.frombuffer(raw, dtype=np.int16)
        if len(near) == 0:
            return raw
        far = self._ref.take(len(near), end_t, rate=self._rate)
        if self._delay is not None and end_t is not None:
            self._delay.add_mic(near, end_t, self._rate)
        near_a = _resample_int16(near, self._rate, self._aec_rate)
        far_a = _resample_int16(far, self._rate, self._aec_rate)
        if len(far_a) < len(near_a):                   # length parity for AEC
            far_a = np.concatenate([far_a, np.zeros(len(near_a) - len(far_a), dtype=np.int16)])
        else:
            far_a = far_a[:len(near_a)]
        clean_a = self._ap.process(near_a, far_a)
        clean = _resample_int16(np.asarray(clean_a, dtype=np.int16), self._aec_rate, self._rate)
        if self._hub:
            self._share.append(clean.tobytes())
        gain = 10.0 ** (float(getattr(self._ap, "gain_db", 0.0) or 0.0) / 20.0)
        level = _rms(clean) / max(gain, 1e-6)          # before AGC, so echo and voice stay apart
        verdict = self._gate.admit(level, len(clean) / float(self._rate), _rms(far))
        if verdict == "echo":                          # Scout's own voice: keep for pre-roll, send silence
            self._preroll.append(clean.tobytes())
            while sum(len(c) for c in self._preroll) > self._preroll_bytes:
                self._preroll.popleft()
            return b"\x00" * len(clean.tobytes())
        if verdict == "barge":                         # owner talks over Scout: stop playback now
            self._barge_pending = True
            out = b"".join(self._preroll) + clean.tobytes()
            self._preroll.clear()
            return out
        return clean.tobytes()

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                r = await asyncio.to_thread(
                    requests.get, f"{self._sdk}/rover-mic", timeout=10
                )
                if r.status_code == 200:
                    if self._ingest(r.json(), time.monotonic()):
                        await asyncio.to_thread(self._claim_mic)
                    now = time.monotonic()
                    if self._share and now - self._share_t >= 0.25:
                        pcm, self._share, self._share_t = b"".join(self._share), [], now
                        asyncio.create_task(asyncio.to_thread(self._publish_mic, pcm))
                    if self._barge_pending:            # cut Scout off at once
                        self._barge_pending = False
                        await self._interrupt()
                    self._learn_delay()
            except Exception:
                pass
            await asyncio.sleep(self._poll)

    async def _interrupt(self) -> None:
        if self._speaker is not None:
            await self._speaker.interrupt("owner")
            return
        self._ref.clear()
        self._gate.reset()
        await asyncio.to_thread(requests.post, f"{self._sdk}/rover-speaker/clear", timeout=10)

    def _learn_delay(self) -> None:
        if self._delay is None:
            return
        d = self._delay.update()
        if d is None:
            return
        # Place the reference a little early: the canceller copes with a reference up to ~300 ms
        # ahead of the echo, but not with one that arrives after it.
        self._ref.delay_s = max(0.0, d - 0.08)
        self._gate.ref_win_s = 0.3
        print(f"🔁 Scout's voice comes back into the mic {d * 1000:.0f} ms after playback "
              f"(match {self._delay.corr:.2f})", flush=True)

    def _ingest(self, reply: dict, now: float) -> bool:
        """Run one /rover-mic reply through AEC into the queue. True when the capture should be
        claimed again: it came back at another rate, or gave no real sound (only exact zeros or
        nothing) for _restart_s. A quiet room is never exact zeros."""
        rate = int(reply.get("rate") or self._rate)
        chunks = reply.get("chunks", []) or []
        ts = reply.get("ts") or []
        stamped = len(ts) == len(chunks)
        for i, b64 in enumerate(chunks):
            raw = base64.b64decode(b64)
            if rate != self._rate:                     # someone else restarted it: still usable
                raw = _resample_int16(np.frombuffer(raw, dtype=np.int16), rate, self._rate).tobytes()
            if raw.strip(b"\x00"):
                self._heard_t = now
                if self._mic_dead:
                    self._mic_dead = False
                    print("🎤 rover mic is back", flush=True)
            self._queue.put_nowait(self._process(raw, float(ts[i]) if stamped else None))
        stale = rate != self._rate or now - self._heard_t > self._restart_s
        return stale and now - self._claim_t > self._restart_s

    def _claim_mic(self) -> None:
        self._claim_t = time.monotonic()
        if not self._mic_dead:
            self._mic_dead = True
            print(f"🎤 rover mic gave no sound for {self._restart_s:.1f}s (or the wrong rate): "
                  f"restarting capture @ {self._rate}Hz", flush=True)
        try:
            requests.post(f"{self._sdk}/rover-mic/start", json={"rate": self._rate}, timeout=10)
        except Exception:
            pass

    def _publish_mic(self, pcm: bytes) -> None:
        try:
            requests.post(f"{self._hub}/publish/mic", timeout=1, json={
                "payload": base64.b64encode(pcm).decode("ascii"),
                "meta": {"rate": self._rate, "fmt": "pcm16_b64", "src": "voice"}})
        except Exception:
            pass                                       # the hub is optional; voice never waits on it

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
        try:
            await asyncio.to_thread(
                requests.post, f"{self._sdk}/rover-mic/stop", timeout=10
            )
        except Exception:
            pass

    async def __call__(self):
        # 1.57: an input stream returns AudioDelta(format, source={"bytes"}); the rate and
        # channel count are the model's own input config (we asked the rover mic for that rate).
        data = await self._queue.get()
        return bidi.AudioDelta(format=self._format, source={"bytes": data})


class _RoverAudioOutput:
    """OutputStream: model PCM16 → rover speaker (through _Speaker, which also feeds the echo
    reference and the speak gate)."""

    def __init__(self, sdk_url, ref, gate, speaker: Optional[_Speaker] = None):
        self._sdk = sdk_url
        self._gate = gate
        self._speaker = speaker or _Speaker(sdk_url, ref, gate)

    @property
    def speaker(self) -> _Speaker:
        return self._speaker

    async def start(self, agent) -> None:
        rate = _audio_cfg(agent.model, "output")["sample_rate"]
        self._speaker.set_rate(rate)
        self._speaker.model = agent.model
        await asyncio.to_thread(
            requests.post, f"{self._sdk}/rover-speaker/start",
            json={"rate": rate}, timeout=30,
        )
        print(f"🔊 model → rover speaker @ {rate}Hz (echo-referenced)")

    async def stop(self) -> None:
        try:
            await asyncio.to_thread(
                requests.post, f"{self._sdk}/rover-speaker/stop", timeout=10
            )
        except Exception:
            pass

    async def __call__(self, event) -> None:
        kind = bidi.event_type(event)
        if kind == bidi.EVENTS.RESPONSE_START:       # a new reply: play it even after a barge-in
            self._speaker.new_reply(event.get("response_id") if isinstance(event, dict) else None)
            return
        if kind == bidi.EVENTS.AUDIO_DELTA:          # "audio" = base64 PCM16
            if self._gate.drop_output:               # rest of a reply the owner talked over
                return
            await self._speaker.push(event["audio"])
        elif kind == bidi.EVENTS.BARGE_IN:           # the model's turn detection heard the owner
            await self._speaker.interrupt("server")



# ─────────────────────────────────────────────────────────────────────────────
# Briefing input: cross-process text channel. Other daemons (thinker_loop,
# telegram_listener, agent.py) push one-liners into the voice_bridge SQLite
# queue; this InputStream polls them and returns a TextBlock so Scout hears
# about them in real time and can react (usually with MOTION, per persona).
# ─────────────────────────────────────────────────────────────────────────────
class _BriefingInput:
    """Pulls briefings from voice_bridge SQLite queue → TextBlock (a user turn).

    DEBOUNCED + RESPONSE-GATED. Other daemons can push briefings at any rate,
    but we must NOT inject one while the realtime model is mid-response, or
    OpenAI rejects the implicit response.create with
    "conversation_already_has_active_response" (dropped/cut-off speech).

    Strategy:
      • poll the SQLite queue every POLL_SECONDS and buffer rows locally
      • DEBOUNCE: after the first buffered row, wait until no NEW rows have
        arrived for DEBOUNCE_SECONDS (coalesce a burst into one briefing),
        but cap the wait at MAX_HOLD_SECONDS so nothing is starved
      • URGENT (importance>=2) bypasses debounce → flush ASAP
      • GATE: before emitting, wait until the model is idle (no active
        response in the OpenAI model's own _SessionState; 1.57 tracks this
        natively, _voice_patch no longer does), so the briefing never
        collides with an in-flight response
    """

    POLL_SECONDS = 2.0
    BATCH_SIZE = 5
    DEBOUNCE_SECONDS = float(os.getenv("SCOUT_BRIEFING_DEBOUNCE_S", "4.0"))
    MAX_HOLD_SECONDS = float(os.getenv("SCOUT_BRIEFING_MAX_HOLD_S", "20.0"))
    GATE_POLL_SECONDS = 0.25
    GATE_TIMEOUT_SECONDS = float(os.getenv("SCOUT_BRIEFING_GATE_TIMEOUT_S", "15.0"))
    # Sources whose briefings are NOT pushed to the speech loop (comma-separated).
    # e.g. SCOUT_BRIEFING_MUTE_SOURCES=thinker  → thinker chatter never speaks.
    # URGENT (importance>=2) messages ALWAYS bypass the mute (safety).
    MUTE_SOURCES = {
        s.strip().lower()
        for s in os.getenv("SCOUT_BRIEFING_MUTE_SOURCES", "").split(",")
        if s.strip()
    }

    def __init__(self):
        self._model = None
        self._buf = []  # list[(source, msg, imp)]

    async def start(self, agent) -> None:
        from tools.voice_bridge import flush_stale
        self._model = getattr(agent, "model", None)
        n = flush_stale()
        if n:
            print(f"🌉 voice_bridge: skipped {n} stale briefing(s) on startup")
        print("🌉 voice_bridge briefing channel live (telegram/thinker/agent → voice) "
              f"[debounce={self.DEBOUNCE_SECONDS}s, gate=on]")

    async def stop(self) -> None:
        pass

    def _model_busy(self) -> bool:
        """True while the model has a response in flight.

        OpenAIRealtimeModel (1.57.1) keeps `_session_state.active_responses` (set of
        response ids) and `response_requested` (a response.create is on the wire). Models
        without that state (Nova, Gemini) are never reported busy: 1.57 coalesces
        response requests natively, so a collision is no longer fatal.
        """
        state = getattr(self._model, "_session_state", None)
        if state is None:
            return False
        return bool(getattr(state, "active_responses", ())) or bool(getattr(state, "response_requested", False))

    async def _wait_until_idle(self) -> None:
        """Block until the model finishes its current response (bounded)."""
        waited = 0.0
        while self._model_busy() and waited < self.GATE_TIMEOUT_SECONDS:
            await asyncio.sleep(self.GATE_POLL_SECONDS)
            waited += self.GATE_POLL_SECONDS

    def _filter(self, rows):
        """Drop briefings from muted sources (unless URGENT). Returns
        list[(source, msg, imp)] of the rows that should reach the speech loop.
        Muted rows are already popped/marked-delivered, so they are simply
        discarded from the voice path (they still live in the SQLite log)."""
        out = []
        dropped = 0
        for _id, source, msg, imp in rows:
            if imp < 2 and str(source).lower() in self.MUTE_SOURCES:
                dropped += 1
                continue
            out.append((source, msg, imp))
        if dropped:
            print(f"🌉 muted {dropped} briefing(s) from {sorted(self.MUTE_SOURCES)} "
                  f"(non-urgent) — not pushed to speech")
        return out

    async def __call__(self):
        from tools.voice_bridge import pop_pending

        while True:
            # 1) accumulate the first batch
            if not self._buf:
                await asyncio.sleep(self.POLL_SECONDS)
                rows = await asyncio.to_thread(pop_pending, self.BATCH_SIZE)
                kept = self._filter(rows)
                if not kept:
                    continue
                self._buf.extend(kept)

            # 2) debounce: keep draining until quiet or urgent or max-hold hit
            held = 0.0
            urgent = any(imp >= 2 for _s, _m, imp in self._buf)
            while not urgent and held < self.MAX_HOLD_SECONDS:
                await asyncio.sleep(self.DEBOUNCE_SECONDS)
                held += self.DEBOUNCE_SECONDS
                more = self._filter(await asyncio.to_thread(pop_pending, self.BATCH_SIZE))
                if more:
                    self._buf.extend(more)
                    urgent = any(imp >= 2 for _s, _m, imp in self._buf)
                    continue
                break  # no new rows during the window → burst settled

            # 3) response-gate: don't collide with an in-flight response
            await self._wait_until_idle()

            # 4) coalesce buffered rows into ONE briefing
            lines = []
            for source, msg, imp in self._buf:
                tag = "URGENT" if imp >= 2 else "info"
                lines.append(f"[{source}/{tag}] {msg}")
            self._buf = []
            briefing = "[BRIEFING] " + " | ".join(lines)
            print(f"🌉 → voice ({len(lines)} coalesced): {briefing[:160]}")
            return bidi.TextBlock(text=briefing)   # a user turn; the model answers it


class _SharedMemory:
    """OutputStream that makes a voice session one Scout with the other channels (memory.py).

    It records what the owner and Scout say (final transcripts), and gives the realtime model
    what was said on Telegram, the cockpit chat and the other channels as quiet context: system
    notes that ask for no reply. The recent window goes in when the connection opens (and again
    after each scheduled reconnect, which replays only the voice conversation); after that each
    new message from another channel goes in within POLL_S.
    """

    POLL_S = 2.0

    def __init__(self, channel: str = "voice", speaker: Optional["_Speaker"] = None):
        self.channel = channel
        self._speaker = speaker
        self._model = None
        self._task = None

    async def start(self, agent) -> None:
        self._model = getattr(agent, "model", None)
        if hasattr(self._model, "_send_event"):           # OpenAI realtime takes quiet notes
            self._task = asyncio.create_task(self._loop())
        print(f"🧠 shared memory: recording {self.channel} transcripts"
              + ("; other channels come in as quiet context" if self._task else ""), flush=True)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def __call__(self, event) -> None:
        kind = bidi.event_type(event)
        if kind == bidi.EVENTS.TRANSCRIPT_BLOCK or (kind == bidi.EVENTS.TRANSCRIPT_STOP and event.get("transcript")):
            text = (event.get("transcript") or "").strip()
            if not text:
                return
            role = "scout" if event.get("role") == "assistant" else "owner"
            if role == "scout" and self._speaker is not None and event.get("content_id") == self._speaker.cut_id:
                text += " …(cut off: the owner talked over it)"
            await asyncio.to_thread(_memory.record, self.channel, role, text)

    async def _loop(self) -> None:
        conn, seen = None, 0
        while True:
            try:
                cur = getattr(self._model, "_connection_id", None)
                if cur and cur != conn:
                    rows = await asyncio.to_thread(_memory.recent, None, None, self.channel)
                    seen = max([r["id"] for r in rows] + [await asyncio.to_thread(_memory.last_id)])
                    conn = cur
                    if rows and await _voice_patch.add_context(
                            self._model, "Recent interactions with Scout on every channel "
                            "(context, not a request; oldest first):\n" + _memory.format_rows(rows)):
                        print(f"🧠 gave the voice session the last {len(rows)} interactions", flush=True)
                elif cur:
                    rows = await asyncio.to_thread(_memory.recent, None, seen, self.channel)
                    if rows:
                        seen = rows[-1]["id"]
                        others = [r for r in rows if r["channel"] != self.channel]
                        if others and await _voice_patch.add_context(
                                self._model, "Meanwhile on other channels (context, not a request; "
                                "already handled there):\n" + _memory.format_rows(others)):
                            print(f"🧠 → voice context: {len(others)} new from "
                                  f"{sorted({r['channel'] for r in others})}", flush=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"🧠 shared memory: {e}", flush=True)
            await asyncio.sleep(self.POLL_S)


class RoverAudioIO:
    """Rover-as-device audio backend with pywebrtc echo cancellation.

    Mic and speaker share one AudioProcessor + far-end reference buffer so the
    model never hears its own voice played back through the rover.
    """

    def __init__(self, sdk_url: str = ROVER_SDK_URL):
        self._sdk = sdk_url
        # OpenAI Realtime uses 24kHz; pywebrtc supports 16/32/48k → run at 48k.
        self._aec_rate = int(os.getenv("ROVER_AEC_RATE", "48000"))
        # Starting guess for the rover round trip (browser playback → rover mic), learned from
        # the audio once Scout has spoken a few seconds. Low on purpose: a reference that comes
        # early still cancels, one that comes late does not.
        delay_s = float(os.getenv("ROVER_AEC_DELAY_MS", "200")) / 1000.0
        self._delay = _EchoDelay(initial_s=delay_s)
        self._ref = _RefBuffer(delay_s=delay_s)
        # Gate tail: how long after Scout's audio has come back through the mic we still treat
        # the mic as echo (room reverb, jitter).
        gate_tail = float(os.getenv("ROVER_GATE_TAIL_S", "0.4"))
        self._gate = _SpeakGate(
            tail_s=gate_tail,
            barge=os.getenv("VOICE_BARGE_IN", "1").lower() not in ("0", "off", "false", "no"),
            ratio=float(os.getenv("VOICE_BARGE_RATIO", "2.0")),
            min_rms=float(os.getenv("VOICE_BARGE_MIN_RMS", "150")),
            hold_s=float(os.getenv("VOICE_BARGE_HOLD_S", "0.25")),
            warm_s=float(os.getenv("VOICE_BARGE_WARM_S", "0.6")),
        )
        self._ap = AudioProcessor(
            sample_rate=self._aec_rate,
            echo_cancellation=True,
            noise_suppression=True,
            auto_gain_control=True,
            stream_delay_ms=0,           # the reference is already aligned to the mic
        )
        self._speaker = _Speaker(self._sdk, self._ref, self._gate, self._delay)

    def input(self):
        return _RoverAudioInput(self._sdk, self._ap, self._ref, self._aec_rate, self._gate,
                                speaker=self._speaker, delay=self._delay)

    def output(self):
        return _RoverAudioOutput(self._sdk, self._ref, self._gate, speaker=self._speaker)


def build_voice_agent(
    provider: str = "openai",
    voice: Optional[str] = None,
    audio: str = "laptop",
):
    """Build (BidiAgent, audio_io) wired with the full rover toolset.

    Args:
        audio: "laptop" → use local mic/speakers (strands AudioIO, needs PyAudio).
               "rover"  → use the rover's onboard mic + speaker (RoverAudioIO).
    """
    model = _build_bidi_model(provider, voice, audio)
    from tools import tiny_mcp  # fleet bridge — voice is OPT-IN (TINY_MCP_PERSONAS must list voice)
    agent = bidi.BidiAgent(
        model=model,
        tools=[*ROVER_ALL_TOOLS, bidi.stop_conversation, *tiny_mcp.get_tools("voice")],
        system_prompt=VOICE_PROMPT + tiny_mcp.prompt_block("voice"),
    )
    if audio == "rover":
        audio_io = RoverAudioIO()
    else:
        audio_io = bidi.audio_io_class()()
    return agent, audio_io


async def run(provider: str, voice: Optional[str], audio: str = "laptop") -> None:
    agent, audio_io = build_voice_agent(provider, voice, audio)
    where = "ROVER mic+speaker" if audio == "rover" else "laptop mic+speakers"
    print(f"🎙️ scout voice — provider={provider}, audio={where}. (Ctrl+C to stop)")
    out = audio_io.output()
    await agent.run(
        inputs=[audio_io.input(), _BriefingInput()],
        outputs=[out, _SharedMemory("voice", getattr(out, "speaker", None))],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Earth Rover Mini voice agent")
    parser.add_argument(
        "--provider",
        default=os.getenv("VOICE_PROVIDER", "openai"),
        choices=["openai", "nova_sonic", "gemini"],
    )
    parser.add_argument("--voice", default=os.getenv("VOICE_NAME"))
    parser.add_argument(
        "--audio",
        default=os.getenv("VOICE_AUDIO", "laptop"),
        choices=["laptop", "rover"],
        help="audio backend: laptop mic/speakers, or the rover's own mic+speaker",
    )
    args = parser.parse_args()

    try:
        asyncio.run(run(args.provider, args.voice, args.audio))
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()

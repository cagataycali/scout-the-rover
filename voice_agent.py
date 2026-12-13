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

BRIEFINGS (text messages tagged [BRIEFING]): these come from your other
senses — Telegram messages from Cagatay, the slow-thinker's observations,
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
class _RefBuffer:
    """Shared far-end (speaker) reference ring for echo cancellation.

    The audio we PUSH to the rover speaker is the AEC reference signal.
    The rover MIC (near-end) will contain that signal as acoustic echo.
    We hand matched-length (near, far) pairs to the AudioProcessor so it
    can subtract the echo. All access happens on the asyncio event-loop
    thread, so no lock is needed (HTTP I/O is offloaded but buffer
    mutation occurs back in the loop).
    """

    def __init__(self, max_samples: int):
        self._buf = np.zeros(0, dtype=np.int16)
        self._max = max_samples

    def put(self, samples: np.ndarray) -> None:
        self._buf = np.concatenate([self._buf, samples.astype(np.int16)])
        if len(self._buf) > self._max:  # drop oldest, bound latency/memory
            self._buf = self._buf[-self._max:]

    def take(self, n: int) -> np.ndarray:
        """Pop n samples of far reference (zero-padded if underrun)."""
        if len(self._buf) >= n:
            out, self._buf = self._buf[:n], self._buf[n:]
            return out
        out = np.concatenate([self._buf, np.zeros(n - len(self._buf), dtype=np.int16)])
        self._buf = np.zeros(0, dtype=np.int16)
        return out

    def clear(self) -> None:
        self._buf = np.zeros(0, dtype=np.int16)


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

    While Scout's voice is coming out of the rover speaker (its own audio stream, or rover_speak
    TTS that another process announced in .memory/speaker_busy.json), the mic picks it up. A hard
    mute stops the self-hearing but also makes Scout impossible to interrupt. Instead this gate
    learns how loud Scout's echo is in the (echo-cancelled) mic and passes audio through only
    when the mic is clearly louder than that for `hold_s`: the owner talking over Scout. Then it
    reports a barge-in once, and the caller stops playback and forwards a short pre-roll so the
    model hears the start of the words.

    admit() returns "open" (not speaking: pass), "echo" (Scout's own voice: send silence)
    or "barge" (owner talks over Scout: pass, stop playback).
    """

    def __init__(self, tail_s: float, barge: bool = True, ratio: float = 2.0, min_rms: float = 300.0,
                 hold_s: float = 0.25, warm_s: float = 0.6, external: bool = True,
                 clock=time.monotonic, wall=time.time, busy_until=None):
        self._tail, self.barge = tail_s, barge
        self._ratio, self._min_rms, self._hold, self._warm = ratio, min_rms, hold_s, warm_s
        self._external = external
        self._clock, self._wall = clock, wall
        self._busy_until = busy_until
        self._play_until = 0.0           # when the audio sent so far has played out
        self._start = 0.0                # start of the current speaking window
        self._in_window = False
        self._echo: Optional[float] = None   # Scout's echo level in the mic (RMS), persists
        self._warm_peak = 0.0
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

    # model audio pushed to the speaker
    def mark_speaking(self, chunk_seconds: float) -> None:
        now = self._clock()
        self._play_until = max(self._play_until, now) + chunk_seconds

    def reset(self) -> None:
        """The model was interrupted: playback is over."""
        self._play_until = 0.0
        self._loud = 0.0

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
            self.barged, self._loud, self._warm_peak, self._peak = False, 0.0, 0.0, 0.0
        elif not on and self._in_window:
            self._in_window = False
            print(f"🔇 spoke {now - self._start:.1f}s: echo≈{self._echo or 0:.0f} rms, "
                  f"mic peak {self._peak:.0f}, barge-in={'yes' if self.barged else 'no'}", flush=True)
        return on

    def admit(self, rms: float, seconds: float) -> str:
        if not self.speaking():
            self._loud = 0.0
            return "open"
        self._peak = max(self._peak, rms)
        if self.barged:
            return "open"
        if not self.barge:
            return "echo"
        if self._clock() - self._start < self._warm:   # learn the echo before judging
            self._warm_peak = max(self._warm_peak, rms)
            return "echo"
        if self._warm_peak:
            self._echo = max(self._echo or 0.0, self._warm_peak)
            self._warm_peak = 0.0
        thr = max(self._min_rms, self._ratio * (self._echo or self._min_rms))
        if rms > thr:
            self._loud += seconds
            if self._loud >= self._hold:
                self.barged, self.drop_output, self._loud = True, True, 0.0
                print(f"🗣️ barge-in: mic {rms:.0f} rms > {thr:.0f} (echo {self._echo or 0:.0f})", flush=True)
                return "barge"
            return "echo"
        self._loud = max(0.0, self._loud - seconds)
        decay = 0.5 ** (seconds / 1.5)                 # echo estimate: peak tracker, 1.5 s half-life
        self._echo = rms if self._echo is None else max(rms, self._echo * decay)
        return "echo"

    def gain_for_now(self) -> float:                   # kept for callers of the old API
        return 0.0 if self.speaking() else 1.0


class _RoverAudioInput:
    """InputStream: rover-mic PCM16 → pywebrtc AEC/NS/AGC → model.

    Pulls the rover's microphone (over the SDK), runs each chunk through the
    WebRTC AudioProcessor (echo cancellation referenced against what we sent
    to the rover speaker, plus noise suppression + AGC), then feeds the
    CLEANED audio to the realtime model so it no longer hears itself.
    """

    def __init__(self, sdk_url, ap, ref, aec_rate, gate, poll_interval: float = 0.1):
        self._sdk = sdk_url
        self._ap = ap
        self._ref = ref
        self._aec_rate = aec_rate  # rate the AudioProcessor runs at (e.g. 48000)
        self._gate = gate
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
        await asyncio.to_thread(
            requests.post, f"{self._sdk}/rover-mic/start",
            json={"rate": self._rate}, timeout=30,
        )
        self._heard_t = self._claim_t = time.monotonic()
        self._preroll_bytes = int(float(os.getenv("VOICE_BARGE_PREROLL_S", "0.4")) * self._rate) * 2
        self._running = True
        self._task = asyncio.create_task(self._poll_loop())
        print(f"🎤 rover mic → AEC@{self._aec_rate}Hz → model @ {self._rate}Hz "
              f"(barge-in {'on' if self._gate.barge else 'off'})")

    def _process(self, raw: bytes) -> bytes:
        """Run one mic chunk through AEC/NS/AGC, return cleaned PCM16 bytes."""
        near = np.frombuffer(raw, dtype=np.int16)
        if len(near) == 0:
            return raw
        far = self._ref.take(len(near))               # far @ model rate
        near_a = _resample_int16(near, self._rate, self._aec_rate)
        far_a = _resample_int16(far, self._rate, self._aec_rate)
        if len(far_a) < len(near_a):                   # length parity for AEC
            far_a = np.concatenate([far_a, np.zeros(len(near_a) - len(far_a), dtype=np.int16)])
        else:
            far_a = far_a[:len(near_a)]
        clean_a = self._ap.process(near_a, far_a)
        clean = _resample_int16(clean_a, self._aec_rate, self._rate)
        if self._hub:
            self._share.append(clean.tobytes())
        rms = float(np.sqrt(np.mean(clean.astype(np.float32) ** 2))) if len(clean) else 0.0
        verdict = self._gate.admit(rms, len(clean) / float(self._rate))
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
                    if self._barge_pending:            # cut Scout off at once; the model cancels
                        self._barge_pending = False    # its reply when it hears the owner
                        self._ref.clear()
                        self._gate.reset()
                        await asyncio.to_thread(
                            requests.post, f"{self._sdk}/rover-speaker/clear", timeout=10)
            except Exception:
                pass
            await asyncio.sleep(self._poll)

    def _ingest(self, reply: dict, now: float) -> bool:
        """Run one /rover-mic reply through AEC into the queue. True when the capture should be
        claimed again: it came back at another rate, or gave no real sound (only exact zeros or
        nothing) for _restart_s. A quiet room is never exact zeros."""
        rate = int(reply.get("rate") or self._rate)
        for b64 in reply.get("chunks", []) or []:
            raw = base64.b64decode(b64)
            if rate != self._rate:                     # someone else restarted it: still usable
                raw = _resample_int16(np.frombuffer(raw, dtype=np.int16), rate, self._rate).tobytes()
            if raw.strip(b"\x00"):
                self._heard_t = now
                if self._mic_dead:
                    self._mic_dead = False
                    print("🎤 rover mic is back", flush=True)
            self._queue.put_nowait(self._process(raw))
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
    """OutputStream: model PCM16 → rover speaker, also feeds AEC reference + speak gate."""

    def __init__(self, sdk_url, ref, gate):
        self._sdk = sdk_url
        self._ref = ref
        self._gate = gate
        self._rate = 24000

    async def start(self, agent) -> None:
        self._rate = _audio_cfg(agent.model, "output")["sample_rate"]
        await asyncio.to_thread(
            requests.post, f"{self._sdk}/rover-speaker/start",
            json={"rate": self._rate}, timeout=30,
        )
        print(f"🔊 model → rover speaker @ {self._rate}Hz (echo-referenced)")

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
            self._gate.drop_output = False
            return
        if kind == bidi.EVENTS.AUDIO_DELTA:          # was BidiAudioStreamEvent; "audio" = base64 PCM16
            if self._gate.drop_output:               # rest of a reply the owner talked over
                return
            pcm = np.frombuffer(base64.b64decode(event["audio"]), dtype=np.int16)
            # close the mic gate for the duration of this chunk (+tail)
            self._gate.mark_speaking(len(pcm) / float(self._rate))
            # 1) push to the rover speaker
            await asyncio.to_thread(
                requests.post, f"{self._sdk}/rover-speaker/push",
                json={"audio": event["audio"]}, timeout=30,
            )
            # 2) feed the SAME audio as the AEC far-end reference (noise/residual)
            self._ref.put(pcm)
        elif kind == bidi.EVENTS.BARGE_IN:           # was BidiInterruptionEvent
            self._ref.clear()
            self._gate.reset()
            self._gate.drop_output = True            # until the next reply starts
            try:
                await asyncio.to_thread(
                    requests.post, f"{self._sdk}/rover-speaker/clear", timeout=10
                )
            except Exception:
                pass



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


class RoverAudioIO:
    """Rover-as-device audio backend with pywebrtc echo cancellation.

    Mic and speaker share one AudioProcessor + far-end reference buffer so the
    model never hears its own voice played back through the rover.
    """

    def __init__(self, sdk_url: str = ROVER_SDK_URL):
        self._sdk = sdk_url
        # OpenAI Realtime uses 24kHz; pywebrtc supports 16/32/48k → run at 48k.
        self._aec_rate = int(os.getenv("ROVER_AEC_RATE", "48000"))
        delay_ms = int(os.getenv("ROVER_AEC_DELAY_MS", "150"))  # rover round-trip hint
        self._ref = _RefBuffer(max_samples=self._aec_rate * 3)  # ~3s cap
        # Half-duplex gate tail: how long after the model stops sending audio
        # we keep the mic muted (covers WebRTC + speaker playout latency).
        gate_tail = float(os.getenv("ROVER_GATE_TAIL_S", "0.6"))
        self._gate = _SpeakGate(
            tail_s=gate_tail,
            barge=os.getenv("VOICE_BARGE_IN", "1").lower() not in ("0", "off", "false", "no"),
            ratio=float(os.getenv("VOICE_BARGE_RATIO", "2.0")),
            min_rms=float(os.getenv("VOICE_BARGE_MIN_RMS", "300")),
            hold_s=float(os.getenv("VOICE_BARGE_HOLD_S", "0.25")),
            warm_s=float(os.getenv("VOICE_BARGE_WARM_S", "0.6")),
        )
        self._ap = AudioProcessor(
            sample_rate=self._aec_rate,
            echo_cancellation=True,
            noise_suppression=True,
            auto_gain_control=True,
            stream_delay_ms=delay_ms,
        )

    def input(self):
        return _RoverAudioInput(self._sdk, self._ap, self._ref, self._aec_rate, self._gate)

    def output(self):
        return _RoverAudioOutput(self._sdk, self._ref, self._gate)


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
    await agent.run(
        inputs=[audio_io.input(), _BriefingInput()],
        outputs=[audio_io.output()],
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

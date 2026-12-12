---
title: Models & providers
description: "Which model does what in scout — text, voice, watching, hearing, detection — and the settings that switch each one."
---

# Models & providers

scout is not tied to one model. Five jobs use five kinds of model, and each one is a setting in `.env` (most of them also in the
cockpit's ⚙️ drawer). This page is the map.

| job | used by | default | switch with |
|---|---|---|---|
| **think & act** — the text agent | cockpit Ask, Telegram, thinker, SMS, REPL | AWS Bedrock (Strands' default model) | `SCOUT_MODEL_PROVIDER`, `STRANDS_MODEL_ID` / `OPENAI_MODEL_ID` |
| **talk** — realtime speech in and out | the voice persona, the cockpit 🎤 button | OpenAI Realtime | `VOICE_PROVIDER`, `VOICE_MODEL`, `VOICE_NAME` |
| **watch** — video + sound understanding | the `rover_watch` tool | `gpt-6.3-astra` | `ASTRA_MODEL`, `WATCH_*` |
| **hear** — offline speech-to-text | the listener persona, episode enrichment | Whisper `base.en` (local) | `LISTENER_WHISPER_MODEL`, `SCOUT_WHISPER_MODEL` |
| **detect** — boxes on every frame | the `yolo` service | YOLOv8n (local) | `YOLO_MODEL`, `DET_BACKEND` |

Seeing does not need its own model: `rover_see` returns the camera frames as image blocks, and the text agent looks at them
directly.

## Think & act — the text agent

Every text persona builds the same agent with `model_provider.build_model()`. The provider is read at build time, so a change in
the cockpit applies on the next turn — no restart.

=== "AWS Bedrock (default)"

    ```bash
    SCOUT_MODEL_PROVIDER=bedrock          # or leave unset
    STRANDS_MODEL_ID=                     # empty = Strands' default Bedrock model
    AWS_REGION=us-west-2                  # plus the usual AWS credential chain,
    # AWS_BEARER_TOKEN_BEDROCK=...        # or a Bedrock API key
    ```

=== "OpenAI"

    ```bash
    SCOUT_MODEL_PROVIDER=openai
    OPENAI_API_KEY=sk-...
    OPENAI_MODEL_ID=gpt-6.2-sol           # the default when unset
    OPENAI_API=responses                  # /v1/responses (default) — needed for gpt-6.x tool calling
    # OPENAI_API=chat                     # /v1/chat/completions, for older models
    OPENAI_REASONING_EFFORT=low           # optional: low | medium | high
    OPENAI_MAX_OUTPUT_TOKENS=             # optional cap per turn
    ```

!!! tip "Why the Responses API"
    Reasoning models such as the gpt-6.x family refuse function tools on Chat Completions unless reasoning is switched off.
    scout's agent is all tools, so `OPENAI_API=responses` is the default; `chat` stays for older models.

With OpenAI selected, the ⚙️ drawer lists the models your key can use (`GET /api/models`, newest first) and saves the choice back
to `.env`.

## Talk — realtime voice

The voice persona is a Strands bidirectional agent (`BidiAgent`): audio streams in both directions, and the model can call the
same rover tools mid-sentence. Three providers plug in:

| `VOICE_PROVIDER` | default `VOICE_MODEL` | default `VOICE_NAME` | needs |
|---|---|---|---|
| `openai` (default) | `gpt-realtime` | `marin` | `OPENAI_API_KEY` |
| `nova_sonic` | `amazon.nova-2-sonic-v1:0` | `tiffany` | AWS credentials, `AWS_REGION` |
| `gemini` | `gemini-2.5-flash-native-audio-preview-09-2025` | `Kore` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` |

The reference rover runs `VOICE_MODEL=gpt-realtime-2.1`. With OpenAI, what *you* say is also transcribed for the cockpit and
memory by `VOICE_TRANSCRIPTION_MODEL` (default `gpt-4o-transcribe`; `off` disables it). Echo cancellation, barge-in and the
briefing channel are on the [Voice](../voice.md) page.

## Watch — video and sound

`rover_watch` sends a short clip — camera frames plus the rover's microphone audio — to a model that understands video and
sound together, and asks it a question: *did the turn finish? what was that noise? is the person still there?*

```bash
ASTRA_MODEL=gpt-6.3-astra     # needs OPENAI_API_KEY, whatever the text provider is
WATCH_REASONING=low           # reasoning effort for the watcher
WATCH_MAX_ROUNDS=6            # how many times the model may ask for more frames
WATCH_TIMEOUT_S=45            # per call
WATCH_MAX_PER_HOUR=60         # a budget, so a chatty persona cannot run up a bill
WATCH_MAX_SIDE=1280           # frames are downscaled to this before upload
WATCH_PARALLEL=1              # let the model read several clips at once
```

Requests go out with `store: false`. What gets watched and how the clip is chosen is on
[Vision & watch](../perception.md#watch-what-just-happened).

## Hear and detect — local models

These run on the brain, with no API key:

- **Whisper** — the listener persona (`listener_loop.py`) transcribes the rover mic with `LISTENER_WHISPER_MODEL` (default
  `base.en`) and triggers the agent on speech; the offline episode enricher (`tools/enrich_episode.py`) transcribes recorded
  audio with `SCOUT_WHISPER_MODEL`.
- **YOLO** — the `yolo` service runs `YOLO_MODEL` (default `yolov8n.pt`) on the front stream and writes detections next to the
  dataset frames. `DET_BACKEND=locate` swaps in NVIDIA's open-vocabulary `LOCATE_MODEL` (see
  [Locate Anything](../notes/locate-anything.md)).
- **CLIP** — the multimodal memory index (`tools/memory_index.py`, LanceDB) embeds keyframes, reasoning text, detections and
  transcripts with `SCOUT_CLIP_MODEL`, so a memory search can jump straight to the frame in a recorded episode.

## GPU stack only — Cosmos

The full `scout:latest` image (on `vllm/vllm-omni:cosmos3`) adds NVIDIA Cosmos tools that caption and reason over clips on the
GPU. The slim image pins them off; nothing else on this site needs them.

## Keys and cost

- One `OPENAI_API_KEY` covers OpenAI text, voice and watching. Keep it in `.env` only — GitHub secret scanning revokes any key
  that lands in a public place, and the voice container then fails with `401 invalid_api_key`.
- Voice is usually the biggest bill: everything the rover hears and says goes through the realtime model. Switch the voice
  persona off from the cockpit when nobody is talking to the rover.
- Watching bills per clip, capped by `WATCH_MAX_PER_HOUR`.

---
title: Voice
description: "Talk to the robot, and it answers from the robot: a realtime voice persona on the rover's own mic and speaker, with echo cancellation, barge-in, and one shared memory with Telegram and the cockpit."
---

# Voice

The voice persona lets you talk *to the rover* and hear it answer *from the rover*. It streams the rover's microphone to a
realtime speech model, plays the reply on the rover's speaker, and can call every rover tool mid-conversation — so *"come
here"* turns into wheels, not words.

```mermaid
flowchart LR
    mic["rover mic"] --> aec["echo canceller<br/>48 kHz"] --> gate["barge-in gate"] --> model["realtime model<br/>BidiAgent + rover tools"]
    model --> spk["rover speaker"]
    spk -. far-end reference .-> aec
    aec -. echo-cancelled audio .-> hub["media hub<br/>recorder · rover_watch"]
```

## Switch it on

From the cockpit: tap the **voice** persona pill. From the brain:

```bash
scout-compose --profile voice up -d voice     # start
scout-compose logs -f voice                   # look for "🎙️ scout voice — provider=…, audio=…"
scout-compose rm -sf voice                    # stop and release the rover's mic and speaker
```

Only **one** voice persona can run at a time — it owns the rover's audio path. Say something; the first reply takes about a
second.

There are two other audio paths:

- `python voice_agent.py` (or `make voice`) runs the same agent on your **laptop's** mic and speakers — handy for testing.
- The cockpit's **🎤 button** talks through your **phone's** mic and speaker (`/ws/voice`), for driving from a noisy room. It is
  separate from the persona; don't run both in the same room unless you like feedback.

## Providers

| `VOICE_PROVIDER` | default model | default voice | needs |
|---|---|---|---|
| `openai` (default) | `gpt-realtime` (the reference rover runs `gpt-realtime-2.1`) | `marin` — or `shimmer`, `coral`, `sage`… | `OPENAI_API_KEY` |
| `nova_sonic` | `amazon.nova-2-sonic-v1:0` | `tiffany` — or `matthew`… | AWS credentials, `AWS_REGION` |
| `gemini` | `gemini-2.5-flash-native-audio-preview-09-2025` | `Kore` | `GOOGLE_API_KEY` or `GEMINI_API_KEY` |

Set `VOICE_MODEL` and `VOICE_NAME` to override, in `.env` or the cockpit's ⚙️ drawer. With OpenAI, your own words are also
transcribed (`VOICE_TRANSCRIPTION_MODEL`, default `gpt-4o-transcribe`; `off` disables it) so they appear in the cockpit and in
memory. More in [Models & providers](guide/models.md).

## Move, don't talk

The persona's prompt makes the wheels the main way to answer. *"Come here"* → approach, then look. *"Are you awake?"* → a
wiggle. Spoken sentences are for things worth saying. *"What do you see?"* gets an honest answer, because `rover_see` hands the
model a real frame, and *"did you see that?"* can use `rover_watch` to rewind the last seconds
([Vision & watch](perception.md#watch-what-just-happened)).

## Hearing without hearing itself

The rover's mic is a few centimetres from its speaker, so it hears everything scout says. Three layers deal with that:

1. **A reference on the right clock.** The model writes a reply much faster than it is spoken, so most of it is queued in the
   browser long before the rover plays it. The SDK stamps each speaker chunk with when the browser starts playing it and each
   mic chunk with when it ended, on one clock. Voice learns how long scout's voice takes to come back into the mic (the rover
   round trip, starting from `ROVER_AEC_DELAY_MS`, 200 ms) and lines the far-end reference up with the mic.
2. **Echo cancellation.** One WebRTC audio processor at `ROVER_AEC_RATE` (48 kHz) subtracts that reference. Lined up, it
   removes about 25–30 dB of scout's voice; a reference that arrives late, or more than ~0.4 s early, removes almost nothing.
3. **The barge-in gate.** While scout speaks, and for `ROVER_GATE_TAIL_S` (0.4 s) after its voice has come back, the gate
   predicts how loud the leftover echo should be right now (how loud scout is playing, times a learned coupling) and sends
   silence instead. Levels are compared before automatic gain control, which would otherwise squash the difference. If the
   mic is clearly louder than that prediction (`VOICE_BARGE_RATIO`, default 2×, above `VOICE_BARGE_MIN_RMS`) for
   `VOICE_BARGE_HOLD_S`, that is you talking over it: the audio already queued in the browser is stopped, the reply is
   cancelled on the server and cut down to what you actually heard (so scout doesn't believe it said the rest), and the model
   gets your words with a short pre-roll so it hears the start. `VOICE_BARGE_IN=0` turns interruption off.

The voice log shows each step: `🔁 Scout's voice comes back into the mic … ms after playback`, `🗣️ barge-in`,
`✋ owner talked over Scout: heard 2.1s of 6.4s`, and after each reply `🔇 spoke …` with the levels the gate saw.

The gate also knows when the onboard text-to-speech (`rover_speak`) is talking, even from another persona, and treats it the
same way.

## Sharing the mic

The SDK's mic buffer empties on every read, so two readers would each get half the audio. While voice runs it owns the mic
and publishes its **echo-cancelled** audio to the [media hub](perception.md#the-media-hub) (`VOICE_SHARE_MIC=1`), so the
recorder and `rover_watch` hear the room without scout's own voice. When voice stops, the hub takes the mic back.

If the mic goes silent — exact zeros, which a real room never produces — the voice agent re-claims the capture after
`VOICE_MIC_RESTART_S` (1.5 s) and logs `🎤 rover mic is back` when sound returns.

## One Scout on every channel

Voice, Telegram, the cockpit chat, the cockpit's browser voice, the CLI and fleet relays all write to one shared memory
(`memory.py`, `.memory/interactions.sqlite`): the owner's words when they arrive, Scout's reply when it is done, and on voice
the final transcripts on both sides (a reply cut off by a barge-in is marked as such). Every text persona gets the last
`SCOUT_MEMORY_RECALL_TURNS` (8) exchanges from every channel at the top of its prompt.

The voice session gets the same window as a quiet **system note** when its connection opens (and again after each scheduled
reconnect), then each new message from another channel within 2 s: context, not a turn, so the model does not answer it and
does not redo what Telegram or the cockpit already handled. Ask it out loud "did you get my message?" and it knows. Before
this, Telegram messages reached voice as briefings that the model answered, and could act on, a second time; and each
container kept its "persistent" memory in an unmounted folder that vanished with the container.

## Other personas can whisper to it

Text personas cannot speak, but they can brief the voice. `voice_say` (the [voice bridge](reference/tools/voice_bridge.md))
queues a note in SQLite, and the voice agent turns it into a `[BRIEFING] …` turn that the model answers naturally — never reads out.

- **Debounced:** notes within `SCOUT_BRIEFING_DEBOUNCE_S` become one briefing.
- **Never mid-sentence:** a briefing waits while a response is in flight, at most `SCOUT_BRIEFING_MAX_HOLD_S`.
- **Muted sources:** personas in `SCOUT_BRIEFING_MUTE_SOURCES` (default `thinker`) are dropped unless the note is tagged URGENT,
  so the slow thinker cannot make the robot chatter every minute.
- Notes queued while voice was off are skipped at start-up.

## Lessons from the field

Each of these was found on the real rover and fixed in code:

1. **Images in tool results crashed OpenAI Realtime.** The Realtime API accepts only text in a `function_call_output`, and
   `rover_see` returns images. `_voice_patch.py` sends the text as the tool output and adds the images as `input_image` items.
   The same images also ended the session at the scheduled reconnect (~45 min), when Strands replays the conversation; the
   replay now leaves them out.
2. **Three readers, one mic.** The recorder, listener and voice agent each read the SDK's mic buffer and each got a third of the
   audio. The media hub became the single reader; voice now shares its echo-cancelled audio through it.
3. **A revoked key became a camera storm.** On `401 invalid_api_key` the voice container crash-looped and re-grabbed media every
   few seconds. There is no automatic back-off: if you see that error, switch voice off in the cockpit, rotate the key in
   `.env`, then recreate the container.
4. **Deaf after a reconnect.** When the rover reconnected, the browser kept capturing the old, ended audio track and delivered
   zeros. The capture now follows the live track, and voice re-claims a dead mic
   ([field note](notes/2026-12-11-wifi-latency-and-watch.md#two-bugs)).
5. **Impossible to interrupt.** Three faults stacked up. The SDK's "clear" only moved the playback cursor, so a reply already
   queued in the browser kept playing. The echo reference was fed when audio was *pushed*, seconds before it was heard, so the
   echo canceller removed nothing and scout's own voice stayed as loud as yours. And the gate measured levels after automatic
   gain control. All three are fixed (see [above](#hearing-without-hearing-itself)).

## Under the hood

`voice_agent.py` builds a Strands `BidiAgent` with the full rover toolbelt. Every Strands bidi name comes through one module,
`tools/_bidi_compat.py`, which tries `strands.bidi` first and `strands.experimental.bidi` (what strands-agents 1.57 ships)
second, so the same code runs on both and a too-old install fails with a clear `ImportError`. strands-agents is pinned to
`>=1.57.1,<1.60`.

The listener persona (`listener_loop.py`, local Whisper) is the lightweight alternative when you only want a wake phrase that
triggers the text agent, not a conversation.

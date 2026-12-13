---
title: Troubleshooting
description: "Symptoms, causes and fixes, learned on the real rover — cameras, driving, auth, voice, watching, SMS, datasets, fleet and containers."
---

# Troubleshooting

## Cameras

**`/v2/front` → 404 "Front frame not available"; `/data` fine.**
The SDK's headless Chromium is a participant in the rover's Agora channel. When the rover reboots, Agora fires
`user-unpublished`, the page removes the `#player-1000/1001` video elements and — in the upstream SDK — nothing recreates
them. Our fork adds `is_ready()/video_alive()/rejoin()` and a watchdog loop (`VIDEO_WATCHDOG=true`, 5 s poll, 6 misses → fresh
tokens + rejoin, backoff 30→300 s). If you run the upstream SDK, `restart sdk` is the manual equivalent.

**The rover is on, but `/data` says `null` and cameras stay 404 for minutes.** Typical after the rover was off for hours. The
SDK's page keeps rejoining with stream tokens that have expired, and camera requests from the media hub keep relaunching it
before the watchdog can step in. `scout-compose restart sdk` fetches fresh tokens; the rover joins in about ten seconds.

**The media hub has no rear camera.** It checks for one at start-up: `scout-compose restart media` once the rover streams.

**Frames are black / tiny.** `ROVER_REJECT_BLACK_FRAMES`, `ROVER_BLACK_FRAME_STD`, `ROVER_MIN_FRAME_DIM` govern what the recorder
keeps; the SDK's `IMAGE_QUALITY`/`IMAGE_FORMAT` govern what it sends.

## Driving

**`rover_move` returns at once — is that right?** Yes: motion tools hand the move to the drive engine and return while the
wheels turn. Nothing moves at all? The next motion call reports why the last one ended early (owner STOP, thinker switch,
SDK error); `rover_async(action="status")` shows what is running. The firmware needs a *continuous* `/control` stream, so a
single frame sent by hand (e.g. from curl) only makes the rover twitch.

**The rover stopped when I touched the joystick.** By design: the owner's joystick takes the wheels and every agent's plan
yields to it (`.memory/drive_lease.json`).

**Turns go the wrong way.** `ROVER_TURN_SIGN` / `DASH_TURN_SIGN` flip the angular sign for the tools / the cockpit joystick.

**Every motion tool says "owner pressed STOP".** The cockpit's STOP (button or ++space++) holds all motion for 5 s, for every
persona. It ends by itself; the hold lives in `.memory/estop.json`.

**The thinker never moves.** Its drive flag is off (`.memory/personas.json` → `thinker_drive`, or `SCOUT_THINKER_DRIVE`). This is a
feature — flip it in the cockpit's persona sheet.

## Auth

**"Passkey not allowed" / ceremony fails.** WebAuthn's relying-party id must be a **hostname** and the page must be HTTPS. Use
`scout.local` (mDNS), an `/etc/hosts` name, or the tunnel hostname; set `SCOUT_AUTH_RP_ID` and `SCOUT_AUTH_ORIGIN` explicitly when
behind a proxy.

**Locked out.** The store is `auth.json` inside the `scout-auth-slim` volume. Remove the volume and the first visitor re-enrols
(set `SCOUT_AUTH_BOOTSTRAP_TOKEN` first if the rover is reachable from the internet).

**401 on everything from a script.** Mint a session with the auth module inside the dashboard container and send it as a Bearer:

```bash
TOKEN=$(docker exec scout-slim-dashboard python3 -c "import auth; print(auth.issue_token('cli','ops'))")
curl -sk -H "Authorization: Bearer $TOKEN" https://localhost:8080/api/telemetry
```

## Voice

**`401 invalid_api_key` in the voice logs.** The provider key was revoked (GitHub secret scanning does this to any key that
touches a public place — or a "secret" gist). Rotate it in `.env`, `--force-recreate voice`.

**Voice is on and the speaker works, but it never answers.** Check whether the mic delivers *exact zeros* — a quiet room still
has noise, a peak of 0 means a dead capture. Usually the rover reconnected and the browser kept the old audio track. The SDK
page now re-attaches to the live track and the voice agent re-claims a silent mic (`🎤 rover mic is back` in its log); if it
persists, `scout-compose restart sdk`. To look inside the browser, connect to the SDK container's Chromium debugging port and
inspect `window.__roverMic` on the `/sdk` page.

**Two things fighting over the mic.** Only one voice persona; the listener and recorder must go through the MediaHub. Check
`scout-compose ps` for a stray `voice` container and `curl :8090/status`.

**Robot interrupts itself.** Check the voice log for `🔁 Scout's voice comes back…`: until that line appears the echo delay
is still the `ROVER_AEC_DELAY_MS` guess. Raise `VOICE_BARGE_RATIO` (default 2) or `ROVER_GATE_TAIL_S` (0.4 s).

**Can't interrupt the robot.** The SDK has to stop audio already queued in the browser: `POST /rover-speaker/clear` should
answer with `dropped_s`. If it doesn't, the SDK is older than the voice agent; update `earth-rovers-sdk`. Otherwise read the
`🔇 spoke …` lines: if your voice's `mic peak` stays under `VOICE_BARGE_MIN_RMS` (150), lower it.

## Watching

**"Watch budget used up".** `rover_watch` is capped at `WATCH_MAX_PER_HOUR` calls (default 60). Wait, or raise the cap.

**"No recent camera frames in the media hub".** The hub is not running or the rover is not streaming — check
`curl :8090/status` and the camera recipes above.

**`OPENAI_API_KEY is not set`.** Watching always uses OpenAI, whatever the text provider is.

## Phone (SMS)

**Texts never arrive.** Is a poller running (`HOLOGRAM_POLL_SECONDS` > 0) or a Hologram Alert pointing at
`/hooks/hologram/<secret>`? `GET /api/phone/status` shows the channel config and the last webhook body.

**Every text is answered twice.** Two pollers for one SIM — keep exactly one dashboard polling.

**A trusted number only gets chat replies.** Hologram often does not report the sender, so scout cannot match it to
`HOLOGRAM_ALLOWED_NUMBERS` and treats it as unknown. See the status note on [Phone](../phone.md).

## Datasets

**Every episode replays the same video.** lerobot 0.6 streams parquet and only writes the footer on `finalize()`. A recorder
killed mid-session left the index footerless. Recent versions seal after every episode; for old datasets run the repair
(`tools/repair_episode_index.py --scan datasets`, see [Datasets](../datasets.md)).

**"vcodec" TypeError / no dataset created.** lerobot ≥ 0.6 moved video encoding to `RGBEncoderConfig`; `_recorder_engine` picks
the right call per version (`SCOUT_VCODEC`, default `h264`). Make sure `lerobot[dataset]` (the extra) is installed.

**torchcodec warnings.** Harmless: it falls back to pyav.

## Fleet

**No `use_device` in the agent.** `TINY_MCP=1` set? persona in `TINY_MCP_PERSONAS`? `.tiny-mcp.env` present and mounted?
The bridge is fail-open: missing node/token/server → one warning, tools absent, persona still runs. The turn arrived from a
sibling (`/api/chat`)? Then no fleet tools *by design*.

## Containers

**Stopping the thinker truncated a parquet.** Use the cockpit switch (checked between cycles) rather than `docker rm -sf` while
an episode is open. Only the in-flight episode is lost since sealing.

**`docker compose` says "no such service" for `media`/`yolo`.** You forgot the override file. Use the `scout-compose` alias.

**Ad-hoc commands in the image.** The entrypoint dispatches on the service name, so for a shell use
`docker run --rm -it --entrypoint bash scout:slim` or `docker exec -it scout-slim-dashboard bash`.

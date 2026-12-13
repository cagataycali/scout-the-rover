---
title: "2026-12-11 / Wi-Fi, latency and watching"
description: "The rover moved from 4G to home Wi-Fi. How long a command takes to reach the wheels and the camera, what the new watch tool saw, and two bugs the day turned up."
---

# 2026-12-11 / Wi-Fi, latency and watching

The rover had always reached FrodoBots' cloud over its 4G modem. On this day it joined the home Wi-Fi directly, and we used
the better link to test three things: how fast commands land, whether a video model can tell what the rover just did, and
whether the voice persona can hear.

## How long a command takes

Method: six small in-place turns (angular 0.6 for 0.8 s, 3 s rest between), sent from the dashboard container. For each, we
timed the command against two signals: the first non-zero wheel RPM in the SDK telemetry, and the first camera frame in the
media hub that differed from the frame before.

| from the command to … | median |
|---|---|
| wheel telemetry shows the wheels turning | **0.46 s** |
| the camera image starts to move | **1.04 s** |

What it means:

- A camera frame taken right after a command is *stale by about a second*. `rover_move` grabbed its "after" frame as soon as
  it sent the stop, so that frame could still show the scene from before the move ended. *Since fixed: motion tools are
  non-blocking now, and `wait=True` waits for the camera to catch up before taking the AFTER frame.*
- About half a second of command latency is built into the simulator's dynamics as a random command delay, so the
  [autonomy](../autonomy.md) teacher learns to drive with it.
- These are medians over Wi-Fi; 4G was not measured the same way.

## Watching the rover's own moves

`rover_watch` keeps the last 30 s of video and sound in memory and asks `gpt-6.3-astra` about a clip
([Vision & watch](../perception.md#watch-what-just-happened)).

- **A small live turn.** After a short left turn, asked *how far did I turn?*, the model answered **about 30–40° to the left**,
  in place — a fair match for the command.
- **A recording.** We pointed it at an older dashboard episode whose task was *"can you do a 360?"*, both cameras, with the
  episode's drive commands attached. The answer: the rover **pivoted left in place, matching the commands, but completed
  only about 180°, not a full 360°**. That took 4 rounds of frame reads, 11.4 s and 27 frames, for about $0.03. Nobody had
  noticed the short spin in the original session — the agent had reported success.
- **A full task.** Asked to *"turn around"*, the chat agent took 52 s and 11 tool calls to finish, checking itself along
  the way. That is the slow loop the [autonomy](../autonomy.md) work is meant to take over.

The lesson: an agent's own report of a move is not evidence. `last_move` mode now replays exactly the window from just
before the wheels started until they stopped, with the commands attached, so *"did that work?"* gets an answer from the video.

## Two bugs

**The voice persona could not hear.** It was on and the speaker worked, but it never answered. The SDK's browser page captures
the rover mic from the Agora audio track. When the rover reconnected, Agora handed over a *new* track, and the capture kept
tapping the old, ended one — so it delivered exact zeros. The tell: silence in a quiet room still has noise; a peak of 0 means
a dead capture. Fixed in two places: the capture now re-attaches to the live track whenever it starts or is read, and the voice
agent reclaims the mic if it hears nothing for a while.

**The next morning, the rover came up but scout did not see it.** The rover had been off for about fifteen hours. The SDK's
video watchdog only gets fresh stream tokens after about 30 s of continuous *"page up, no video"*. But every camera request
from the media hub relaunched the browser page, which waited 30 s for video and gave up — so the watchdog never saw the page
alive long enough to act, and the page kept rejoining with expired tokens. Restarting the SDK container fetched new tokens and
the rover joined in about ten seconds. Until the watchdog is fixed, that restart is the recipe — see
[Troubleshooting](../guide/troubleshooting.md#cameras).

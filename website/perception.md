---
title: Vision & watch
description: "How scout sees: one media hub for cameras and mic, instant looks, short clips a video model watches, YOLO on every frame, and a sense of where it is in the room."
---

# Vision & watch

scout perceives in four ways, from fastest to richest:

| | tool or service | answers | time |
|---|---|---|---|
| **look** | `rover_see` | *what is in front of you right now?* — one frame per camera, straight into the agent's context | instant |
| **detect** | `yolo` service | *is there a person ahead?* — boxes on every other frame; the class names go into the prompt, the boxes into the cockpit | continuous |
| **watch** | `rover_watch` | *did that turn work? what was that noise?* — a clip with sound, watched by a video model | 5–15 s |
| **locate** | room map + pose | *where am I?* — a room scan and dead reckoning | every turn |

All of them read from one place: the media hub.

## The media hub

The rover exposes one mic and two cameras through the SDK, and half a dozen consumers want them at once: the agent, the
recorder, YOLO, the voice persona, the cockpit. Polling separately would duplicate WebRTC round-trips, misalign frames and —
worst — split the mic, because the SDK's mic buffer empties on every read. So one process, `media_hub.py` (the `media` service,
port 8090), drains each stream and fans every sample out.

```mermaid
flowchart LR
    SDK["Earth Rovers SDK<br/>front · rear · mic · telemetry"] --> HUB["media hub :8090<br/>one reader per stream<br/>+ 30 s of memory"]
    VOX["voice agent"] -- echo-cancelled mic --> HUB
    HUB --> REC["recorder<br/>dataset episodes"]
    HUB --> YOLO["yolo<br/>detections"]
    HUB --> AG["cockpit<br/>live view"]
    HUB --> W["rover_watch<br/>last 30 s"]
```

| endpoint | for |
|---|---|
| `GET /latest/{stream}` | the newest sample — agent, cockpit |
| `GET /window/{stream}?seconds=` | the last few seconds from memory — `rover_watch` |
| `WS /media/{stream}` · `GET /stream/{stream}` | every sample in order — recorder, YOLO |
| `POST /publish/{stream}` | producers pushing in (the voice agent's mic) |
| `GET /status` | drain counts, subscribers, whether the rear camera and mic are up |

Because every subscriber sees the same frame with the same timestamp, everything recorded beside a dataset lines up with its
video by construction. `media_client.py` is the small client the tools use, with an in-process fallback when the hub is not running.

**Memory.** The hub keeps the last `MEDIA_HUB_WATCH_SECONDS` (default 30) in RAM: front at 4 fps, rear at 2 fps, all mic
audio and all telemetry. That is what `rover_watch` rewinds.

**The mic, shared with voice.** When the voice persona is on, it owns the rover mic and publishes its *echo-cancelled* audio
back into the hub, so the recorder and the watcher hear the room without the robot's own voice. The hub yields while voice
publishes and takes the mic back after a few seconds of silence (`MEDIA_HUB_MIC_RESTART_S`).

## Look — `rover_see`

`rover_see` grabs the newest front and/or rear frame from the SDK and returns them as image blocks, so the agent's own model looks at the
pixels — no captioning step in between. It is the right tool for *"what do you see?"* and costs one frame. The system prompt
also carries the latest detections, so the agent often knows *"person ahead"* before it looks.

## Watch what just happened

A single frame cannot show motion or sound. `rover_watch` can: it takes a clip — video from one or both cameras plus the mic —
and asks a video model (`gpt-6.3-astra` by default, see [Models](guide/models.md)) a question about it. The model reads the clip
through a small `video_read` tool and can ask for more frames, up to `WATCH_MAX_ROUNDS`.

| mode | watches | typical question |
|---|---|---|
| `recent` (default) | the last N seconds (2–30, default 8) | *"what just happened? what was that noise?"* |
| `next` | waits N seconds, then watches them | *"watch me do this"* |
| `last_move` | scout's last move, from just before the wheels started until they stopped, with the drive commands attached | *"did I get through the door?"*, *"how far did I turn?"* |

It also replays **recordings**: point `source` at a dataset folder (`datasets/<day>/<persona>`, with `episode` and `start`) or a
video file under `datasets/` or `captures/`, and it watches up to 120 s of it, with that episode's audio and commands.

```text
you:    turn left a bit
scout:  rover_move(angular=+0.5, duration=1.0)
you:    did that work?
scout:  rover_watch("how far did I turn, and did I hit anything?", mode="last_move")
        → "You pivoted left about 30–40° in place over ~1 s; nothing was touched."
```

A watch takes 5–15 seconds, so the agent is told to say a few words first. Calls are capped by `WATCH_MAX_PER_HOUR`, frames are
downscaled to `WATCH_MAX_SIDE`, and requests are sent with `store: false`. A real test of this — including a "360" that turned
out to be 180° — is in the [field notes](notes/2026-12-11-wifi-latency-and-watch.md).

## Detect — YOLO beside every episode

`yolo_detector.py` (the `yolo` service) subscribes to the hub's front stream and runs an Ultralytics model on every
`YOLO_EVERY_N`th frame (`YOLO_MODEL=yolov8n.pt`, `YOLO_CONF=0.35`). Each result goes two places:

- the hub's `detections` stream, which feeds the LIVE PERCEPTION block of every persona's prompt;
- the **detection log**, `.memory/detections.sqlite` (`SCOUT_DETECTIONS_DB`), with the capture time of the frame, the
  camera, the backend, the boxes and how long inference took. A scene that doesn't change is logged once and then every
  10 s, so a parked rover doesn't fill the disk; `SCOUT_DETECTIONS_KEEP_DAYS` (14) bounds it.

When an episode stops, the recorder that owns it copies that stretch of the log into the dataset as
`<dataset>/detections/episode_NNNNNN.jsonl`, one row per detection on the episode's own frame clock:

```json
{"frame": 143, "t": 14.3, "ts": 1758000000.12, "cam": "front", "backend": "yolo",
 "dets": [{"cls": "person", "conf": 0.91, "xyxy": [212, 88, 401, 470]}]}
```

The first row is the scene already in view when the episode started (frame 0). A row holds until the next one for the same
camera, so a detection joins to its video frames, state rows and reasoning steps by frame index. Before this, the detector
looked for a recorder in its own container, found none, and never wrote a file. `DET_BACKEND=locate` swaps YOLO for
NVIDIA's open-vocabulary Locate Anything ([notes](notes/locate-anything.md)).

## Where am I — room map and pose

GPS is useless indoors, so scout uses two cheap signals instead:

- **Room map** — `tools/room_map.py` reads an Apple RoomPlan `.usdz` scan. RoomPlan names its meshes (`sofa_rect0`,
  `refrigerator0`, `door_*`), so labels and bounding boxes become a compact block in the prompt — no photos, no ML. Point
  `SCOUT_ROOM_SCAN` at your own scan.
- **Pose** — `tools/rover_pose.py` integrates the commanded velocities with an IMU-corrected heading into `{x, y, yaw}` in the
  room's frame, so the agent can say *"I'm near the sofa"*. After 30 minutes or 8 m of driving (`SCOUT_POSE_DRIFT_BUDGET_M`) it
  marks itself stale and asks to be re-seeded.

Both are refreshed in the system prompt on every cockpit and REPL turn. The [Autonomy](autonomy.md) work turns the same scans into a simulator.

## Ideas and extras

- **Locate Anything as the "who" picker.** YOLO stays the 10 Hz tracker; an open-vocabulary model answers *"follow the person
  in the blue jacket"* once per intent, and the overlapping YOLO track becomes the target. The backend exists; the follow
  controller does not yet. → [notes](notes/locate-anything.md)
- **Cosmos (GPU image only).** With `scout:latest` and `SCOUT_ENABLE_COSMOS=1`, NVIDIA Cosmos tools caption and reason over
  clips from a rolling buffer. The slim image leaves them out.

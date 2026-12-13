---
title: Datasets & replay
description: "Every drive becomes a LeRobot v3 episode with the agent's reasoning and detections aligned to the frames. Where it lands, how to browse it, merge it, export it — and repair it."
---

# Datasets & replay

Every cockpit, Telegram and thinker turn that moves the rover is recorded as a **LeRobot v3** episode: both cameras, the mic, 27 numbers of state and
the 2 numbers of action at 10 Hz — plus the agent's reasoning and YOLO's detections, aligned to the same frames. The point is
simple: every drive is training data. A public sample is on the Hugging Face Hub as
[`cagataydev/scout-earthrover-ecot`](https://huggingface.co/datasets/cagataydev/scout-earthrover-ecot).

## What gets recorded

The auto-recorder wraps each agent turn. If the turn called at least one motion tool, it is saved as an episode; a turn that
only talked is skipped (`auto-record: skipped (0 actions in turn)` in the log is normal). Teleop with a game controller
(`controller_start`) records the same way. The ⏺ **rec** persona switch turns recording off.

!!! note "Voice drives are not recorded yet"
    The voice persona has no turn boundaries for the auto-recorder to wrap, so moves made by voice do not become episodes.

| stream | rate | notes |
|---|---|---|
| `observation.images.front`, `.rear` | 10 fps | h264 640×480 mp4 (`SCOUT_VCODEC`) |
| `observation.state` | 10 Hz | 27-D: speed, commands, orientation, battery, signal, lamp, IMU, magnetometer, wheel RPMs… |
| `action` | 10 Hz | 2-D `[linear, angular]`, normalised to `[-1, 1]` |
| audio | — | the rover mic, one WAV per episode |
| reasoning | per event | the agent's thoughts and tool calls with frame indices (ECoT) |
| detections | per frame | YOLO boxes, keyed by frame index |

The exact feature list is the [Dataset schema](reference/schema.md). The layout matches the public `earthrover_mini_plus`
datasets, so scout's episodes can be trained on alongside them.

## Where it lands

One dataset per day **per persona** — LeRobot's parquet files have a single writer, so the thinker, the cockpit and Telegram
each get their own:

```text
datasets/scout__earth-rover-mini-YYYYMMDD/<persona>/     # dashboard_server | thinker | telegram
├── meta/info.json                     fps, counts, features
├── meta/episodes/chunk-000/file-NNN.parquet   one row per episode: length, task, video windows, stats
├── data/chunk-000/file-NNN.parquet    per-frame state, action, timestamp
├── videos/observation.images.{front,rear}/chunk-000/file-NNN.mp4
├── audio/episode_NNNNNN.wav
├── reasoning/events.sqlite + episode_NNNNNN.{jsonl,ecot.json}
└── detections/episode_NNNNNN.jsonl
```

`ROVER_DATASET_ROOT` (default `datasets`) moves the root; `ROVER_REPO_ID` pins everything to one growing dataset instead.

## Browse it — `/replay`

The cockpit's **replay** page lists the datasets, then the episodes in one: the video of both cameras, the telemetry strip, and
the agent's reasoning trace beside the frames it happened on. Memory search jumps straight to a frame. It reads the same files —
there is no separate database.

You can also ask scout itself: `rover_watch` can replay an episode and answer questions about it
([Vision & watch](perception.md#watch-what-just-happened)).

## Merge, export, label

```bash
make merge DATASET=datasets/scout__earth-rover-mini-YYYYMMDD     # one timeline from all personas
python -m tools.ecot_export --list                                # ECoT: reasoning → ChatML samples
python -m tools.ecot_export <episode> --repo <dataset>
python -m tools.nav_ecot label-all datasets/                      # measured-motion labels
```

- **Merge** uses LeRobot's own `aggregate_datasets` for the frames and video, then merges the reasoning databases with the same
  index offsets, so the merged dataset is still frame-aligned and still opens in `/replay`.
- **ECoT export** turns the reasoning log into training samples: the structured tool calls, references to frames (not pixels),
  and the action chunk each motion tool produced.
- **Motion labels** add what the wheels actually did, per frame — see [Autonomy](autonomy.md).

## Why each episode is its own file

LeRobot 0.6 streams parquet, and a parquet file is unreadable until its footer is written — which only happens when the dataset is
finalised. A recorder killed mid-session used to leave an unreadable index: every episode then replayed the same video, and the
persona could not resume its dataset.

So the recorder **seals** after every saved episode: it finalises the dataset, then resumes on the next episode. Between
episodes the dataset on disk is always valid. The cost is one parquet and one mp4 per episode instead of packed files; LeRobot
readers don't mind. A kill now loses at most the episode in flight. `SCOUT_SEAL_EPISODES=0` restores the packed layout — don't
use it with docker's stop timeouts.

The replay API reports the health of each dataset's index as `index_state`: `finalized` (exact), `partial` or `unfinalized`
(windows reconstructed, flagged approximate), or `none`. The replay page shows a ⚠︎ badge for anything but `finalized`.

## Repair a broken index

For datasets recorded before sealing, or after a hard crash:

```bash
alias scout-py='docker run --rm --entrypoint python -v "$PWD":/src -w /src scout:slim'
scout-py -m tools.repair_episode_index --scan datasets                     # list broken datasets
scout-py -m tools.repair_episode_index datasets/<day>/<persona> --dry-run  # show the plan
scout-py -m tools.repair_episode_index datasets/<day>/<persona> --yes      # do it
```

It never deletes: unreadable files move to `<dataset>/_repair_backup/<time>/`. Lost episode rows are rebuilt from
`meta/info.json` and the videos — exactly when each episode has its own mp4, approximately for old packed files (pass
`--lengths 82,149,…` if you know the frame counts from the logs). The result is verified and logged in `meta/repair_log.json`.

!!! warning "What cannot come back"
    A data parquet without a footer has also lost its schema. Those episodes keep video, audio, reasoning and detections but
    lose per-frame state and action. Before repairing, make sure no running persona still has the dataset open.

## Settings

| variable | default | |
|---|---|---|
| `ROVER_DATASET_ROOT` | `datasets` | where datasets go |
| `ROVER_REPO_ID` | — | one fixed dataset instead of one per day and persona |
| `ROVER_RECORD_FPS` | `10` | recording rate |
| `SCOUT_AUTO_RECORD` | on | fallback when the ⏺ rec switch has never been set |
| `SCOUT_SEAL_EPISODES` | `1` | seal after every episode |
| `SCOUT_VCODEC` | `h264` | `h264`, `hevc`, `libsvtav1` or `auto`; h264 plays in every browser |

---
title: Autonomy
description: "From recorded drives to a navigation policy: measured-motion labels, a room scan turned into a simulator, and an RL teacher that learns to drive there first."
---

# Autonomy

Today scout drives with its language model: the agent looks, decides and calls timed motion tools. That is flexible but slow,
around a second per decision. The autonomy work is the fast loop underneath: a small policy that drives at 10 Hz toward a
waypoint, while the language model keeps choosing *where* to go.

!!! info "Status: research, not yet on the floor"
    The labeling, room preparation, simulator and RL teacher below exist and run. No learned policy drives the real rover yet;
    the thinker and the cockpit still drive through the language model.

```mermaid
flowchart LR
    rec["recorded drives<br/>LeRobot episodes"] --> lab["nav-ECoT labels<br/>what the wheels did"]
    scan["room scan<br/>RoomPlan / Polycam"] --> prep["room prep<br/>Z-up room + occupancy map"]
    lab --> cal["calibration<br/>speed, turn rate, lag"]
    cal --> env["nav env<br/>thousands of ray-cast rovers"]
    prep --> env
    env --> teacher["RL teacher (PPO)"]
    teacher --> student["camera student<br/>Isaac Lab, next"]
    student --> rover(("rover"))
```

## 1 / Label what the rover actually did

The agent's reasoning trace ([ECoT](datasets.md)) records what scout *said* it would do. `tools/nav_ecot.py` adds what it *did*,
computed from the telemetry every episode already carries, so later stages only learn facts the wheels and gyro confirm.

For every frame it writes:

| label | meaning |
|---|---|
| `pose` | odometry `(x, y, yaw)` in the episode's start frame (x forward, y left) |
| `v`, `w` | measured forward speed (m/s) and yaw rate (rad/s, + = left) |
| `move` | the motion over the next 1.5 s as speed class × turn class, plus a short phrase — *"forward slow, slight left"* |
| `waypoints` | where the rover is at +0.5 s … +4.0 s in its own frame (8 points at 2 Hz), with a mask |
| `cmd_executed` | whether a non-zero command produced wheel motion within the lag window |

Per episode: distance, net displacement, rotation, share of time moving, command-to-wheel lag, and hindsight goals.
`mirror_frame_labels` flips left and right for augmentation.

```bash
python -m tools.nav_ecot label datasets/<dataset>/<persona>   # one LeRobot root
python -m tools.nav_ecot label-all datasets/                   # every root below
```

### What the calibration found

Fitted from about 33,500 thinker frames:

- The SDK's `speed` is km/h and equals **0.01696 × wheel rpm** exactly, which puts the wheel radius near 4.5 cm and the top speed
  near **0.67 m/s**. Front and rear wheels on a side read the same.
- Heading comes from the **gyro** (`gyro.z`, deg/s, + = left). The compass is unusable indoors — it correlates *negatively* with
  turning.
- The effective skid-steer track is about **0.205 m**; it is only used when a gyro sample is missing.
- Turn rate: p99 about 78°/s, maximum about 137°/s.
- Over home Wi-Fi a command reaches the wheels in about half a second and shows up on camera about a second after it is sent —
  see the [field note](notes/2026-12-11-wifi-latency-and-watch.md).

## 2 / Turn a room scan into a simulator room

`sim/room_prep.py` takes a phone scan — a `.usdz` from Apple RoomPlan or Polycam — and writes a sim-ready room:

| file | what |
|---|---|
| `scan.usdz` | the original scan, untouched |
| `room.usda` | the scan re-posed Z-up, floor at z = 0, centred, plus one merged collision mesh |
| `collision.npz` | the same mesh as numpy, for ray casting without USD |
| `occupancy.png` + `.yaml` | a top-down map, 5 cm cells, in ROS `map_server` colours |
| `meta.json` | floor height, transform, sizes, free and drivable area, labelled objects with their centres |

```bash
pip install usd-core numpy pillow          # no Isaac needed
python -m sim.room_prep scans/*.usdz --out sim/rooms
```

!!! warning "Scans are floor plans"
    A room scan is a precise map of someone's home. `scans/`, `sim/rooms/` and `runs/` are git-ignored — keep them that way,
    and never attach them to issues.

## 3 / Train a teacher in thousands of rooms at once

`sim/nav_env.py` is a navigation environment in plain PyTorch, vectorised on the GPU: thousands of simulated rovers on one
data-centre GPU, hundreds on a laptop CPU. It needs no rendering, because the *teacher* only sees what a ray sensor would.

- **Dynamics:** a unicycle with velocity lag, an acceleration limit and a random command delay, all taken from the calibration above.
- **Sensing:** 72 rays every 5° (thin chair legs fall between wider rays), 3 m range, with noise and dropout like monocular depth.
- **Goal:** a point 1–6 m away by path distance, plus the bearing of a look-ahead point 0.75 m along the path — what the slow
  planner's waypoints supply at deployment.
- **Reward:** progress along the path, success and collision terms, clearance, smoothness, time and stalls; 30 s episodes at 10 Hz.

`sim/ppo.py` is a small PPO (GAE, clipped losses, KL-adaptive learning rate, observation normalisation).

```bash
python -m sim.train_teacher --rooms sim/rooms --envs 4096 --iters 1500 --out runs/teacher
python -m sim.train_teacher --rooms sim/rooms --eval runs/teacher/policy.pt --episodes 2000
```

Training writes `metrics.jsonl` (one row per iteration), checkpoints and `policy.pt` (actor, normaliser and config); `--eval`
prints a per-room summary.

## 4 / Next: a camera student

The real rover has cameras, not a ray sensor, so the teacher is distilled into a *student* that drives from images, in Isaac Lab
with the same rooms. `sim/isaac_camera_bench.py` measures how many rendered RGB + depth frames per second the rooms allow at
different env counts — the budget for that distillation.

```bash
/isaac-lab/isaaclab.sh -p sim/isaac_camera_bench.py --rooms rooms_usd --envs 16 64 256 1024
```

At deployment the language model keeps the slow loop — *"go to the kitchen door"* becomes waypoints from the room map — and
the student drives between them at 10 Hz, with the same clamps and auto-stop as every other motion tool.

---
title: Field notes
description: "Dated test reports and design notes — what actually happened when the rover met the room."
---

# Field notes

Reports written the day things happened, kept as they were written. They are the *why* behind several features on this site.

| date | note | what it led to |
|---|---|---|
| 2026-12-11 | [Wi-Fi, latency and watching](2026-12-11-wifi-latency-and-watch.md) | measured command latency, `rover_watch` `last_move`, the mic re-attach fix, the SDK restart recipe |
| 2026-06-20 | [First autonomous nav](2026-06-20-first-autonomous-nav.md) | per-turn state injection, `rover_navigate` batching, auto-stop everywhere |
| 2026-06-20 | [Autonomous perception test](2026-06-20-autonomous-perception-test.md) | the MediaHub, YOLO sidecars aligned to episodes |
| 2026-09 | [Locate Anything](locate-anything.md) | `DET_BACKEND=locate`, the "who to follow" plan in [Vision & watch](../perception.md) |

Field learnings without a full report are folded into [Troubleshooting](../guide/troubleshooting.md) and the
[Voice](../voice.md#lessons-from-the-field) and [Datasets](../datasets.md#why-each-episode-is-its-own-file) pages.

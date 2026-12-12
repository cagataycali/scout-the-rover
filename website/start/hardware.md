---
title: What you need
description: "The rover, the brain, the accounts and a phone — the shopping list before the first drive, and what each part is for."
---

# What you need

scout is two machines and a handful of accounts. Everything below is what the code in this repo actually expects
(`.env.example`, `docker-compose.slim.yml`, `Makefile`).

!!! abstract "In short"
    - **Required:** an Earth Rover Mini+ with a FrodoBots account, a docker host on the same network, and one model provider
      (AWS Bedrock or OpenAI).
    - **Optional:** a Telegram bot, a Cloudflare tunnel for a public hostname, a Hologram SIM for SMS, a game controller.

## The body — FrodoBots Earth Rover Mini+

<figure class="rh-shot" markdown>
<img src="https://shop.frodobots.com/cdn/shop/files/6s.jpg?v=1748002022&width=720" alt="FrodoBots Earth Rover Mini+ (product photo from shop.frodobots.com)" loading="lazy">
<figcaption>Earth Rover Mini+ — photo from the FrodoBots shop; the CAD, schematic and firmware SDK live in
<a href="https://github.com/frodobots-org/earth-rover-mini">frodobots-org/earth-rover-mini</a>. See <a href="../../hardware/">Hardware &amp; 3D files</a>.</figcaption>
</figure>

A four-wheel skid-steer rover with a **front + rear camera**, mic, speaker, headlamp, GPS, IMU + magnetometer, per-wheel RPM
and a 4G or Wi-Fi link to FrodoBots' cloud (Wi-Fi is faster when you have it — see the
[latency note](../notes/2026-12-11-wifi-latency-and-watch.md)). You never talk to the rover directly: the
[Earth Rovers SDK](https://github.com/cagataycali/earth-rovers-sdk) (our fork) runs a headless Chromium that joins the rover's
**Agora** WebRTC channel and exposes it as plain HTTP — `/control`, `/data`, `/v2/front`, `/v2/rear`, `/speak`, `/rover-mic`, `/rover-speaker`.

!!! info "Accounts you need"
    - A **FrodoBots** account with the rover registered — gives you `SDK_API_TOKEN` and the rover's `BOT_SLUG`.
    - A **model provider** for the agent: AWS Bedrock (the default — AWS credentials or `AWS_BEARER_TOKEN_BEDROCK`) or OpenAI
      (`OPENAI_API_KEY`, `SCOUT_MODEL_PROVIDER=openai`). Voice and the `rover_watch` tool use OpenAI by default; Nova Sonic and
      Gemini Live are voice alternatives. → [Models & providers](../guide/models.md)
    - A **Telegram bot** from @BotFather if you want to drive from your pocket.
    - A **Cloudflare** account if you want a public hostname (free tunnel, real TLS).
    - A **Hologram** SIM in the rover's modem if you want it to have a phone number. → [Phone](../phone.md)

## The brain — a box that runs docker

The reference deployment is an **NVIDIA Jetson AGX Thor** ("Thor") on the same Wi-Fi as the rover, but the **slim** stack
(`scout:slim`, `python:3.12-slim`, CPU only) is deliberately portable:

| | slim `scout:slim` (recommended) | GPU `scout:latest` |
|---|---|---|
| base image | `python:3.12-slim` | `vllm/vllm-omni:cosmos3` |
| needs | docker + compose, ~16 GB disk, arm64 or amd64 | NVIDIA GPU, ~50 GB |
| Cosmos world-model tools | ❌ gracefully absent | ✅ on-GPU |
| dataset recording (LeRobot) | ✅ (`INSTALL_LEROBOT=0` to drop) | ✅ |
| everything else (agent, cockpit, personas, YOLO, voice) | ✅ | ✅ |

Chromium, CPU torch, lerobot, node 22 + the vendored tiny-tech MCP server are all baked into the image — the host needs
nothing but docker (and `python3` for the optional host-side persona supervisor).

## The controller — optional

A **PS4 controller** (or anything `pygame` sees) turns on teleop recording: `controller_start` streams sticks → `/control`
at `ROVER_CONTROLLER_HZ` and records the drive as a dataset episode. Not required; the cockpit's glass joystick does the same
from a phone.

## The phone / laptop

Anything with a modern browser. The cockpit is a PWA — on iOS *Share → Add to Home Screen* gives a full-screen app with
Face ID passkeys. WebAuthn needs **HTTPS and a hostname** (never a raw IP) — see [Auth](../guide/auth.md).


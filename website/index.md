---
title: scout
description: "scout is an AI agent that sees, thinks, talks and drives a FrodoBots Earth Rover Mini+ — and records every drive as a LeRobot dataset."
hide:
  - toc
  - navigation
---

<div class="rh-hero" markdown>

<p class="rh-eyebrow"><b>scout</b> / a small robot with a big curiosity</p>

# sees / thinks / drives / remembers

<p class="rh-lead"><strong>scout</strong> turns a <a href="https://www.frodobots.com/">FrodoBots Earth Rover Mini+</a> into a robot you can
talk to. An AI agent on a Jetson AGX Thor looks through the rover's two cameras, listens on its mic, answers through its speaker,
drives where you ask — and <em>records every drive</em> as a LeRobot dataset with its own reasoning aligned frame by frame.</p>

<div class="scout-badges" markdown>
<a href="https://github.com/cagataycali/scout-the-rover/actions/workflows/docs.yml"><img alt="docs" src="https://github.com/cagataycali/scout-the-rover/actions/workflows/docs.yml/badge.svg"></a>
<a href="https://github.com/cagataycali/scout-the-rover/commits/main"><img alt="last commit" src="https://img.shields.io/github/last-commit/cagataycali/scout-the-rover?style=flat-square&color=00cc60"></a>
<a href="https://github.com/cagataycali/scout-the-rover/blob/main/LICENSE"><img alt="license" src="https://img.shields.io/badge/license-MIT-00cc60?style=flat-square"></a>
<a href="https://huggingface.co/datasets/cagataydev/scout-earthrover-ecot"><img alt="dataset" src="https://img.shields.io/badge/🤗_dataset-scout--earthrover--ecot-ffc24a?style=flat-square"></a>
<a href="https://strandsagents.com"><img alt="built with Strands Agents" src="https://img.shields.io/badge/built_with-strands_agents-00cc60?style=flat-square"></a>
</div>

<div class="scout-3d-slot" data-scout-3d="assets/models/scout.glb" data-alt="a stylised low-poly scout rover, spinning"><div class="scout-3d"></div></div>
<p class="scout-3d-caption">a stand-in model drawn from primitives — drag to spin it. The real CAD is linked from <a href="hardware/">Hardware &amp; 3D</a>.</p>

<div class="buttons" markdown>
[Build your own](start/hardware.md){ .md-button .md-button--primary }
[First drive](start/first-drive.md){ .md-button }
[How it works](guide/architecture.md){ .md-button }
</div>

</div>

## What scout can do

<div class="sr-grid rh-home-features" markdown>
<div class="sr-card" markdown>
### [drive & see](dashboard.md)
A passkey-sealed web cockpit on your phone: live front and rear cameras, a joystick, telemetry, and an Ask box where the agent
streams its tool calls as it drives.
</div>
<div class="sr-card" markdown>
### [talk](voice.md)
A realtime voice session on the rover's own mic and speaker, with echo cancellation, so you talk *to the robot* — and it can be
interrupted mid-sentence.
</div>
<div class="sr-card" markdown>
### [watch](perception.md#watch-what-just-happened)
The last 30 seconds of video and sound stay in memory. Ask *"did that turn work?"* and a video model watches the clip and answers.
</div>
<div class="sr-card" markdown>
### [text](phone.md)
The rover has its own SIM. Text it from any phone; it texts back, and can tell you which cell tower it is on.
</div>
<div class="sr-card" markdown>
### [remember](personas.md)
One shared memory across every way you reach it — cockpit, Telegram, voice, SMS and a slow background *thinker* that explores on its own.
</div>
<div class="sr-card" markdown>
### [record](datasets.md)
Every drive becomes a LeRobot v3 episode: two cameras, audio, 27-D state, 2-D action, plus the agent's reasoning and YOLO
detections on the same frames.
</div>
<div class="sr-card" markdown>
### [learn to drive](autonomy.md)
Recorded drives get measured-motion labels; a room scan becomes a simulator where a navigation policy trains before it touches the real floor.
</div>
<div class="sr-card" markdown>
### [ask a friend](fleet.md)
With the fleet bridge on, scout can ask sibling robots for help over MCP — allow-listed and one hop deep.
</div>
</div>

## How it works

<div class="sr-steps" markdown>
<div markdown>
<b>1 / see</b>
Camera frames, mic audio and telemetry flow through one media hub, so every consumer sees the same frame at the same time.
</div>
<div markdown>
<b>2 / think</b>
A [Strands](https://strandsagents.com) agent gets the live state in its prompt every turn and picks tools: look, watch, move, speak, remember.
</div>
<div markdown>
<b>3 / drive</b>
Motion tools clamp every command, stream it at the rate the firmware wants and always stop at the end — even when something throws.
</div>
<div markdown>
<b>4 / remember</b>
The turn is saved twice: as memory the next conversation can recall, and as a dataset episode a model can learn from.
</div>
</div>

```mermaid
flowchart LR
    you["you<br/>cockpit · voice · Telegram · SMS"] --> agent["scout agent<br/>(Jetson AGX Thor)"]
    agent <--> sdk["Earth Rovers SDK<br/>HTTP ↔ WebRTC"]
    sdk <==> rover(("Earth Rover<br/>Mini+"))
    sdk --> hub["media hub<br/>cameras · mic · telemetry"]
    hub --> agent
    agent --> data[("memory +<br/>LeRobot datasets")]
```

Everything runs as a handful of containers from one image on the brain; only the cockpit is exposed to the internet, through a
Cloudflare tunnel, behind passkeys. The full picture — every service, port and trust boundary — is in
[Architecture](guide/architecture.md).

## Pick your path

<div class="grid cards rh-home-paths" markdown>

-   :material-rocket-launch:{ .lg .middle } **Build one**

    ---

    The parts list, installing on a docker host, the `.env` walkthrough and a first drive.

    [:octicons-arrow-right-24: Start](start/hardware.md)

-   :material-gamepad-variant:{ .lg .middle } **Drive it**

    ---

    The cockpit, the personas you can switch on and off, voice, watching and texting.

    [:octicons-arrow-right-24: Features](dashboard.md)

-   :material-wrench:{ .lg .middle } **Run it**

    ---

    Health checks, restart recipes, the tunnel and what to check before a demo.

    [:octicons-arrow-right-24: Operations](guide/operations.md)

-   :material-code-braces:{ .lg .middle } **Extend it**

    ---

    Every tool the agent can call, generated from the code, plus the API and every setting.

    [:octicons-arrow-right-24: Reference](reference/tools/index.md)

</div>

## At a glance

| | |
|---|---|
| **body** | FrodoBots Earth Rover Mini+ — 4-wheel skid steer, front + rear camera, mic, speaker, lamp, GPS, IMU, 4G + Wi-Fi |
| **brain** | NVIDIA Jetson AGX Thor (any arm64/amd64 docker host works for the slim image) |
| **agent** | [Strands Agents](https://strandsagents.com), one shared toolbelt for every persona |
| **models** | text: AWS Bedrock (default) or OpenAI `gpt-6.2-sol` · voice: OpenAI Realtime, Nova Sonic or Gemini Live · watching: `gpt-6.3-astra` — see [Models & providers](guide/models.md) |
| **data** | LeRobot v3 datasets with ECoT reasoning and detection sidecars — [schema](reference/schema.md) |
| **license** | MIT — code at [cagataycali/scout-the-rover](https://github.com/cagataycali/scout-the-rover) |

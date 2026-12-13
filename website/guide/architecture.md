---
title: Architecture
description: "How a sentence becomes wheel motion: the faces, the shared brain, the toolbelt, the SDK bridge, the media hub, the recorder — and the trust boundaries between them."
---

# Architecture

Everything in scout is a client of **one HTTP surface** — the Earth Rovers SDK, which turns the rover's WebRTC link into plain
HTTP — and one **brain** — a Strands agent with the whole rover toolbelt. The rest is plumbing that lets many faces share that
brain safely.

```text
┌───────────────┐   HTTP    ┌──────────────────┐   WebRTC (Agora)   ┌──────────────┐
│ scout agent   │ ────────► │ earth-rovers-sdk │ ─────────────────► │ Earth Rover  │
│ (Strands)     │   :8002   │ headless Chrome  │                    │    Mini+     │
└───────────────┘           │ /control /data   │                    └──────────────┘
                            │ /v2/front /speak │
                            └──────────────────┘
```

## The whole system

```mermaid
flowchart LR
    subgraph clients["clients"]
        PWA[cockpit PWA]; TG[Telegram]; SMS[SMS]; MIC[rover voice]; REPL[REPL / MCP]
    end
    subgraph edge["edge"]
        CF[cloudflared tunnel]; PK[passkey session]
    end
    subgraph thor["Jetson AGX Thor · docker compose (slim)"]
        DASH["dashboard :8080 (TLS)<br/>cockpit · agent · replay · phone"]
        AG["scout agent<br/>ROVER_ALL_TOOLS"]
        SDK["earth-rovers-sdk :8002"]
        HUB["media hub :8090<br/>one reader · 30 s memory"]
        YOLO[yolo]
        THK[thinker]; TEL[telegram]; VOX[voice]
        SUP["scout-supervisor<br/>(host, unix socket)"]
        REC[("LeRobot datasets<br/>+ ECoT + detections")]
        MEM[(".memory (SQLite)")]
    end
    subgraph cloud["model APIs"]
        LLM["text model<br/>Bedrock or OpenAI"]
        RT["realtime voice"]
        AST["gpt-6.3-astra<br/>(watch)"]
        HOL["Hologram API"]
    end
    ROVER((Earth Rover Mini+))
    PWA -. HTTPS / WS .-> CF --> PK --> DASH
    SMS -.-> HOL -. webhook .-> CF
    TG --> TEL --> AG; MIC --> VOX; REPL --> AG; DASH --> AG
    AG <--> SDK; HUB --> SDK; YOLO --> HUB; VOX --> HUB
    AG --> REC; YOLO --> REC; AG <--> MEM
    AG --> LLM; VOX --> RT; AG --> AST; DASH --> HOL
    DASH -. start / stop .-> SUP -. docker compose .-> THK & TEL & VOX
    SDK <==>|WebRTC| ROVER
```

## Three layers

### Faces

Every entry point builds the **same** agent. `agent.py` owns `build_agent(persona=…, fleet=…)`; `voice_agent.py` owns the
bidirectional speech variant; `mcp_server_entry.py` exposes the toolbelt to other AI clients as an MCP server; the dashboard
also answers SMS through `phone_channel.py`. Faces differ only in their persona prompt, their channel, and whether they get
[fleet tools](../fleet.md). The [Personas](../personas.md) page lists them.

### Brain

- **The prompt carries live state.** Every text face rebuilds it each turn with recent memory and live telemetry (battery,
  GPS, IMU, lamp). The cockpit and the REPL also add the room map, the estimated pose and the names of the latest detections,
  so the agent does not waste tool calls asking where it is. Telegram and the thinker add only memory and telemetry; voice keeps
  a fixed prompt, uses its tools, and receives the shared memory as it changes.
- **Real vision.** `rover_see` returns image blocks, so the model looks at the pixels itself; `rover_watch` hands a clip with
  sound to a video model ([Vision & watch](../perception.md)).
- **One memory.** `memory.py` keeps what was said on every channel (voice, Telegram, cockpit, CLI, fleet) in one SQLite window in
  `.memory/`, shared by every container; each persona's prompt starts with the last exchanges from all of them, and the voice
  session gets them as quiet context ([One Scout on every channel](../voice.md#one-scout-on-every-channel)).
- **Any model.** `model_provider.py` picks the text model per build — Bedrock by default, OpenAI with one setting
  ([Models & providers](models.md)).

### Body

- **Motion never blocks the agent.** Every motion tool hands its plan to one drive engine per process
  (`tools/_drive_engine.py`) and returns at once. The engine streams `/control` at 10 Hz (the firmware wants a continuous
  stream), flows from one segment to the next without stopping, and stops once when the plan runs out. A newer command
  replaces the plan seamlessly, so the agent steers while it thinks and talks. Clamps: `[-1, 1]`, 0.1–10 s per segment.
- **Newest commander wins.** Each plan stamps `.memory/drive_lease.json`; an engine in another container that sees a newer
  stamp — another persona, or the owner's joystick — drops its plan, so two drivers never fight over the wheels.
- **Gates in the one function every motion goes through.** `_rover_common.sdk_post` refuses motion while the owner's STOP hold
  is active, and refuses the thinker's motion while *thinker drive* is off. Stop commands always pass.
- **The media hub** reads cameras, mic and telemetry once and fans them out ([Vision & watch](../perception.md#the-media-hub)).
- **The recorder** saves every turn that moved as a LeRobot episode, with reasoning and detections aligned
  ([Datasets](../datasets.md)).

## What runs where

| service | port | what |
|---|---|---|
| `sdk` | 8002 | earth-rovers-sdk — a headless Chromium in the rover's Agora channel; `/control`, `/data`, `/v2/front`, `/v2/rear`, `/speak`, `/rover-mic` |
| `dashboard` | 8080 (TLS) | the cockpit, its agent, replay, the SMS channel — the only thing the tunnel exposes |
| `media` | 8090 | the media hub — one reader for mic, cameras and telemetry, 30 s of memory |
| `yolo` | — | detections on the hub's front stream, written beside each episode |
| `telegram` · `thinker` · `voice` | — | persona containers, switched from the cockpit through the host supervisor |
| `cloudflared` (host) | — | the public hostname → `https://localhost:8080`, real TLS at the edge |
| `scout-supervisor` (host) | unix socket | starts and stops the persona containers for the dashboard |

The SDK and the media hub stay on the LAN. Details per service: [Docker compose](../start/docker.md).

## Trust boundaries

| boundary | how it is held |
|---|---|
| internet → cockpit | Cloudflare tunnel (real TLS) → self-signed origin → a **passkey session** on every `/api/*` route and WebSocket |
| internet → SMS webhook | a secret in the webhook path; unknown senders get chat-only replies or none ([Phone](../phone.md)) |
| cockpit → persona containers | the host supervisor over a unix socket: fixed allow-list, shared token, audit log — no docker socket in any container |
| any persona → wheels | the owner's STOP hold, checked in `sdk_post` |
| thinker → wheels | the *thinker drive* switch, checked in `sdk_post` |
| sibling robot → scout | `POST /api/chat` builds the agent with no fleet tools → one hop at most |
| containers → fleet token | `.tiny-mcp.env` is mounted into the agent containers only; `sdk`, `media` and `yolo` never see it |

## Repository map

| path | what |
|---|---|
| `agent.py` `voice_agent.py` `thinker_loop.py` `telegram_listener.py` `listener_loop.py` `mcp_server_entry.py` | the faces |
| `model_provider.py` `memory.py` | the model choice and the shared memory |
| `dashboard_server.py` `dashboard_replay.py` `phone_channel.py` `personas.py` `auth.py` `tls.py` `scout_mdns.py` `field_setup.py` | the cockpit and its gate |
| `docs/` | the cockpit's **web frontend** (`index.html`, `replay.html`, `js/`, `css/`) — served by the dashboard, not this site |
| `website/` | this documentation site (`mkdocs.yml`, `website/hooks/gen.py`) |
| `tools/` | every `@tool` module (motion, camera, watch, state, pose, room map, record, memory, telegram, phone, voice bridge, fleet) and their engines |
| `media_hub.py` `media_client.py` `yolo_detector.py` `cosmos_buffer.py` | perception |
| `sim/` `tools/nav_ecot.py` | the [autonomy](../autonomy.md) research |
| `deploy/` | the host supervisor and systemd units |
| `docker/entrypoint.sh` `Dockerfile.scout.slim` `docker-compose.slim*.yml` | the image and the stack |
| `tests/` | pytest — auth, personas, episode index, voice, watch, phone, sim, fleet, docs drift |

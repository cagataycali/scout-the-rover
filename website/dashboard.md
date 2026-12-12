---
title: Cockpit
description: "The web cockpit on your phone: live cameras with detections, a joystick, an owner STOP, the agent's chat with its tool calls streaming, persona switches and replay."
---

# Cockpit

The cockpit is how you drive scout from anywhere. It is a small web app — installable on a phone's home screen — served by
`dashboard_server.py` on the brain, sealed behind passkeys, and the **only** part of scout that is exposed to the internet.

<div class="rh-shots2" markdown>
<figure markdown>
<img src="../assets/media/joystick-360.gif" alt="cockpit on a phone: unlock, joystick, then a 360" loading="lazy">
<figcaption>unlock → joystick → "do a 360"</figcaption>
</figure>
<figure markdown>
<img src="../assets/media/agent-360.gif" alt="asking the agent for a 360 while its tool calls stream in" loading="lazy">
<figcaption>Ask → the tool calls stream in as scout drives</figcaption>
</figure>
</div>

<small>Recordings from an earlier version of the cockpit; the layout has moved on, the ideas are the same.</small>

## What's on screen

| area | what you can do |
|---|---|
| **header** | battery, GPS and signal at a glance; persona chips; links to replay, settings, lock, and the paper/dark theme |
| **cameras** | the front view large, the rear small — tap to swap; YOLO boxes drawn on top (toggle); a staleness tag when the picture stops changing; lamp and snapshot buttons |
| **moving banner** | when anything other than your stick moves the rover, a banner says who — with **STOP** and *stop thinker driving* right there |
| **joystick / keys** | drive by hand; the newest command replaces the last, and letting go stops the rover |
| **STOP** | stops the rover now *and* holds every agent's motion tools for 5 s — whichever persona was driving |
| **chat** | talk to the agent; its tokens, tool calls and reasoning stream in as they happen, shared across every open tab |
| **🎤** | talk through your phone's mic and speaker instead of typing |
| **⚙️ settings** | tabs for the **agent** (prompt, model, reasoning effort, voice), **personas**, **phone** (SMS), **access** (passkeys) and **advanced** (masked `.env` values, endpoints) |
| **replay** (`/replay`) | browse recorded episodes: video, telemetry, the agent's reasoning aligned to frames, memory search |

### Keyboard

| keys | action |
|---|---|
| ++w++ ++s++ / ++a++ ++d++ | forward and back · turn left and right (hold two for an arc) |
| ++space++ | **STOP** (the same as the button: stop and hold the agents) |
| ++bracket-left++ ++bracket-right++ · ++1++ – ++5++ | slower and faster · speed presets |
| ++shift++ | turbo while held |
| ++enter++ in chat | send |

Driving stops when the tab loses focus, so a backgrounded phone never leaves the rover rolling.

## How it talks to the rover

```mermaid
flowchart LR
    phone["phone / laptop"] -- "wss /ws/cam" --> D["dashboard :8080"]
    phone -- "wss /ws/chat<br/>chat · joystick · STOP" --> D
    phone -- "https /api/*" --> D
    D --> A["scout agent"]
    D --> SDK["Earth Rovers SDK :8002"]
    D --> HUB["media hub :8090"]
```

- **Cameras** arrive over one WebSocket, `/ws/cam`: binary JPEG frames tagged with the camera and how long ago the picture last
  changed, plus text messages with YOLO boxes and telemetry. The browser tells the server its layout, so it only gets the sizes
  and frame rate it can show.
- **Chat and driving** share `/ws/chat`. Agent turns run as background tasks, so joystick frames and STOP are handled even while
  scout is mid-turn.
- **Everything else** — telemetry, lamp, screenshots, settings, personas, phone, replay — is plain JSON under `/api/*`. The full,
  generated list is the [Dashboard API](reference/api.md).

## The gate

Every `/api/*` route and every WebSocket needs a **passkey session**: a short-lived token the browser gets after a WebAuthn
login. A global middleware enforces it. Without one, `/api/*` answers **401** and a WebSocket closes with **4401**. The only
public paths are:

- `GET /api/health`, for uptime checks;
- `/auth/*`, the passkey ceremony itself;
- the page shells (`/`, `/replay`, `/field-card`, `/trust`, `/ca`) and their static `/css` and `/js`;
- `/hooks/hologram/<secret>`, the SMS webhook, which carries its own secret ([Phone](phone.md)).

More than one person can hold a passkey: enrol more from ⚙️ → access, rename or remove them; the last one cannot be removed.
How enrolment, HTTPS and hostnames work is in [Auth & HTTPS](guide/auth.md).

## The agent behind the chat

The dashboard runs one agent and answers **one turn at a time**. Each turn it attaches the latest front and rear frames, streams
the agent's output as `token`, `tool`, `reasoning` and `done` messages, and — if the turn moved the rover — saves it as a
dataset episode. Changing the model or prompt in ⚙️ rebuilds the agent before the next turn.

`POST /api/chat` is the synchronous version for machines. A sibling robot asking scout for help over the fleet bridge comes in
here, and that path builds the agent **without** fleet tools — which is what keeps fleet requests to one hop ([Fleet](fleet.md)).

## Run it outside docker

```bash
make dashboard        # http://localhost:8080 (auth stays on; passkeys need HTTPS → use dashboard-tls)
make dashboard-tls    # https on :8443 with a self-signed certificate, so passkeys work on the LAN
make field-card       # a printable QR card with the URL and certificate fingerprint, for a venue
```

The page's WebSocket target is a setting (`?ws=…`, then saved), so the static page can be hosted anywhere and pointed at any rover.

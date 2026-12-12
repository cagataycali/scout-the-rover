---
title: Personas
description: "scout is several agents sharing one rover and one memory. Which ones exist, what each does, and how the owner switches them from a phone."
---

# Personas

scout is not one program. Several *personas* — the same agent and toolbelt behind different doors — share one rover and one
memory. You switch them on and off from the cockpit, without SSH.

| persona | kind | what it is |
|---|---|---|
| 🎙 **rover-voice** | container | a realtime conversation on the rover's own mic and speaker → [Voice](voice.md) |
| 🧠 **thinker** | container | a slow loop that wakes every `THINKER_INTERVAL` (60 s), observes, explores and reports to Telegram |
| 🕹 **thinker drive** | switch | whether the thinker may *move* the rover, or only look |
| ✈ **telegram** | container | a Telegram bot: chat with scout and get photos from anywhere |
| ⏺ **rec** | switch | whether agent turns are recorded as dataset episodes |

Always on, and not switchable from here: the **cockpit's own agent** (the chat box) and, when a SIM is configured, the
**SMS** channel inside the dashboard ([Phone](phone.md)). The REPL (`make run`), the listener and the MCP server are personas you start by hand.

## One memory

Every persona reads and writes the same memory (`.memory/`, SQLite): turns, observations and reflections. What the thinker
noticed at 3 a.m. is something the voice persona can mention at breakfast. Each turn, the agent's prompt is rebuilt with recent
memory, live telemetry, the room map and its estimated pose, whichever door the request came through.

## Switching them

Tap a persona chip in the cockpit header, or open ⚙️ → **personas**. Containers take a few seconds to start or stop; the
cockpit shows `starting…` until they settle.

- **Containers** are started and stopped for real. *rover-voice* is **removed** when switched off, so a dead voice session never
  lingers holding the mic; *thinker* and *telegram* are stopped and keep their logs.
- **Switches** are flags in `.memory/personas.json` that the processes read every cycle. They take effect on the next thinker
  cycle or the next agent turn.

!!! tip "The thinker cannot drive unless you let it"
    With *thinker drive* off, the thinker's prompt says observe-only **and** a hard gate in `tools/_rover_common.sdk_post` refuses
    its motion commands (stop commands still pass). When it is on, the cockpit shows a *thinker may drive* chip, and a banner
    names the thinker whenever it is moving — with a button to turn driving off.

The owner's **STOP** outranks every persona: it stops the rover and holds all motion tools for 5 seconds, whoever was driving.

## Why a supervisor on the host

Starting a container needs docker, and giving an internet-facing container the docker socket would hand root on the brain to
anyone who found an auth bug. So the dashboard has no docker at all. It asks a tiny supervisor on the host instead:

```text
phone ─https─▶ dashboard (container) ─unix socket─▶ scout_supervisor.py (host, systemd user unit)
               /api/personas/*         ./.supervisor/scout-supervisor.sock
               passkey session         fixed allow-list × {start, stop, status, logs}
                                       shared token, audit log
```

- `deploy/scout_supervisor.py` is a stdlib HTTP server on a unix socket. It only runs `docker compose` with the stack's own
  files, only for `voice`, `thinker` and `telegram`, and only `start`, `stop`, `status` and `logs`.
- Every request carries `X-Scout-Supervisor-Token` (`SCOUT_SUPERVISOR_TOKEN`, shared with the dashboard) and is appended to
  `.supervisor/audit.log` with the passkey that asked.
- The socket folder is mounted into the dashboard container only.
- If the supervisor is down, the container chips show as unavailable and the switches keep working.

Install it once on the brain — [Install, step 4](start/install.md#4-optional-the-host-side-persona-supervisor).

## API

All behind the passkey gate:

```text
GET  /api/personas                    → {personas: {name: {kind, label, state, on, last_error, …}}, supervisor, …}
POST /api/personas/{name}             {"action": "start" | "stop"} → {ok, persona, state}
GET  /api/personas/{name}/logs?n=20   → {lines: […]}       (container personas only)
```

Unknown persona → 404, unknown action → 400, supervisor down → 503.

## Checking on them

```bash
systemctl --user status scout-supervisor          # the host side
tail -f .supervisor/audit.log                     # who switched what, when
cat .memory/personas.json                         # the switches
scout-compose --profile all ps                    # the containers
```

The persona logic is unit-tested without docker: `python -m pytest tests/test_personas.py` covers the allow-list, flag
precedence, the thinker gate and state parsing.

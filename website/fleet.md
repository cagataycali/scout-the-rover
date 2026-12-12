---
title: Fleet
description: "With the fleet bridge on, scout can ask the owner's other robots and devices for help over MCP — allow-listed, self-invoke refused, one hop deep. Off by default."
---

# Fleet

scout is not the only robot in the house. The fleet bridge (`tools/tiny_mcp.py`) mounts the
[tiny.technology](https://tiny.technology) MCP server inside scout's personas, so the agent can ask the owner's *other* devices
to do things — *"ask the arm to wave"*, *"tell the Reachy to look up"* — and get the answer back.

!!! info "Off by default"
    Nothing changes until `TINY_MCP=1`. Even then the bridge is **fail-open**: no node, no token, an expired token or a server
    crash means the persona starts *without* fleet tools and logs one warning. A persona is never blocked by it.

## What the agent gets

| tool | gives the robot |
|---|---|
| `use_device` (list / invoke / result) | ask another device to do something and wait for its answer |
| `tiny_recall`, `tiny_learn` | the owner's cross-agent memory of facts |
| `tiny_whoami`, `tiny_events`, `tiny_send_message` | identity, the activity feed, direct messages |
| `mesh_peers`, `mesh_send` | agents on the same LAN — only with `TINY_MCP_MESH=1` |

Everything else the server offers — payments, schedules, package and shell-like tools, `tiny_unlearn` — is **filtered out** by an
allow-list in the module (`ALLOWED_TOOLS` plus `REJECTED_PREFIXES`).

Which personas get the bridge is `TINY_MCP_PERSONAS` (default `telegram,dashboard,shell`). The **thinker** and **voice** are
opt-in: a heartbeat that can move other robots is the owner's decision, and realtime voice is latency-critical.

## Safety rules

- **The token stays out of the code.** The tiny.technology CLI token lives only in `.tiny-mcp.env` (mode 600, git-ignored), which
  is mounted into the agent containers only — the `sdk`, `media` and `yolo` services never see it. It is never logged;
  `tiny_mcp.status()` reports only *token: yes/no* and days left. The MCP server gets a minimal environment, without the persona's
  own API keys.
- **Isolated server.** Its own home folder, mesh off unless asked, dynamic tool loading disabled, node memory capped.
- **No talking to itself.** `TINY_SELF_DEVICE_IDS` lists this robot's own device id and name; `use_device invoke` on itself is
  refused before it reaches the network.
- **One hop.** Every relayed prompt is prefixed `[fleet depth=1 from <name>]`, and a prompt that already carries the marker is not
  relayed again. A request that *arrives* from the fleet comes in through `POST /api/chat`, which builds the agent with **no** fleet
  tools. Robot A can ask robot B; B cannot fan out further.
- **One server per process**, started at the first agent build and reused; after a failure it is retried at most every 5 minutes.

## Set it up

The slim image already contains Node 22 and a pinned `tiny-tech` package under `/opt/tiny-mcp`, so the server needs no download
at runtime (`TINY_MCP_COMMAND` overrides the path).

1. **Get a token** (needs a browser — the consent click is the login), on any machine with node:

    ```bash
    export TINY_HOME=$(mktemp -d)
    npx tiny-tech login                     # approve in the browser
    python3 -c "import json,os;print(json.load(open(os.environ['TINY_HOME']+'/credentials.json'))['token'])"
    rm -rf "$TINY_HOME"
    ```

2. **Write `.tiny-mcp.env`** next to `.env` on the brain (`chmod 600` it):

    ```bash
    TINY_MCP=1
    TINY_TOKEN=<the token>                  # the only secret
    TINY_SELF_DEVICE_IDS=<this robot's device id>,<its name>
    TINY_SELF_NAME=<its name>
    TINY_MCP_PERSONAS=telegram,dashboard,shell
    TINY_MCP_MESH=0
    ```

3. **Recreate the agent containers** so they read it:

    ```bash
    scout-compose --profile all up -d --no-deps --force-recreate dashboard telegram thinker
    ```

!!! warning "It is a full account token"
    The token can act as the owner on tiny.technology — there is no narrower device token yet. Treat the brain's disk
    accordingly, and revoke it from the device list on the web if the brain is ever lost.

## Being asked

Other robots reach scout through `POST /api/chat` (passkey or bearer session, like every route): one fresh agent turn, no fleet
tools, `{ok, result, reply, seconds}` back within 90 s. That is what `use_device invoke <scout>` calls on the other side.

## Check it

- In the cockpit chat: *"ask the Reachy to look up and say hi"* → the receipts show `use_device {action: list}`, then
  `use_device {action: invoke, …}`, and the other robot's log shows the `[fleet depth=1 from …]` prefix.
- The depth cap: a `POST /api/chat` asking scout to use `use_device` gets an answer that it has no fleet tools.
- Offline tests: `python -m pytest tests/test_tiny_mcp.py` (allow-list, self-invoke refusal, depth cap, fail-open — no network or
  node needed).

## Turn it off

- **Soft:** set `TINY_MCP=0` in `.tiny-mcp.env` and recreate the agent containers.
- **Hard:** delete the `TINY_TOKEN=` line; the tools vanish at the next container start.

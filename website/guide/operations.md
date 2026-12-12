---
title: Operations runbook
description: "Bring-up order, a 20-second health check, restart recipes, the tunnel, the watchdogs and the pre-demo checklist — commands only, no credentials."
---

# Operations runbook

Everything here is a command you can paste; nothing here is a secret. Credentials live in `.env` on the brain and nowhere else.

```bash
alias scout-compose='docker compose -f docker-compose.slim.yml -f docker-compose.slim.override.yml'
```

## Power-on order

1. **Network first.** The rover and the brain must share a network the rover can reach FrodoBots' cloud from (home Wi-Fi, or a
   phone hotspot at a venue). The rover joins on its own; the brain's containers come up with docker.
2. **Rover on.** Its LED breathes while it registers with Agora — give it a minute.
3. **Brain on.** `restart: unless-stopped` brings the whole stack back; `dashboard` waits for the SDK health check.
4. **Check the cameras** — the one thing that can silently stay down after a rover power-cycle (below). If the rover was off
   for hours, expect to restart the SDK once.

## Health in 20 seconds

```bash
scout-compose ps                                                        # all Up, sdk (healthy)
curl -sk https://localhost:8080/api/health | jq .                       # dashboard alive
curl -s http://localhost:8002/data | jq '{battery, signal_level, lamp}'  # SDK ↔ rover
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8002/v2/front # 200 = frames flowing (404 = no video yet)
curl -s http://localhost:8090/status | jq '{has_rear, mic_started, counts}'  # hub: rear camera found? mic flowing?
systemctl --user is-active scout-supervisor cloudflared 2>/dev/null     # host processes
```

## Restart recipes

| symptom | do |
|---|---|
| cameras 404 for > 1 min after a short reboot | wait for the SDK's video watchdog (rejoin ≤ 30 s after 6 misses); still dark → `scout-compose restart sdk` |
| rover was off for hours; it is back on but `/data` says `null` | the SDK is rejoining with expired tokens → `scout-compose restart sdk` (fresh tokens; joins in ~10 s) |
| hub `/status` says `has_rear: false` | the hub checks for the rear camera at start-up → `scout-compose restart media` once the rover streams |
| dashboard 502 on `/api/frame` but `/data` fine | same as above — it proxies the SDK |
| agent answers but never drives | did someone press **STOP** in the last 5 s? is the 🕹 **thinker drive** switch off? (`cat .memory/estop.json .memory/personas.json`) — or the turn came from a sibling via `/api/chat`, which is advisory |
| voice persona silent | `scout-compose logs --tail 50 voice` — a `401 invalid_api_key` line means rotate `OPENAI_API_KEY` in `.env`, then `scout-compose up -d --force-recreate voice` |
| voice on, speaker works, never answers | the mic may be delivering zeros — see [Troubleshooting → Voice](troubleshooting.md#voice) |
| persona pills spin forever | `systemctl --user status scout-supervisor`; the socket `./.supervisor/scout-supervisor.sock` must exist and be mounted |
| passkey login fails on a new device | you are on a raw IP or plain HTTP — use the hostname + HTTPS; check `SCOUT_AUTH_RP_ID` |
| replay shows the same video for every episode | the episode index has no footer — [repair it](../datasets.md#repair-a-broken-index) |
| after editing `.env` | `scout-compose up -d --force-recreate <service>` (env_file is read at create time) |
| after editing code / Dockerfile | `scout-compose build && scout-compose --profile all up -d` |

## The tunnel

```bash
systemctl --user status cloudflared      # or: sudo systemctl status cloudflared
cloudflared tunnel list
cloudflared tunnel info <name>
curl -s -o /dev/null -w '%{http_code}\n' https://scout.example.com/api/health
```

A **530** from Cloudflare means the origin (the brain) is down or the tunnel process isn't running; a **401** means the tunnel is
fine and the gate is doing its job. Cloudflare caches `/css` and `/js` for hours — bump `?v=` on asset URLs when you ship UI.

## Watchdogs already in place

- **SDK video watchdog** (`VIDEO_WATCHDOG=true` in our SDK fork): polls the browser page every 5 s; after 6 misses it refreshes
  tokens and rejoins the Agora channel, backing off 30 → 300 s. Fixes the "rover rebooted, cameras 404 for hours" failure.
  Known gap: after a long outage, camera requests keep relaunching the page, the watchdog never sees it up long enough, and the
  page keeps rejoining with expired tokens — restart the SDK ([field note](../notes/2026-12-11-wifi-latency-and-watch.md#two-bugs)).
- **Rover mic**: the SDK page re-attaches its capture to the live audio track after a reconnect, and the voice agent re-claims a
  silent mic after `VOICE_MIC_RESTART_S`.
- **Voice provider back-off**: fatal provider errors slow the restart loop instead of hammering the media path.
- **Episode sealing**: every saved episode is finalized immediately, so a SIGKILL only ever loses the in-flight one.
- **docker `restart: unless-stopped`** on every service.

## Before a demo

- [ ] `scout-compose ps` all Up; cameras 200; battery > 50 %.
- [ ] Open the cockpit on the phone you'll demo with; passkey works; joystick moves the rover; **STOP** stops it.
- [ ] Decide the thinker: off for a scripted demo (it emotes/moves every `THINKER_INTERVAL`), on for "look, it's alive".
- [ ] Voice: one persona only; confirm `voice up (provider=… voice=…)` in the logs; say hello once.
- [ ] Recording: leave **rec** on — the demo becomes a dataset.
- [ ] Print the field card (`make field-card`) if others should enrol.

## Stopping cleanly

```bash
scout-compose rm -sf voice                 # free the rover mic first
scout-compose --profile all stop           # keeps containers + volumes
scout-compose --profile all down           # removes containers; passkeys/TLS survive in the volume
```

Power the rover off last — the SDK tolerates a vanished rover better than the rover tolerates a vanished SDK mid-`/control`.

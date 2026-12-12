---
title: Phone (SMS)
description: "The rover has its own SIM and phone number. Text it from any phone; trusted numbers get the full agent, everyone else a chat-only reply."
---

# Phone (SMS)

The Earth Rover Mini+ carries a cellular modem (a Quectel EG25-G) for its 4G link. With a [Hologram](https://www.hologram.io/)
SIM in it, the rover also has a **real phone number** — and scout answers texts sent to it.

!!! warning "Experimental"
    Inbound texts work: they reach the agent within a few seconds. Two parts are not verified yet. **Sender numbers:**
    Hologram's event does not carry the sender, and the usage log scout reads it from has stayed empty in testing, so most
    texts are treated as coming from an unknown number. **Outbound delivery:** Hologram's API accepted outbound texts, but they
    did not arrive. Treat this channel as receive-first until both are confirmed.

## How a text becomes a turn

The rover's firmware never exposes the modem to scout, so everything goes through Hologram's cloud API rather than AT commands.

```mermaid
sequenceDiagram
    participant P as a phone
    participant H as Hologram cloud
    participant D as scout dashboard
    participant A as scout agent
    P->>H: SMS to the rover's number
    H->>D: Alert webhook (/hooks/hologram/‹secret›) or the poller reads /csr/data
    D->>D: dedupe, look up the sender, trusted or not?
    D->>A: one agent turn (full tools, or chat-only)
    A-->>D: final answer
    D->>H: POST /sms/outgoing
    H-->>P: SMS from the rover's number
```

- **Webhook or poller.** A Hologram *Alert* on the `_SMS_DT_` tag can call the dashboard at `/hooks/hologram/<secret>` — that
  route sits outside `/api/` so the passkey wall does not block Hologram, and the secret in the path is its only key. Alerts
  cannot be created through Hologram's API; add one in the Hologram dashboard. Without a webhook, a poller reads `/csr/data`
  every `HOLOGRAM_POLL_SECONDS` (default 30). Run **one** poller per SIM, or every text is answered twice.
- **Dedupe.** Webhook and poller can both see the same message; scout dedupes on text and time.
- **Trusted or not.** Numbers in `HOLOGRAM_ALLOWED_NUMBERS` get the full rover agent — they can make it drive. Everyone else
  gets `HOLOGRAM_PUBLIC_MODE`: `chat` (default, a reply with no rover tools) or `ignore`. Hologram's own cloud numbers and
  `HOLOGRAM_IGNORE_NUMBERS` are never answered.
- **The reply.** The agent's final answer for that turn is texted back. The agent does not need to call a tool to reply.

## The `phone` tool

Every persona can use the rover's number on its own, through one tool ([reference](reference/tools/hologram.md)):

| action | does |
|---|---|
| `send_sms` | text a number from the rover's number (short, plain text) |
| `inbox` | the latest texts people sent the rover |
| `history` | the thread with one number, or everything |
| `status` | SIM state, carrier, online or not, last session, cell-tower location (lat/lon ± range), data used |
| `sms_device`, `send_data` | diagnostics: an SMS or raw TCP/UDP *to* the modem (nothing on the stock firmware listens) |

Outbound texts are capped: `HOLOGRAM_SMS_MAX_PER_HOUR` (default 30, all destinations) and `HOLOGRAM_SMS_MAX_CHARS` (default
480, about three segments). With an allow-list set, outbound texts only go to allowed numbers plus anyone who texted in during
the last 24 hours.

## In the cockpit

The ⚙️ drawer has a **Phone** tab: SIM and modem status, the message log, and a box to send a text from the rover's number.
Behind it are passkey-protected routes:

| route | what |
|---|---|
| `GET /api/phone/status` | SIM/modem snapshot and channel config |
| `GET /api/phone/messages` | the SMS log (`?limit=&peer=&after=`) |
| `POST /api/phone/send` | `{to, text}` — text from the rover's number |
| `POST /api/phone/poll` | pull `/csr/data` now |

## Set it up

1. Put a Hologram SIM in the rover's modem and activate it in the Hologram dashboard. Note the number.
2. Create an API key in Hologram (Account → API key).
3. Fill in `.env` on the brain:

    ```bash
    HOLOGRAM_API_KEY=...
    HOLOGRAM_PHONE_NUMBER=+1...           # the rover's number, E.164
    HOLOGRAM_DEVICE_ID=                   # optional: found from the number when empty
    HOLOGRAM_ORG_ID=                      # optional: only used for that lookup
    HOLOGRAM_ALLOWED_NUMBERS=+1...,+44... # who gets the full agent
    HOLOGRAM_PUBLIC_MODE=chat             # or ignore
    HOLOGRAM_WEBHOOK_SECRET=$(openssl rand -hex 16)
    HOLOGRAM_POLL_SECONDS=30              # 0 = webhook only
    ```

4. Optional: in the Hologram dashboard add an Alert on tag `_SMS_DT_` that calls
   `https://<your-public-host>/hooks/hologram/<HOLOGRAM_WEBHOOK_SECRET>`.
5. Recreate the dashboard so it reads the new env: `scout-compose up -d --force-recreate dashboard`.
6. Text the number. The message shows up in the Phone tab, and the dashboard log shows the turn.

!!! danger "Keep the number and the secret private"
    Anyone who has the number can text the robot, and anyone with the webhook secret can inject messages. Keep both out of
    commits, screenshots and issues; keep `HOLOGRAM_ALLOWED_NUMBERS` short; leave `HOLOGRAM_PUBLIC_MODE` at `chat` or
    `ignore` so unknown senders can never drive.

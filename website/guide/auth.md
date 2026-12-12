---
title: Auth & HTTPS
description: "The cockpit is sealed with passkeys. Why it needs HTTPS and a hostname, how to enrol yourself and others, and how to make phones trust it with zero warnings."
---

# Auth & HTTPS

Only people with an enrolled **passkey** can drive scout. There are no passwords: Face ID, Touch ID, Windows Hello or a
security key signs you in, and the browser gets a short-lived session token. A global middleware checks it on every `/api/*`
route and every WebSocket ([the gate](../dashboard.md#the-gate)).

Passkeys (WebAuthn) come with two browser rules, and most setup problems are one of them:

1. **HTTPS.** The browser only runs the passkey ceremony in a secure context: `https://…` or `http://localhost`.
2. **A hostname, not an IP.** The passkey is bound to a domain name (the *relying-party id*). `192.168.1.50` is not one, so
   `https://192.168.1.50:8080` is secure but still cannot enrol a passkey.

## Enrol the first passkey

Open the cockpit by a **name** — `https://scout.local:8080` on the LAN, or your tunnel hostname. With no passkeys stored it
shows an enrolment screen: *Create passkey* → Face ID / Touch ID → done. From that moment the rover is sealed, and the next
visitor sees a sign-in screen.

!!! danger "Close the door first if the rover is public"
    Without a bootstrap token, the **first** visitor can enrol freely. If the cockpit is reachable from the internet before
    you enrol, set `SCOUT_AUTH_BOOTSTRAP_TOKEN` to a one-time secret; enrolment then asks for it.

## Add more people

⚙️ → **access** → *Admin passkeys*: enrol another device (yours or a teammate's), rename or remove passkeys. The last one
cannot be removed, so nobody locks everyone out. For a venue, print the [field card](#the-field-kit) — a QR that takes a phone
straight to enrolment.

## Getting a hostname

Pick one:

| option | how | good for |
|---|---|---|
| **mDNS** (default) | the dashboard advertises `scout.local` on the LAN (`SCOUT_MDNS_NAME` changes the name) | home and the field — macOS, iOS, Windows 10+ and most Linux resolve it with no setup |
| **hosts file** | add `<brain's IP>  scout.local` to the *client's* `/etc/hosts` | a laptop on a network that blocks mDNS |
| **a real domain** | a Cloudflare tunnel ([Install, step 5](../start/install.md#5-optional-a-public-hostname)) or your own DNS | reaching the rover from anywhere |

Behind a tunnel or proxy, tell the gate the public name: `SCOUT_AUTH_RP_ID=scout.example.com` and
`SCOUT_AUTH_ORIGIN=https://scout.example.com`. The sign-in screen warns clearly when it detects a raw IP or plain HTTP.

!!! note "mDNS from docker"
    mDNS has to reach the LAN. With the compose bridge network, `scout.local` may not resolve from other devices; the field card
    falls back to the IP, or run the dashboard with `network_mode: host`.

## HTTPS without warnings

With `DASH_TLS=true` (the docker default) the dashboard serves HTTPS on its own. Where the certificate comes from, in order:

1. **Your own certificate** — `DASH_TLS_CERT` and `DASH_TLS_KEY` (Let's Encrypt, a private CA…).
2. **mkcert** (baked into the image, `DASH_TLS_MKCERT=auto`) — a local certificate authority signs a certificate for the
   brain's names and LAN IPs. Browsers that trust that CA show **no warning**.
3. **Self-signed** — works everywhere, with a one-time *"not private"* warning to click through.

To make a phone trust the mkcert CA once:

- Open **`/trust`** on the phone. It shows a QR to **`/ca`** (the CA file) and steps for that phone's OS.
- **iOS:** open `/trust` in Safari → tap the CA → allow the profile → *Settings → Profile Downloaded → Install* →
  *Settings → General → About → Certificate Trust Settings* → switch it **on**.
- **Android:** download the CA from `/trust` → *Settings → Security → Encryption & credentials → Install a certificate → CA
  certificate*.

The CA lives in the persisted volume (`CAROOT=/app/.scout_auth_vol/mkcert-ca`), so phones stay trusted across image rebuilds —
deleting that volume means every phone has to trust it again.

Through a Cloudflare tunnel none of this matters for visitors: Cloudflare serves a real certificate at the edge.

## The field kit

For a demo venue, three things make *"scan and drive"* work:

```bash
make field-card                          # prints an ASCII QR, writes field_setup_qr.png + a printable field_setup.html
BOOTSTRAP=field-secret make field-card   # embeds a one-time enrolment token in the card
```

`/field-card` serves the same card live. The flow: power on → the dashboard advertises `scout.local` and mints its certificate →
show the card → a teammate joins the Wi-Fi, scans, trusts the CA (or clicks through once) and enrols → driving.

## Scripts and machines

A script can mint a session inside the dashboard container and send it as a bearer token:

```bash
TOKEN=$(docker exec scout-slim-dashboard python3 -c "import auth; print(auth.issue_token('cli', 'ops'))")
curl -sk -H "Authorization: Bearer $TOKEN" https://localhost:8080/api/telemetry
```

## Settings

| variable | default | |
|---|---|---|
| `SCOUT_AUTH_ENABLED` | `true` | the master switch |
| `SCOUT_AUTH_RP_ID` | from the request's host | the passkey domain — set it behind a proxy |
| `SCOUT_AUTH_ORIGIN` | from the request | the expected origin — set it behind a proxy |
| `SCOUT_AUTH_STORE` | `./.scout_auth.json` (docker: in the volume) | passkeys and the session signing secret |
| `SCOUT_AUTH_TOKEN_TTL` | `86400` | session length, seconds |
| `SCOUT_AUTH_BOOTSTRAP_TOKEN` | — | a one-time secret required to enrol |
| `DASH_TLS` | `false` locally, `true` in docker | serve HTTPS |
| `DASH_TLS_DIR` | `./.scout_tls` | where the generated certificate is kept |
| `DASH_TLS_HOSTS` | — | extra names for the certificate |
| `DASH_TLS_CERT`, `DASH_TLS_KEY` | — | bring your own certificate |
| `DASH_TLS_MKCERT` | `auto` | use mkcert when installed; `off` to skip |
| `SCOUT_MDNS`, `SCOUT_MDNS_NAME` | `true`, `scout` | advertise `<name>.local` |

**Locked out?** The passkeys live in `auth.json` inside the `scout-auth-slim` volume. Remove it and the next visitor enrols
again — set `SCOUT_AUTH_BOOTSTRAP_TOKEN` first if the rover is reachable from the internet.

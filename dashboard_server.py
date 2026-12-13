#!/usr/bin/env python3
"""
🛞 scout dashboard server — drive the Earth Rover Mini from the web.

A single FastAPI app that:
  • serves the dashboard in ./docs (Strands design: strands-labs/robots docs tokens)
  • streams the scout agent over WebSocket (/ws/chat) with a custom
    callback_handler (token + tool-use + telemetry events, à la devduck)
  • proxies the Earth Rovers SDK (camera frames, telemetry, control, speak)
    so the browser never needs CORS gymnastics
  • exposes a live config API (system prompt, model id, env credentials)
    so you can retune scout without touching files
  • bridges browser mic ↔ bidi voice model over /ws/voice (PCM16)

Run:  python dashboard_server.py            # :8080
      DASH_PORT=9000 python dashboard_server.py
      make dashboard

The WS URL is a *client-side* parameter — the dashboard asks where to
connect (defaults to its own origin), so you can host the static page
anywhere and point it at a rover-side server.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import queue
import threading
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

import requests
from dotenv import load_dotenv, dotenv_values, set_key, unset_key
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

# 🔐 WebAuthn auth guard (passkey passwordless)
try:
    import auth as scout_auth
    _AUTH_OK = True
except Exception as _e:
    print(f"⚠️  auth module not loaded: {_e}", flush=True)
    scout_auth = None
    _AUTH_OK = False

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
ENV_FILE = ROOT / ".env"

load_dotenv(ENV_FILE)

def _resolve_sdk_url() -> str:
    """Live SDK base URL. Re-reads env each call so the dashboard can change
    the rover SDK port/host at runtime via /api/config without a restart."""
    return os.getenv("ROVER_SDK_URL", "http://localhost:8002").rstrip("/")


# Back-compat module global (snapshot at import; prefer _resolve_sdk_url()).
ROVER_SDK_URL = _resolve_sdk_url()
DASH_PORT = int(os.getenv("DASH_PORT", "8080"))
DASH_HOST = os.getenv("DASH_HOST", "0.0.0.0")

app = FastAPI(title="scout dashboard")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 🎞️ Dataset replay API (episode browser + timeline scrubber + reasoning overlay)
try:
    import dashboard_replay
    dashboard_replay.mount(app)
except Exception as _e:
    print(f"⚠️  replay API not mounted: {_e}", flush=True)


# 🔏 On-device CA-trust page (iOS / Android). Served at /trust. Detects the OS
# and shows the exact steps to install + trust scout's mkcert root CA so the
# browser shows NO certificate warning. {placeholders} filled by trust_page().
_TRUST_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>scout · trust this device</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600&family=JetBrains+Mono:wght@400;500;600;700&display=swap">
<style>
  :root {{ --bg:#000; --fg:#fff; --fg-light:#b6b6b6; --muted:#999696; --line:#28292a; --line-strong:#fff; --accent:#00cc60; --on-accent:#000; --chip:#28292a; --warn:#f6bc00; }}
  @media (prefers-color-scheme: light) {{ :root {{ --bg:#fff; --fg:#000; --fg-light:#3d3c3c; --muted:#767373; --line:rgba(0,0,0,.15); --line-strong:#000; --accent:#007a3d; --on-accent:#fff; --chip:#f4f4f4; --warn:#946e00; }} }}
  body {{ font-family:"Space Grotesk",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--fg); margin:0; padding:24px; display:flex; justify-content:center; -webkit-font-smoothing:antialiased; }}
  .card {{ width:min(460px,92vw); background:var(--bg); border:1px solid var(--line-strong); border-radius:12px; padding:28px; }}
  .brand {{ display:flex; justify-content:center; align-items:baseline; gap:10px; margin-bottom:4px; }}
  .brand svg {{ height:16px; width:auto; fill:var(--accent); }}
  .brand b {{ font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace; font-size:15px; font-weight:600; }}
  h1 {{ font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace; font-size:18px; font-weight:600; margin:14px 0 4px; text-align:center; }}
  .sub {{ color:var(--muted); font-size:13px; margin:0 0 18px; text-align:center; line-height:1.6; }}
  .mode {{ display:inline-block; font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace; font-size:10px; letter-spacing:.06em; text-transform:uppercase; padding:3px 9px; border-radius:999px; color:var(--accent); border:1px solid var(--accent); }}
  .qr {{ background:#fff; border:1px solid var(--line); border-radius:8px; padding:12px; display:block; width:max-content; margin:14px auto; }}
  .qr img {{ display:block; width:220px; height:220px; image-rendering:pixelated; }}
  .dl {{ display:block; text-align:center; margin:6px 0 18px; }}
  .dl a {{ color:var(--accent); font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace; font-weight:600; font-size:13px; text-decoration:underline; text-underline-offset:.18em; }}
  .seg {{ display:flex; gap:8px; margin:0 0 14px; }}
  .seg button {{ flex:1; padding:9px; border-radius:999px; border:1px solid var(--line-strong); background:transparent; color:var(--fg); font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; font-weight:500; cursor:pointer; }}
  .seg button.on {{ background:var(--accent); color:var(--on-accent); border-color:var(--accent); font-weight:600; }}
  .steps {{ display:none; }} .steps.on {{ display:block; }}
  ol {{ font-size:13.5px; line-height:1.75; color:var(--fg-light); padding-left:20px; margin:6px 0 0; }}
  ol b {{ color:var(--fg); }}
  code {{ font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace; background:var(--chip); color:var(--fg-light); padding:1px 6px; border-radius:3px; font-size:12px; }}
  .warn {{ border:1px dashed var(--warn); color:var(--fg-light); border-radius:8px; padding:12px; font-size:13px; margin:0 0 16px; line-height:1.5; }}
  .warn b {{ color:var(--warn); }}
  .foot {{ margin-top:18px; font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace; font-size:10.5px; color:var(--muted); text-align:center; }}
</style></head><body>
<div class="card">
  <div class="brand">{wordmark}</div>
  <h1>trust this device</h1>
  <p class="sub">install the rover CA so the browser shows no certificate warning<br>
     <span class="mode">{mode}</span></p>
  {selfsigned_note}
  <div class="qr"><img src="data:image/png;base64,{qr_b64}" alt="CA QR"></div>
  <div class="dl"><a href="{ca_url}" download="scout-rootCA.crt">download scout-rootCA.crt</a></div>

  <div class="seg">
    <button id="biOS" class="on" onclick="seg('iOS')">iPhone / iPad</button>
    <button id="bAnd" onclick="seg('And')">Android</button>
  </div>

  <div id="siOS" class="steps on">
    <ol>
      <li>Tap the QR / download link above in <b>Safari</b> — allow the profile.</li>
      <li><b>Settings → Profile Downloaded → Install</b> (top-right), enter passcode.</li>
      <li><b>Settings → General → About → Certificate Trust Settings</b>.</li>
      <li>Toggle <b>ON</b> for <code>scout</code> / <code>mkcert</code>. Done — open the dashboard.</li>
    </ol>
  </div>
  <div id="sAnd" class="steps">
    <ol>
      <li>Tap the download link above to save <code>scout-rootCA.crt</code>.</li>
      <li><b>Settings → Security → Encryption &amp; credentials → Install a certificate → CA certificate</b>.</li>
      <li>Pick the downloaded file, confirm <b>Install anyway</b>.</li>
      <li>Open the dashboard — no warning. (Some apps need <i>user CA</i> trust enabled.)</li>
    </ol>
  </div>
  <div class="foot">After trusting, return to the field card or open the dashboard directly.</div>
</div>
<script>
  function seg(k){{
    document.getElementById('biOS').classList.toggle('on', k==='iOS');
    document.getElementById('bAnd').classList.toggle('on', k==='And');
    document.getElementById('siOS').classList.toggle('on', k==='iOS');
    document.getElementById('sAnd').classList.toggle('on', k==='And');
  }}
  // auto-pick based on UA
  if (/android/i.test(navigator.userAgent)) seg('And');
</script>
</body></html>"""

# 🔐 Auth routes (WebAuthn passkey) + guards

def _auth_guard_http(request: "Request"):
    """Raise 401 unless authed. No-op if auth module/feature disabled."""
    if not _AUTH_OK or scout_auth is None:
        return None
    return scout_auth.require_auth(request)


@app.get("/auth/status")
async def auth_status(request: Request):
    if not _AUTH_OK:
        return {"enabled": False, "setup_required": False, "available": False}
    return {**scout_auth.status(request), "available": True}


@app.post("/auth/register/begin")
async def auth_register_begin(request: Request):
    if not _AUTH_OK:
        raise HTTPException(503, "auth unavailable")
    body = await request.json()
    # If credentials already exist, adding another passkey requires a session.
    if scout_auth.has_credentials():
        scout_auth.require_auth(request)
    return scout_auth.begin_registration(
        request,
        label=body.get("label", "admin passkey"),
        bootstrap=body.get("bootstrap", ""),
    )


@app.post("/auth/register/finish")
async def auth_register_finish(request: Request):
    if not _AUTH_OK:
        raise HTTPException(503, "auth unavailable")
    body = await request.json()
    res = scout_auth.finish_registration(
        request, body.get("challenge_id", ""), body.get("credential", {})
    )
    resp = JSONResponse(res)
    resp.set_cookie("scout_session", res["token"], httponly=True, samesite="lax", max_age=scout_auth.TOKEN_TTL)
    return resp


@app.post("/auth/login/begin")
async def auth_login_begin(request: Request):
    if not _AUTH_OK:
        raise HTTPException(503, "auth unavailable")
    return scout_auth.begin_authentication(request)


@app.post("/auth/login/finish")
async def auth_login_finish(request: Request):
    if not _AUTH_OK:
        raise HTTPException(503, "auth unavailable")
    body = await request.json()
    res = scout_auth.finish_authentication(
        request, body.get("challenge_id", ""), body.get("credential", {})
    )
    resp = JSONResponse(res)
    resp.set_cookie("scout_session", res["token"], httponly=True, samesite="lax", max_age=scout_auth.TOKEN_TTL)
    return resp


@app.post("/auth/logout")
async def auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("scout_session")
    return resp


@app.get("/auth/credentials")
async def auth_credentials(request: Request):
    """List enrolled passkeys (admin only)."""
    if not _AUTH_OK:
        raise HTTPException(503, "auth unavailable")
    scout_auth.require_auth(request)
    me = None
    try:
        me = scout_auth.require_auth(request).get("sub")
    except Exception:
        pass
    creds = scout_auth.list_credentials()
    for c in creds:
        c["current"] = (c["id"] == me)
    return {"credentials": creds}


@app.post("/auth/credentials/rename")
async def auth_credentials_rename(request: Request):
    if not _AUTH_OK:
        raise HTTPException(503, "auth unavailable")
    scout_auth.require_auth(request)
    body = await request.json()
    return scout_auth.rename_credential(body.get("id", ""), body.get("name", ""))


@app.post("/auth/credentials/delete")
async def auth_credentials_delete(request: Request):
    if not _AUTH_OK:
        raise HTTPException(503, "auth unavailable")
    scout_auth.require_auth(request)
    body = await request.json()
    return scout_auth.delete_credential(body.get("id", ""))


# 🔐 Global auth middleware — seals every /api/* route (incl. replay) behind a
# valid session. Public allowlist: the auth ceremony, static assets, the page
# shell (so the login screen can load), and nothing that touches the rover.
_PUBLIC_PREFIXES = ("/auth/", "/css/", "/js/")
_PUBLIC_EXACT = {"/", "/replay", "/field-card", "/trust", "/ca", "/favicon.ico", "/api/health"}


@app.middleware("http")
async def _auth_middleware(request: Request, call_next):
    if not (_AUTH_OK and scout_auth and scout_auth.AUTH_ENABLED):
        return await call_next(request)
    path = request.url.path
    if path in _PUBLIC_EXACT or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
        return await call_next(request)
    # everything else under /api requires a session
    if path.startswith("/api/"):
        try:
            scout_auth.require_auth(request)
        except HTTPException as e:
            return JSONResponse({"error": e.detail}, status_code=e.status_code)
    return await call_next(request)


# Agent session — lazily built so the server boots even if creds are missing.
# Rebuilt whenever config (system prompt / model) changes via the dashboard.
_agent_lock = threading.Lock()
_agent = None
_agent_busy = threading.Lock()  # only one agent turn at a time

# 📱 Phone — SMS in/out through the rover's Hologram SIM (phone_channel.py).
# POST /hooks/hologram/<HOLOGRAM_WEBHOOK_SECRET> is the Hologram Alert target: it sits
# outside /api/ (the auth middleware only seals /api/*), authenticated by the path secret.
try:
    import phone_channel
    phone_channel.mount(app, busy_lock=_agent_busy, auth_guard=_auth_guard_http)
except Exception as _e:
    print(f"⚠️  phone channel not mounted: {_e}", flush=True)


def _build_agent():
    """Construct the scout agent (imports are deferred to keep boot fast)."""
    import agent as scout_agent  # noqa
    import importlib
    importlib.reload(scout_agent)  # pick up any env changes
    a = scout_agent.build_agent(persona="dashboard")
    return a, scout_agent


def get_agent():
    global _agent
    with _agent_lock:
        if _agent is None:
            _agent, _ = _build_agent()
        return _agent


def reset_agent():
    """Drop the cached agent so the next turn rebuilds with fresh config."""
    global _agent
    with _agent_lock:
        _agent = None


# WS streaming callback handler — pushes structured events into a thread-safe
# queue that the websocket coroutine drains and forwards to the browser.
# Mirrors the devduck callback_handler kwargs contract.
class WSStreamHandler:
    def __init__(self, q: "queue.Queue[dict]"):
        self.q = q
        self._tool_ids: set[str] = set()

    def __call__(self, **kwargs: Any) -> None:
        data = kwargs.get("data")
        complete = kwargs.get("complete", False)
        current_tool_use = kwargs.get("current_tool_use") or {}
        reasoning_text = kwargs.get("reasoningText")
        message = kwargs.get("message") or {}

        if reasoning_text:
            self.q.put({"type": "reasoning", "data": reasoning_text})

        if data:
            self.q.put({"type": "token", "data": data, "complete": bool(complete)})

        # tool-use start (announce once per tool id)
        if current_tool_use and current_tool_use.get("name"):
            tid = current_tool_use.get("toolUseId", "")
            if tid and tid not in self._tool_ids:
                self._tool_ids.add(tid)
                self.q.put({
                    "type": "tool",
                    "status": "start",
                    "name": current_tool_use.get("name"),
                    "id": tid,
                })

        # the finished assistant message carries each tool call's complete input
        if isinstance(message, dict) and message.get("role") == "assistant":
            for c in message.get("content", []):
                if isinstance(c, dict) and "toolUse" in c:
                    tu = c["toolUse"]
                    self.q.put({
                        "type": "tool", "status": "input",
                        "id": tu.get("toolUseId", ""), "name": tu.get("name", ""),
                        "input": _clip_json(tu.get("input")),
                    })

        # tool results (from user-role messages): status + a text excerpt + up to two photos
        if isinstance(message, dict) and message.get("role") == "user":
            for c in message.get("content", []):
                if isinstance(c, dict) and "toolResult" in c:
                    tr = c["toolResult"]
                    self.q.put({
                        "type": "tool",
                        "status": tr.get("status", "done"),
                        "id": tr.get("toolUseId", ""),
                        **_tool_result_payload(tr, with_images=True),
                    })


def _clip_json(v: Any, limit: int = 1200) -> Any:
    """Tool input for the browser: the dict itself when small, else a clipped JSON string."""
    try:
        s = json.dumps(v, default=str)
    except Exception:
        return str(v)[:limit]
    return v if len(s) <= limit else s[:limit] + "…"


def _tool_result_payload(tr: dict, with_images: bool) -> dict:
    """Text excerpt + (optionally) up to two images of a Strands toolResult, browser-ready."""
    texts, images, n_img = [], [], 0
    for c in tr.get("content", []) or []:
        if not isinstance(c, dict):
            continue
        if "text" in c:
            texts.append(str(c["text"]))
        elif "json" in c:
            texts.append(json.dumps(c["json"], default=str))
        elif "image" in c:
            n_img += 1
            im = c["image"] or {}
            b = (im.get("source") or {}).get("bytes")
            if with_images and len(images) < 2 and isinstance(b, (bytes, bytearray)) and len(b) < 700_000:
                images.append(f"data:image/{im.get('format', 'jpeg')};base64,{base64.b64encode(b).decode()}")
    out = {"result": "\n".join(texts)[:1500]}
    if images:
        out["images"] = images
    if n_img:
        out["n_images"] = n_img
    return out


def _run_turn_blocking(prompt: str, q: "queue.Queue[dict]") -> None:
    """Run ONE agent turn in a worker thread, streaming events into q."""
    try:
        import agent as scout_agent
        import memory as _memory
        with _agent_busy:
            a = get_agent()
            # Per-turn live state injection (same as REPL).
            try:
                a.system_prompt = (
                    f"{_memory.recall_block(channel='cockpit')}\n"   # every channel, one Scout
                    f"{scout_agent.live_state_block()}\n"
                    f"{scout_agent.spatial_block()}\n"       # room map + estimated pose
                    f"{scout_agent.perception_block()}\n"    # what YOLO sees right now
                    f"{_get_active_prompt()}"
                    + __import__("tools.tiny_mcp", fromlist=["x"]).prompt_block("dashboard")
                )
            except Exception:
                pass
            a.callback_handler = WSStreamHandler(q)

            _memory.record("cockpit", "owner", prompt)      # now: the voice session hears of it at once
            scout_agent._auto_recorder.begin_turn(prompt)
            result = None
            try:
                result = a(scout_agent.build_turn_input(prompt))
            finally:
                scout_agent._auto_recorder.end_turn()
                _memory.record("cockpit", "scout", _memory.reply_text(result))

            # Final text
            text = ""
            try:
                msg = getattr(result, "message", None)
                if msg and isinstance(msg, dict):
                    text = "\n".join(
                        c.get("text", "") for c in msg.get("content", []) if "text" in c
                    )
                else:
                    text = str(result)
            except Exception:
                text = str(result)
            q.put({"type": "done", "text": text})
    except Exception as e:
        q.put({"type": "error", "error": str(e)})
    finally:
        q.put({"type": "__END__"})


def _history_items(messages: list, limit: int = 80) -> list:
    """The dashboard agent's conversation, flattened for the chat pane: user/bot text plus one
    item per tool call (input + result excerpt, no image bytes). The per-turn camera frames
    build_turn_input() wraps around each prompt are stripped back to what was typed."""
    items: list = []
    tools: Dict[str, dict] = {}
    for m in messages:
        role = m.get("role")
        texts = []
        for c in m.get("content", []) or []:
            if not isinstance(c, dict):
                continue
            if "text" in c:
                texts.append(str(c["text"]))
            elif "toolUse" in c and role == "assistant":
                tu = c["toolUse"]
                it = {"kind": "tool", "id": tu.get("toolUseId", ""), "name": tu.get("name", ""),
                      "input": _clip_json(tu.get("input")), "status": "start"}
                tools[it["id"]] = it
                if texts:
                    items.append({"kind": "bot", "text": "\n".join(texts).strip()})
                    texts = []
                items.append(it)
            elif "toolResult" in c:
                tr = c["toolResult"]
                it = tools.get(tr.get("toolUseId", ""))
                if it is not None:
                    it["status"] = tr.get("status", "success")
                    it.update(_tool_result_payload(tr, with_images=False))
        text = "\n".join(texts).strip()
        if not text:
            continue
        if role == "user":
            if "[User]:" in text:
                text = text.split("[User]:", 1)[1].strip()
            elif text.startswith("[Live rover view"):
                continue
            items.append({"kind": "user", "text": text})
        elif role == "assistant":
            items.append({"kind": "bot", "text": text})
    return items[-limit:]


@app.get("/api/chat/history")
async def api_chat_history(request: Request):
    """What this dashboard's agent has said so far (shared by every open tab/device). Falls back
    to the persistent turn log when the agent hasn't been built (fresh boot / config change)."""
    _auth_guard_http(request)
    a = _agent
    if a is not None:
        try:
            return {"source": "agent", "items": _history_items(list(a.messages))}
        except Exception as e:
            print(f"⚠️ history: {e}", flush=True)
    try:
        import memory as _memory
        rows = _memory.recent(10, channel="cockpit")       # every channel, labelled
    except Exception:
        rows = []
    items = []
    for r in rows:
        tag = "" if r["channel"] == "cockpit" else f"[{r['channel']}] "
        items.append({"kind": "user" if r["role"] == "owner" else "bot", "text": tag + r["text"],
                      "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(r["ts"])), "channel": r["channel"]})
    return {"source": "memory", "items": items}


_ACTIVITY_DB = ROOT / ".memory" / "mem.db"


def _activity_rows(after: int, limit: int, days: int) -> list:
    import re
    import sqlite3
    if not _ACTIVITY_DB.exists():
        return []
    con = sqlite3.connect(f"file:{_ACTIVITY_DB}?mode=ro", uri=True, timeout=2)
    try:
        rows = con.execute(
            "SELECT id, source, text, importance, created_at FROM voice_bridge "
            "WHERE id > ? AND created_at > datetime('now', ?) ORDER BY id DESC LIMIT ?",
            (after, f"-{days} days", limit)).fetchall()
    finally:
        con.close()
    out = []
    for rid, source, text, importance, created in rows:
        m = re.match(r"\s*\**\s*ACTION:\**\s*(.*?)\s*\|\s*\**WHY:\**\s*(.*)", text or "", re.S)
        out.append({
            "id": rid, "source": source, "importance": importance,
            "ts": (str(created).replace(" ", "T") + "Z") if created else None,   # SQLite CURRENT_TIMESTAMP is UTC
            "action": m.group(1) if m else None, "why": m.group(2) if m else None,
            "text": None if m else (text or "")[:600],
        })
    return out


@app.get("/api/activity")
async def api_activity(request: Request, after: int = 0, limit: int = 40, days: int = 7):
    """What the other personas have been doing (thinker ACTION/WHY lines, Telegram messages, …)
    from the shared voice_bridge log in .memory/mem.db. Newest first; ?after=<id> for only-new."""
    _auth_guard_http(request)
    limit = max(1, min(200, int(limit)))
    days = max(1, min(90, int(days)))
    try:
        return {"items": await asyncio.to_thread(_activity_rows, int(after), limit, days), "days": days}
    except Exception as e:
        return JSONResponse({"items": [], "error": str(e)[:200]}, status_code=200)


# Active system prompt override (set via dashboard). None → use agent.BASE_PROMPT
_active_prompt_override: Optional[str] = None


def _get_active_prompt() -> str:
    import agent as scout_agent
    return _active_prompt_override or scout_agent.BASE_PROMPT


# WebSocket: chat (streaming agent)
@app.websocket("/ws/chat")
async def ws_chat(ws: WebSocket):
    await ws.accept()
    if _AUTH_OK and scout_auth and scout_auth.AUTH_ENABLED:
        if scout_auth.require_ws_auth(ws) is None:
            await ws.send_text(json.dumps({"type": "error", "error": "auth required"}))
            await ws.close(code=4401)
            return
    # Agent turns run as tasks so this loop keeps reading: joystick frames and STOP are handled
    # while scout is mid-turn (before, a turn blocked them until it finished).
    send_lock = asyncio.Lock()

    async def send(obj: dict) -> None:
        async with send_lock:
            await ws.send_text(json.dumps(obj))

    async def chat_turn(prompt: str) -> None:
        q: "queue.Queue[dict]" = queue.Queue()
        threading.Thread(target=_run_turn_blocking, args=(prompt, q), daemon=True).start()
        alive = True
        while True:
            ev = await asyncio.to_thread(q.get)
            if ev.get("type") == "__END__":
                break
            if alive:
                try:
                    await send(ev)
                except Exception:
                    alive = False          # browser left; let the turn finish quietly

    drive = _ManualDrive()
    turns: set = set()
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                msg = {"type": "chat", "text": raw}

            mtype = msg.get("type", "chat")

            if mtype == "chat":
                prompt = (msg.get("text") or "").strip()
                if not prompt:
                    continue
                t = asyncio.create_task(chat_turn(prompt))
                turns.add(t)
                t.add_done_callback(turns.discard)

            elif mtype == "control":
                # direct manual drive (bypasses agent): the newest command replaces the last one
                drive.set(float(msg.get("linear", 0)), float(msg.get("angular", 0)),
                          float(msg.get("duration", 0.3)))

            elif mtype == "stop":
                # the owner let go of the stick/keys: end the manual drive now
                await drive.stop()
                await send({"type": "control_ack", "stop": True})

            elif mtype == "estop":
                # the red STOP button / Space: stop now AND hold every agent's motion for 5 s
                await drive.stop()
                held = await asyncio.to_thread(_hold_agents, 5.0, _ws_actor(ws))
                await send({"type": "control_ack", "stop": True, "estop": True, "agents_held_s": held})

            elif mtype == "ping":
                await send({"type": "pong", "t": time.time()})

    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await send({"type": "error", "error": str(e)})
        except Exception:
            pass
    finally:
        drive.close()


# SDK proxy helpers + endpoints (camera, telemetry, control, speak)
def _sdk_get(path: str, **params) -> dict:
    r = requests.get(f"{_resolve_sdk_url()}{path}", params=params, timeout=15)
    r.raise_for_status()
    return r.json()


def _sdk_post(path: str, payload: dict) -> dict:
    r = requests.post(f"{_resolve_sdk_url()}{path}", json=payload, timeout=20)
    r.raise_for_status()
    try:
        return r.json()
    except Exception:
        return {"ok": True}


# Manual-drive (WASD/joystick) turn sign. Observed reversed on this rover, so
# default -1. INDEPENDENT from the agent tools' ROVER_TURN_SIGN because the two
# control paths were observed to behave differently. Override via DASH_TURN_SIGN.
TURN_SIGN = float(os.getenv("DASH_TURN_SIGN", "-1"))


class _ManualDrive:
    """Joystick/WASD driver for one browser connection. The newest command wins and is streamed to
    the SDK at 10 Hz; it expires (dead-man) ~0.45 s after the browser stops repeating it, so a
    released key, a closed tab or a dropped network stops the rover. Before, every frame was
    played out in full, one after another: commands queued up and the rover kept driving for
    seconds after release, with STOP waiting at the back of the line."""

    TICK = 0.1

    def __init__(self):
        self.cmd = (0.0, 0.0)
        self.until = 0.0
        self.task: Optional[asyncio.Task] = None
        self.moving = False

    _lease_t = 0.0

    def set(self, linear: float, angular: float, duration: float) -> None:
        lin = max(-1.0, min(1.0, linear))
        ang = max(-1.0, min(1.0, angular)) * TURN_SIGN
        self.cmd = (lin, ang)
        if (lin or ang) and time.time() - self._lease_t > 0.5:   # the owner takes the wheels:
            self._lease_t = time.time()                          # every agent's drive engine yields
            try:
                from tools._drive_engine import write_lease
                write_lease("owner:joystick")
            except Exception:
                pass
        self.until = time.time() + max(0.1, min(duration, 0.3)) + 0.15   # + network jitter grace
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())

    async def _post(self, lin: float, ang: float) -> None:
        await asyncio.to_thread(_sdk_post, "/control", {"command": {"linear": lin, "angular": ang}})

    async def _run(self) -> None:
        try:
            while time.time() < self.until and self.cmd != (0.0, 0.0):
                await self._post(*self.cmd)
                self.moving = True
                await asyncio.sleep(self.TICK)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"⚠️ manual drive: {e}", flush=True)
        finally:
            if self.moving:
                self.moving = False
                try:
                    await self._post(0.0, 0.0)
                except Exception:
                    pass

    async def stop(self) -> None:
        self.until, self.cmd = 0.0, (0.0, 0.0)
        if self.task and not self.task.done():
            self.task.cancel()
        self.moving = False
        try:
            await self._post(0.0, 0.0)
        except Exception as e:
            print(f"⚠️ stop: {e}", flush=True)

    def close(self) -> None:
        self.until = 0.0
        if self.task and not self.task.done():
            self.task.cancel()
        if self.moving:
            self.moving = False
            asyncio.get_event_loop().create_task(self._post(0.0, 0.0))


def _hold_agents(seconds: float, actor: str) -> float:
    """Owner STOP: hold every agent's motion tools (all personas share the flag file) and clear
    every drive plan: this process's at once, the other personas' through the drive lease."""
    try:
        from tools import _rover_common
        from tools._drive_engine import ENGINE, write_lease
        until = _rover_common.estop(seconds, actor)
        write_lease("owner:stop")
        ENGINE.stop("owner STOP")
        return round(until - time.time(), 1)
    except Exception as e:
        print(f"⚠️ estop: {e}", flush=True)
        return 0.0


def _ws_actor(ws: WebSocket) -> str:
    try:
        if _AUTH_OK and scout_auth and scout_auth.AUTH_ENABLED:
            who = scout_auth.require_ws_auth(ws) or {}
            return str(who.get("name") or who.get("sub") or "dashboard")[:64]
    except Exception:
        pass
    return "dashboard"


async def _sdk_control(linear: float, angular: float, duration: float):
    """Stream a clamped control command to the rover for `duration`s, then stop."""
    linear = max(-1.0, min(1.0, linear))
    angular = max(-1.0, min(1.0, angular)) * TURN_SIGN
    cmd = {"command": {"linear": linear, "angular": angular}}
    end = time.time() + max(0.05, min(duration, 3.0))
    try:
        while time.time() < end:
            await asyncio.to_thread(_sdk_post, "/control", cmd)
            await asyncio.sleep(0.1)
    finally:
        await asyncio.to_thread(
            _sdk_post, "/control", {"command": {"linear": 0, "angular": 0}}
        )


@app.post("/api/chat")
async def api_chat(request: Request):
    """tiny.technology endpoint-device chat (use_device invoke → here). Gated like everything else.

    A FLEET turn: the agent is built with fleet=True → no fleet tools (depth cap = 1, docs/MCP.md),
    fresh agent (no shared conversation with the dashboard chat), one turn, ≤ 90 s.
    """
    _auth_guard_http(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    prompt = str((body or {}).get("prompt") or (body or {}).get("text") or "").strip()[:600]
    if not prompt:
        raise HTTPException(422, "prompt required")

    def _turn() -> str:
        import agent as scout_agent
        import memory as _memory
        with _agent_busy:
            a = scout_agent.build_agent(persona="fleet", fleet=True)
            a.system_prompt = (
                f"{_memory.recall_block(channel='fleet')}\n{scout_agent.live_state_block()}\n"
                f"{scout_agent.spatial_block()}\n{scout_agent.perception_block()}\n{_get_active_prompt()}\n\n"
                "This request was relayed from another of the owner\x27s devices via tiny.technology; "
                "answer it directly and briefly (1-3 sentences)."
            )
            _memory.record("fleet", "owner", prompt)
            reply = str(a(prompt))
            _memory.record("fleet", "scout", reply)
            return reply

    t0 = time.time()
    try:
        reply = await asyncio.wait_for(asyncio.to_thread(_turn), timeout=90)
    except asyncio.TimeoutError:
        return JSONResponse({"ok": False, "error": "agent turn timed out (90 s)"}, status_code=504)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=500)
    return {"ok": True, "result": reply, "reply": reply, "seconds": round(time.time() - t0, 1)}


@app.get("/api/telemetry")
async def api_telemetry(request: Request):
    _auth_guard_http(request)
    try:
        return JSONResponse(await asyncio.to_thread(_sdk_get, "/data"))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/api/frame/{view}")
async def api_frame(view: str, request: Request):
    _auth_guard_http(request)
    """Proxy a single camera frame. view ∈ {front, rear}."""
    if view not in ("front", "rear"):
        raise HTTPException(400, "view must be front or rear")
    try:
        data = await asyncio.to_thread(_sdk_get, f"/v2/{view}")
        return JSONResponse(data)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


# 📷 Live camera stream: WS /ws/cam pushes JPEG frames from the MediaHub (which already drains
# both cameras for the recorder/YOLO), resized for the viewer, plus YOLO boxes and telemetry.
# One shared fetch/encode cache serves every open tab, so viewers add no load on the SDK.
MEDIA_HUB_URL = os.getenv("MEDIA_HUB_URL", "http://media:8090").rstrip("/")


class _CamFeed:
    FRESH = 0.06          # re-fetch a camera from the hub at most every 60 ms

    def __init__(self):
        self._locks = {v: threading.Lock() for v in ("front", "rear")}
        self._st: Dict[str, dict] = {}
        self._sdk_seq = 0

    def _fetch(self, view: str) -> Optional[tuple]:
        """(seq, jpeg bytes, capture ts) — MediaHub first, the SDK as a fallback."""
        try:
            r = requests.get(f"{MEDIA_HUB_URL}/latest/{view}", timeout=1.5)
            if r.status_code == 200:
                d = r.json()
                if d.get("payload"):
                    return d["seq"], base64.b64decode(d["payload"]), float(d.get("ts") or time.time())
        except Exception:
            pass
        try:
            d = _sdk_get(f"/v2/{view}")
            b64 = d.get(f"{view}_frame")
            if b64:
                self._sdk_seq += 1
                return -self._sdk_seq, base64.b64decode(b64), time.time()
        except Exception:
            pass
        return None

    def get(self, view: str, width: int) -> Optional[dict]:
        """Newest frame of `view` at <= width px: {seq, jpeg, still_ms, size}. Thread-safe."""
        import zlib
        with self._locks[view]:
            st = self._st.setdefault(view, {"fetched": 0.0, "seq": None, "crc": None, "changed": time.time(), "enc": {}})
            now = time.time()
            if now - st["fetched"] > self.FRESH:
                st["fetched"] = now
                got = self._fetch(view)
                if got:
                    seq, raw, ts = got
                    if seq != st["seq"]:
                        crc = zlib.crc32(raw)
                        if crc != st["crc"]:          # sensor noise makes every live frame unique;
                            st["changed"] = now       # identical bytes mean the feed is frozen
                        st.update(seq=seq, raw=raw, crc=crc, ts=ts, enc={})
                        try:
                            from PIL import Image
                            import io
                            st["size"] = Image.open(io.BytesIO(raw)).size
                        except Exception:
                            st["size"] = None
            if st["seq"] is None:
                return None
            w = int(width)
            if w not in st["enc"]:
                st["enc"][w] = self._encode(st["raw"], st.get("size"), w)
            return {"seq": st["seq"], "jpeg": st["enc"][w], "size": st.get("size"),
                    "still_ms": int((time.time() - st["changed"]) * 1000)}

    @staticmethod
    def _encode(raw: bytes, size, width: int) -> bytes:
        if not size or size[0] <= width:
            return raw
        try:
            from PIL import Image
            import io
            im = Image.open(io.BytesIO(raw))
            im.draft("RGB", (width, width))
            im = im.convert("RGB")
            h = round(size[1] * width / size[0])
            out = io.BytesIO()
            im.resize((width, h), Image.BILINEAR).save(out, "JPEG", quality=72)
            return out.getvalue()
        except Exception:
            return raw

    def size(self, view: str):
        return (self._st.get(view) or {}).get("size")


_CAM = _CamFeed()


def _hub_latest_json(stream: str) -> Optional[dict]:
    try:
        r = requests.get(f"{MEDIA_HUB_URL}/latest/{stream}", timeout=1.5)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return None


@app.websocket("/ws/cam")
async def ws_cam(ws: WebSocket):
    """Binary frames: [u8 view (0 front, 1 rear)][u32 ms since the picture last changed][JPEG].
    Text frames: {"type": "dets"} YOLO boxes (normalized 0..1) and {"type": "tele"} telemetry.
    The browser sends {"type": "cfg", big, w_big, w_pip, fps, dets} whenever its layout changes."""
    import struct
    await ws.accept()
    if _AUTH_OK and scout_auth and scout_auth.AUTH_ENABLED:
        if scout_auth.require_ws_auth(ws) is None:
            await ws.close(code=4401)
            return
    cfg = {"big": "front", "w_big": 960, "w_pip": 400, "fps": 8, "dets": True, "pip": True}
    stop = asyncio.Event()

    async def reader():
        try:
            while True:
                m = json.loads(await ws.receive_text())
                if m.get("type") == "cfg":
                    if m.get("big") in ("front", "rear"):
                        cfg["big"] = m["big"]
                    for k, lo, hi in (("w_big", 240, 1920), ("w_pip", 160, 960), ("fps", 1, 12)):
                        if isinstance(m.get(k), (int, float)):
                            cfg[k] = int(max(lo, min(hi, m[k])))
                    for k in ("dets", "pip"):
                        if k in m:
                            cfg[k] = bool(m[k])
        except Exception:
            pass
        stop.set()

    rtask = asyncio.create_task(reader())
    sent = {"front": None, "rear": None}
    last_det, last_tele, tick = None, 0.0, 0
    try:
        while not stop.is_set():
            t0 = time.time()
            big = cfg["big"]
            pip = "rear" if big == "front" else "front"
            plan = [(big, cfg["w_big"])]
            if cfg["pip"] and tick % 2 == 0:            # the picture-in-picture runs at half rate
                plan.append((pip, cfg["w_pip"]))
            for view, width in plan:
                fr = await asyncio.to_thread(_CAM.get, view, width)
                if fr and fr["seq"] != sent[view]:
                    sent[view] = fr["seq"]
                    hdr = struct.pack("!BI", 0 if view == "front" else 1, min(fr["still_ms"], 0xFFFFFFFF))
                    await ws.send_bytes(hdr + fr["jpeg"])
            if cfg["dets"] and tick % 2 == 1:
                d = await asyncio.to_thread(_hub_latest_json, "detections")
                p = (d or {}).get("payload") or {}
                if p and p.get("ts") != last_det:
                    last_det = p.get("ts")
                    sz = _CAM.size(p.get("cam") or "front")
                    if sz:
                        W, H = sz
                        await ws.send_text(json.dumps({
                            "type": "dets", "cam": p.get("cam") or "front",
                            "age_ms": int((time.time() - float(p.get("ts") or 0)) * 1000),
                            "dets": [{"cls": x.get("cls"), "conf": x.get("conf"),
                                      "box": [round(x["xyxy"][0] / W, 4), round(x["xyxy"][1] / H, 4),
                                              round(x["xyxy"][2] / W, 4), round(x["xyxy"][3] / H, 4)]}
                                     for x in (p.get("dets") or []) if len(x.get("xyxy") or []) == 4],
                        }))
            if time.time() - last_tele > 0.5:
                last_tele = time.time()
                d = await asyncio.to_thread(_hub_latest_json, "data")
                p = (d or {}).get("payload")
                if isinstance(p, dict):
                    tele = {k: v for k, v in p.items() if not isinstance(v, list)}
                    # measured wheel speed (latest burst sample [fl, fr, rl, rr, ts]): is the rover moving?
                    rp = [r for r in (p.get("rpms") or []) if isinstance(r, list) and len(r) >= 4]
                    tele["rpm_max"] = max((abs(float(x)) for r in rp[-3:] for x in r[:4]), default=0.0)
                    try:
                        from tools import _rover_common
                        tele["estop_s"] = round(_rover_common.estop_remaining(), 1)
                    except Exception:
                        pass
                    await ws.send_text(json.dumps({"type": "tele", "data": tele}))
            tick += 1
            await asyncio.sleep(max(0.0, 1.0 / cfg["fps"] - (time.time() - t0)))
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception as e:
        print(f"⚠️ /ws/cam: {e}", flush=True)
    finally:
        rtask.cancel()
        try:
            await ws.close()
        except Exception:
            pass


@app.get("/api/screenshot")
async def api_screenshot(request: Request, views: str = "front,rear,map"):
    _auth_guard_http(request)
    try:
        return JSONResponse(
            await asyncio.to_thread(lambda: _sdk_get("/screenshot", view_types=views))
        )
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.post("/api/control")
async def api_control(request: Request):
    _auth_guard_http(request)
    body = await request.json()
    await _sdk_control(
        float(body.get("linear", 0)),
        float(body.get("angular", 0)),
        float(body.get("duration", 0.5)),
    )
    return {"ok": True}


@app.post("/api/lamp")
async def api_lamp(request: Request):
    _auth_guard_http(request)
    body = await request.json()
    on = bool(body.get("on", True))
    # SDK control accepts a lamp field in command on many firmwares
    await asyncio.to_thread(_sdk_post, "/control", {"command": {"lamp": 1 if on else 0}})
    return {"ok": True, "lamp": on}


@app.post("/api/speak")
async def api_speak(request: Request):
    _auth_guard_http(request)
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "text required")
    try:
        await asyncio.to_thread(_sdk_post, "/speak", {"text": text})
        return {"ok": True}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


# Config API — system prompt, model id, env credentials (live retune)
_SENSITIVE = ("TOKEN", "KEY", "SECRET", "PASSWORD", "CREDENTIAL")


def _mask(k: str, v: str) -> str:
    if any(s in k.upper() for s in _SENSITIVE) and v:
        return v[:4] + "…" + v[-2:] if len(v) > 8 else "••••"
    return v


@app.get("/api/config")
async def api_config(request: Request):
    _auth_guard_http(request)
    import agent as scout_agent
    import model_provider
    env = dotenv_values(ENV_FILE) if ENV_FILE.exists() else {}
    masked = {k: _mask(k, v or "") for k, v in env.items()}
    return {
        "system_prompt": _active_prompt_override or scout_agent.BASE_PROMPT,
        "is_default_prompt": _active_prompt_override is None,
        "model_provider": model_provider.provider(),
        "model_id": model_provider.model_id(),
        "reasoning_effort": os.getenv("OPENAI_REASONING_EFFORT", ""),
        "voice_provider": os.getenv("VOICE_PROVIDER", "openai"),
        "voice_name": os.getenv("VOICE_NAME", ""),
        "voice_model": os.getenv("VOICE_MODEL", ""),
        "env": masked,
        "rover_sdk_url": _resolve_sdk_url(),
    }


@app.post("/api/config")
async def api_config_update(request: Request):
    """Update system prompt / model / env vars. Rebuilds the agent."""
    global _active_prompt_override
    _auth_guard_http(request)
    body = await request.json()

    if "system_prompt" in body:
        sp = body["system_prompt"]
        _active_prompt_override = sp if sp and sp.strip() else None

    if body.get("reset_prompt"):
        _active_prompt_override = None

    if body.get("model_id"):
        # The model field drives whichever provider is active (STRANDS_MODEL_ID or OPENAI_MODEL_ID).
        import model_provider
        key = model_provider.model_id_env()
        os.environ[key] = body["model_id"]
        if ENV_FILE.exists():
            set_key(str(ENV_FILE), key, body["model_id"])

    # env var updates (only persist non-empty, non-masked values)
    for k, v in (body.get("env") or {}).items():
        if v is None or v == "" or "…" in str(v) or "••" in str(v):
            continue  # skip masked/empty — user didn't change it
        os.environ[k] = str(v)
        if ENV_FILE.exists():
            set_key(str(ENV_FILE), k, str(v))

    # rover SDK url / port — lets you point the dashboard at an SDK on any port
    # (e.g. 8003) or host without a restart. Accepts a full URL or a bare port.
    if body.get("rover_sdk_url"):
        val = str(body["rover_sdk_url"]).strip()
        if val.isdigit():
            val = f"http://localhost:{val}"
        val = val.rstrip("/")
        os.environ["ROVER_SDK_URL"] = val
        if ENV_FILE.exists():
            set_key(str(ENV_FILE), "ROVER_SDK_URL", val)

    if body.get("voice_provider"):
        os.environ["VOICE_PROVIDER"] = body["voice_provider"]
        if ENV_FILE.exists():
            set_key(str(ENV_FILE), "VOICE_PROVIDER", body["voice_provider"])
    if body.get("voice_name"):
        os.environ["VOICE_NAME"] = body["voice_name"]
        if ENV_FILE.exists():
            set_key(str(ENV_FILE), "VOICE_NAME", body["voice_name"])

    # optional settings where an empty value means "use the default" (remove the override)
    for field, key in (("reasoning_effort", "OPENAI_REASONING_EFFORT"), ("voice_model", "VOICE_MODEL")):
        if field in body:
            val = str(body.get(field) or "").strip()
            if val:
                os.environ[key] = val
                if ENV_FILE.exists():
                    set_key(str(ENV_FILE), key, val)
            else:
                os.environ.pop(key, None)
                if ENV_FILE.exists() and key in (dotenv_values(ENV_FILE) or {}):
                    unset_key(str(ENV_FILE), key)

    reset_agent()  # next turn rebuilds with new config
    return {"ok": True}


# Model list for the ⚙️ Agent tab — read live from the provider so it only offers real models.
_MODELS_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}
_DATED = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def _openai_models() -> Dict[str, list]:
    key = os.getenv("OPENAI_API_KEY", "")
    if not key:
        return {"text": [], "voice": []}
    r = requests.get("https://api.openai.com/v1/models", headers={"Authorization": f"Bearer {key}"}, timeout=8)
    r.raise_for_status()
    ids = [m.get("id", "") for m in r.json().get("data", [])]
    skip = ("audio", "tts", "transcribe", "image", "search", "embedding", "moderation", "realtime",
            "codex", "healthcare", "instruct", "dall-e", "whisper", "babbage", "davinci", "sora")
    text = [i for i in ids if (i.startswith("gpt-") or re.match(r"^o\d", i))
            and not _DATED.search(i) and not any(x in i for x in skip)]
    voice = [i for i in ids if "realtime" in i and not _DATED.search(i)
             and not any(x in i for x in ("preview", "whisper", "translate", "transcribe"))]

    def ver(i: str):   # newest family first: gpt-6.2-sol > gpt-6.1-* > gpt-5.5 > … > o3
        m = re.match(r"^(?:gpt-|o)(\d+)(?:\.(\d+))?", i)
        return (-(int(m.group(1)) if i.startswith("gpt-") else 0), -int(m.group(2) or 0), i) if m else (1, 0, i)
    def vver(i: str):  # gpt-realtime-2.1 > gpt-realtime-2.1-mini > gpt-realtime-2 > gpt-realtime-1.5 > gpt-realtime
        m = re.search(r"realtime-(\d+(?:\.\d+)?)", i)
        return (-(float(m.group(1)) if m else 1.0), "mini" in i, i)
    return {"text": sorted(set(text), key=ver), "voice": sorted(set(voice), key=vver)}


@app.get("/api/models")
async def api_models(request: Request):
    _auth_guard_http(request)
    import model_provider
    prov = model_provider.provider()
    data = _MODELS_CACHE["data"] if time.time() - _MODELS_CACHE["at"] < 600 else None
    err = None
    if data is None:
        try:
            data = await asyncio.to_thread(_openai_models) if prov == "openai" or os.getenv("OPENAI_API_KEY") else {"text": [], "voice": []}
            _MODELS_CACHE.update(at=time.time(), data=data)
        except Exception as e:
            data, err = {"text": [], "voice": []}, f"could not list models: {e}"[:200]
    text = data["text"] if prov == "openai" else []
    return {"provider": prov, "current": model_provider.model_id(), "text_models": text,
            "voice_models": data["voice"], "voice_current": os.getenv("VOICE_MODEL", ""),
            "reasoning_effort": os.getenv("OPENAI_REASONING_EFFORT", ""), "error": err}


# Device tokens (⚙️ Access) — mint / list / revoke. Only a passkey session may do this, so a
# leaked device token can't mint more tokens or revoke the owner's other devices.
def _passkey_guard(request: Request) -> Dict[str, Any]:
    if not _AUTH_OK or not scout_auth:
        raise HTTPException(503, "auth unavailable")
    claims = scout_auth.require_auth(request)
    if not scout_auth.is_passkey_session(claims):
        raise HTTPException(403, "sign in with a passkey to manage device tokens")
    return claims


@app.get("/api/auth/tokens")
async def api_tokens(request: Request):
    _auth_guard_http(request)
    claims = scout_auth.require_auth(request) if (_AUTH_OK and scout_auth) else {}
    can = bool(_AUTH_OK and scout_auth and scout_auth.is_passkey_session(claims))
    return {"can_manage": can, "tokens": scout_auth.list_service_tokens() if can else []}


@app.post("/api/auth/tokens")
async def api_tokens_mint(request: Request):
    claims = _passkey_guard(request)
    body = await request.json()
    return scout_auth.mint_service_token(body.get("name", ""), float(body.get("days") or 365),
                                         created_by=claims.get("name") or claims.get("sub") or "")


@app.post("/api/auth/tokens/revoke")
async def api_tokens_revoke(request: Request):
    _passkey_guard(request)
    body = await request.json()
    return scout_auth.revoke_service_token(str(body.get("jti", "")))


@app.get("/api/health")
async def api_health():
    sdk_ok = False
    try:
        await asyncio.to_thread(_sdk_get, "/data")
        sdk_ok = True
    except Exception:
        pass
    return {"ok": True, "sdk": sdk_ok, "sdk_url": _resolve_sdk_url()}


# 🎭 Personas — who is running (voice / thinker / telegram containers via the
# host-side supervisor over a unix socket; thinker_drive / recording via the
# shared flag file). All under /api/* → sealed by the auth middleware.
import personas as _personas  # noqa: E402


def _actor(request: Request) -> str:
    try:
        who = scout_auth.require_auth(request) if (_AUTH_OK and scout_auth and scout_auth.AUTH_ENABLED) else {}
        return str((who or {}).get("sub") or (who or {}).get("name") or "dashboard")[:64]
    except Exception:
        return "dashboard"


@app.get("/api/personas")
async def api_personas(request: Request):
    _auth_guard_http(request)
    return await asyncio.to_thread(_personas.snapshot, _actor(request))


@app.post("/api/personas/{name}")
async def api_personas_toggle(name: str, request: Request):
    """Body: {"action": "start"|"stop"|"on"|"off"}. Container personas answer
    starting/stopping immediately — poll GET /api/personas for the settled state."""
    _auth_guard_http(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        return await asyncio.to_thread(_personas.toggle, name, body.get("action"), _actor(request))
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except _personas.SupervisorError as e:
        raise HTTPException(503, f"supervisor: {e}")


@app.get("/api/personas/{name}/logs")
async def api_personas_logs(name: str, request: Request, n: int = 20):
    _auth_guard_http(request)
    if name not in _personas.CONTAINER_PERSONAS:
        raise HTTPException(404, f"no logs for {name!r}")
    try:
        return await asyncio.to_thread(_personas.logs, name, n, _actor(request))
    except _personas.SupervisorError as e:
        raise HTTPException(503, f"supervisor: {e}")


# Voice: browser mic ↔ bidi model (PCM16 over WS). Pragmatic streaming bridge.
@app.websocket("/ws/voice")
async def ws_voice(ws: WebSocket):
    await ws.accept()
    if _AUTH_OK and scout_auth and scout_auth.AUTH_ENABLED:
        if scout_auth.require_ws_auth(ws) is None:
            await ws.send_text(json.dumps({"type": "error", "error": "auth required"}))
            await ws.close(code=4401)
            return
    loop = asyncio.get_event_loop()
    in_q: "asyncio.Queue[bytes]" = asyncio.Queue()
    # asyncio.Event, NOT threading.Event: `await threading.Event().wait()` blocks the
    # event loop forever (wait() is synchronous) and freezes the whole dashboard.
    stop_evt = asyncio.Event()

    try:
        from voice_agent import build_voice_agent
        from tools import _bidi_compat as bidi   # strands.bidi / strands.experimental.bidi, one surface
    except Exception as e:
        await ws.send_text(json.dumps({"type": "error", "error": f"voice deps: {e}"}))
        await ws.close()
        return

    provider = os.getenv("VOICE_PROVIDER", "openai")
    voice = os.getenv("VOICE_NAME") or None

    # Browser-backed audio IO adapters
    class _BrowserInput:
        async def start(self, agent):
            from voice_agent import _audio_cfg
            self._cfg = _audio_cfg(agent.model, "input")
        async def stop(self):
            pass
        async def __call__(self):
            # 1.57: AudioDelta(format, source={"bytes"}); the browser already records at the
            # model's input rate (voice_meta tells it) and the model config owns rate/channels.
            data = await in_q.get()
            return bidi.AudioDelta(format=self._cfg.get("format", "pcm"), source={"bytes": data})

    class _BrowserOutput:
        async def start(self, agent):
            # voice_meta doubles as "session ready": the browser holds its mic until it arrives,
            # then resamples to in_rate (OpenAI Realtime wants 24 kHz, Nova/Gemini 16 kHz).
            from voice_agent import _audio_cfg
            self._rate = _audio_cfg(agent.model, "output")["sample_rate"]
            in_rate = _audio_cfg(agent.model, "input")["sample_rate"]
            await ws.send_text(json.dumps({"type": "voice_meta", "rate": self._rate,
                                           "in_rate": in_rate, "provider": provider}))
        async def stop(self):
            pass
        async def __call__(self, event):
            kind = bidi.event_type(event)
            if kind == bidi.EVENTS.AUDIO_DELTA:        # "audio" = base64 PCM16 at the output rate
                await ws.send_text(json.dumps({
                    "type": "audio", "data": event["audio"],
                }))
            elif kind == bidi.EVENTS.BARGE_IN:         # user spoke over the model: flush playback
                await ws.send_text(json.dumps({"type": "barge_in"}))
            elif kind == bidi.EVENTS.RESPONSE_START:   # a new reply: the browser plays again
                await ws.send_text(json.dumps({"type": "response_start"}))
            elif kind == bidi.EVENTS.TRANSCRIPT_DELTA or kind == bidi.EVENTS.TRANSCRIPT_BLOCK or (
                    kind == bidi.EVENTS.TRANSCRIPT_STOP and event.get("transcript")):
                # 1.59 puts the final text on the block event, not on the stop event; the
                # browser closes the bubble on the first "final", so only one event sends it
                final = kind != bidi.EVENTS.TRANSCRIPT_DELTA
                await ws.send_text(json.dumps({
                    "type": "transcript", "role": event.get("role", "user"),
                    "id": event.get("content_id", ""), "final": final,
                    "text": event.get("transcript" if final else "delta", "") or "",
                }))
            elif isinstance(event, dict) and event.get("type") == "tool_use_stream":
                tu = event.get("current_tool_use") or {}
                if tu.get("name"):
                    await ws.send_text(json.dumps({"type": "tool", "status": "start",
                                                   "name": tu["name"], "id": tu.get("toolUseId", "")}))

    agent, _ = build_voice_agent(provider, voice, audio="laptop")
    bin_, bout = _BrowserInput(), _BrowserOutput()
    from voice_agent import _SharedMemory
    shared = _SharedMemory("cockpit-voice")    # one Scout: records here, hears the other channels

    async def _reader():
        """Read PCM16 from browser → in_q."""
        while not stop_evt.is_set():
            try:
                raw = await ws.receive()
            except WebSocketDisconnect:
                break
            if "bytes" in raw and raw["bytes"] is not None:
                await in_q.put(raw["bytes"])
            elif "text" in raw and raw["text"]:
                try:
                    m = json.loads(raw["text"])
                    if m.get("type") == "stop":
                        break
                except Exception:
                    pass
        stop_evt.set()

    reader_task = asyncio.create_task(_reader())
    try:
        runner = asyncio.create_task(
            agent.run(inputs=[bin_], outputs=[bout, shared])
        )
        stopper = asyncio.create_task(stop_evt.wait())
        # Whichever ends first: the browser hangs up, or the session dies (bad key, model
        # refused, network). Before, a dead session left the browser "listening" forever.
        await asyncio.wait({runner, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if runner.done() and not runner.cancelled() and runner.exception() is not None:
            await ws.send_text(json.dumps({"type": "error", "error": f"voice session ended: {runner.exception()}"}))
        runner.cancel()
        stopper.cancel()
    except Exception as e:
        try:
            await ws.send_text(json.dumps({"type": "error", "error": str(e)}))
        except Exception:
            pass
    finally:
        reader_task.cancel()
        try:
            await ws.close()
        except Exception:
            pass


# Static dashboard
if DOCS.exists():
    app.mount("/css", StaticFiles(directory=str(DOCS / "css")), name="css")
    app.mount("/js", StaticFiles(directory=str(DOCS / "js")), name="js")


@app.get("/replay")
async def replay_page():
    pg = DOCS / "replay.html"
    if pg.exists():
        return FileResponse(str(pg))
    return JSONResponse({"error": "docs/replay.html not found"}, status_code=404)


@app.get("/ca")
async def ca_cert():
    """Serve the mkcert root CA so iOS/Android can trust scout's HTTPS.
    Returns 404 in self-signed mode (nothing to install — just click through)."""
    try:
        import tls as scout_tls
        ca = scout_tls.mkcert_ca_path()
        if not ca:
            return JSONResponse(
                {"error": "no mkcert CA (self-signed mode). Accept the browser warning instead, "
                          "or run mkcert + DASH_TLS_MKCERT=auto."},
                status_code=404,
            )
        # iOS wants the profile downloaded; .crt/.pem with the right mime triggers install
        return FileResponse(
            ca,
            media_type="application/x-x509-ca-cert",
            filename="scout-rootCA.crt",
        )
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/trust")
async def trust_page(request: Request):
    """On-device CA-trust helper: QR to /ca + iOS/Android step-by-step."""
    try:
        import tls as scout_tls, field_setup, base64 as _b64
        ca = scout_tls.mkcert_ca_path()
        host = request.headers.get("host", "localhost")
        scheme = "https" if request.url.scheme == "https" else "http"
        ca_url = f"{scheme}://{host}/ca"
        out_dir = Path(os.getenv("DASH_TLS_DIR", "./.scout_tls")).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        png = out_dir / "ca_qr.png"
        field_setup.png_qr(ca_url, png)
        qr_b64 = _b64.b64encode(png.read_bytes()).decode()
        selfsigned = ca is None
        note = (
            "<p class='warn'>This rover is in <b>self-signed</b> mode — there's no CA to "
            "install. Just tap <b>Advanced → Proceed</b> on the browser warning when you open "
            "the dashboard. To remove warnings entirely, run mkcert on the rover host "
            "(<code>make mkcert-install</code>).</p>"
            if selfsigned else ""
        )
        html = _TRUST_HTML.format(
            qr_b64=qr_b64, ca_url=ca_url,
            mode=("self-signed (no CA)" if selfsigned else "mkcert trusted CA"),
            selfsigned_note=note, wordmark=field_setup.wordmark_svg(),
        )
        return HTMLResponse(html)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/field-card")
async def field_card(request: Request):
    """Printable QR field-setup card (public — it's just the access URL).
    Regenerated on each request so it always reflects the live host/port.

    URL precedence: SCOUT_PUBLIC_URL env → the actual request Host (so visiting
    via nip.io / a domain shows that exact origin) → field_setup.default_url()."""
    try:
        import field_setup
        out_dir = Path(os.getenv("DASH_TLS_DIR", "./.scout_tls"))
        url = os.getenv("SCOUT_PUBLIC_URL", "").strip()
        if not url:
            host = request.headers.get("host", "").strip()
            if host:
                scheme = "https" if os.getenv("DASH_TLS", "true").strip().lower() in ("1", "true", "yes", "on") else "http"
                url = f"{scheme}://{host}"
        if not url:
            url = field_setup.default_url()
        # Only surface the one-time bootstrap token while setup is still pending
        # (no admin passkey enrolled yet). Once bootstrapped, never leak it on the
        # public field card — it's no longer needed and shouldn't be exposed.
        bootstrap = ""
        try:
            import auth as _auth
            if not _auth.has_credentials():
                bootstrap = os.getenv("SCOUT_AUTH_BOOTSTRAP_TOKEN", "")
        except Exception:
            # if auth state can't be read, fail closed: don't print the token
            bootstrap = ""
        trusted = os.getenv("DASH_TLS_MKCERT", "auto").lower() not in ("0", "false", "no", "off")
        res = field_setup.build(url, out_dir.resolve(), bootstrap=bootstrap, trusted=trusted)
        return FileResponse(res["html"], media_type="text/html")
    except Exception as e:
        return JSONResponse({"error": f"field card unavailable: {e}"}, status_code=500)


@app.get("/")
async def index():
    idx = DOCS / "index.html"
    if idx.exists():
        return FileResponse(str(idx))
    return JSONResponse({"error": "docs/index.html not found"}, status_code=404)


if __name__ == "__main__":
    import uvicorn

    # 🔒 TLS for WebAuthn over LAN/IP. Passkeys require a secure context (HTTPS
    # or http://localhost); plain http://<ip>:<port> blocks the ceremony. When
    # DASH_TLS=true we serve HTTPS with an auto self-signed cert (or a supplied
    # DASH_TLS_CERT/KEY). See tls.py.
    ssl_kwargs = {}
    scheme = "http"
    try:
        import tls as scout_tls
        cert_key = scout_tls.ensure_cert()
        if cert_key:
            ssl_kwargs = {"ssl_certfile": cert_key[0], "ssl_keyfile": cert_key[1]}
            scheme = "https"
    except Exception as _e:
        print(f"⚠️  TLS setup skipped: {_e}", flush=True)

    if scheme == "https":
        try:
            trusted = scout_tls.mkcert_ca_path() is not None
            for u in scout_tls.access_urls(DASH_PORT):
                print(f"🛞 scout dashboard → {u}  (SDK: {ROVER_SDK_URL})")
            if trusted:
                print("   ↑ mkcert cert: NO warning on machines that trust the scout CA.")
                print(f"   ↑ phones (iOS/Android): open https://<host>:{DASH_PORT}/trust to install the CA.")
            else:
                print("   ↑ self-signed cert: accept the one-time browser warning (Advanced → Proceed).")
                print(f"   ↑ phones: open https://<host>:{DASH_PORT}/trust for CA-trust help.")
            print("   ↑ passkeys/WebAuthn require this HTTPS origin to work over LAN/IP.")
            print(f"   🎫 field card: https://<host>:{DASH_PORT}/field-card")
        except Exception:
            print(f"🛞 scout dashboard → https://localhost:{DASH_PORT}  (SDK: {ROVER_SDK_URL})")
    else:
        print(f"🛞 scout dashboard → http://localhost:{DASH_PORT}  (SDK: {ROVER_SDK_URL})")
        print("   ↑ HTTP: passkeys only work on localhost. For LAN/IP access set DASH_TLS=true.")

    # 📡 Advertise scout.local on the LAN so phones/laptops resolve a hostname
    # (WebAuthn rpId needs a name, not a raw IP). Best-effort.
    try:
        import scout_mdns
        scout_mdns.start()
    except Exception as _e:
        print(f"⚠️  mDNS skipped: {_e}", flush=True)

    uvicorn.run(app, host=DASH_HOST, port=DASH_PORT, log_level="info", **ssl_kwargs)

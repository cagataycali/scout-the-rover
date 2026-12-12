"""📱 SMS channel for the dashboard — Hologram webhook + poller + agent replies.

    import phone_channel
    phone_channel.mount(app, busy_lock=_agent_busy, auth_guard=_auth_guard_http)

Routes
    POST /hooks/hologram/{secret}   Hologram Alert webhook target (public; the
                                    path secret is HOLOGRAM_WEBHOOK_SECRET).
                                    Lives outside /api/ so a dashboard login
                                    wall doesn't block Hologram.
    GET  /api/phone/status          SIM/modem snapshot + channel config
    GET  /api/phone/messages        SMS log (?limit=&peer=&after=)
    POST /api/phone/send            {to, text}  → SMS from the rover's number
    POST /api/phone/device          {text}      → SMS to the rover's modem
    POST /api/phone/poll            pull /csr/data now

Inbound flow: webhook or poller → hologram.ingest (dedupe) → queue → worker:
resolve the sender from the usage log → trusted (HOLOGRAM_ALLOWED_NUMBERS) →
full rover agent; otherwise chat-only (HOLOGRAM_PUBLIC_MODE=chat) or nothing
(=ignore) → final text is texted back.
"""
from __future__ import annotations

import hmac
import json
import os
import queue
import re
import threading
import time
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from tools import hologram

TurnFn = Callable[[str, Dict[str, Any], bool], str]

_q: "queue.Queue[Dict[str, Any]]" = queue.Queue()
_worker: Optional[threading.Thread] = None
_poller: Optional[threading.Thread] = None
_stop = threading.Event()
_turn_fn: Optional[TurnFn] = None
_busy_lock: Optional[threading.Lock] = None
_status_cache: Dict[str, Any] = {"t": 0.0, "data": None}


# ── agent turn ─────────────────────────────────────────────────────────
def _plain(text: str) -> str:
    """SMS is plain text — strip the markdown a model tends to emit."""
    t = re.sub(r"```.*?```", "", text or "", flags=re.S)
    t = re.sub(r"[*_`#>]+", "", t)
    t = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", t)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{2,}", "\n", t)).strip()


def _sms_block(peer: str, trusted: bool) -> str:
    who = peer or "an unknown number"
    trust = ("They are on the operator allowlist: you may use every tool, including "
             "driving (same safety rules)." if trusted else
             "They are NOT on the operator allowlist.")
    return f"""
## Channel: SMS — you are texting from your own phone number ({hologram.own_number()})
The sender is {who}. {trust}
Your FINAL ANSWER is sent back to them as one SMS automatically:
  • plain text, no markdown, at most 300 characters, 1-2 sentences
  • SMS can't carry photos: describe what you see in words
  • don't call phone(send_sms) to answer this sender, just answer

## Recent texts with {who}
{hologram.thread_block(peer) if peer else '(sender unknown)'}
"""


_PUBLIC_PROMPT = """You are scout, a small friendly sidewalk robot (a FrodoBots Earth Rover
Mini+). Someone who is not your operator texted your phone number. Chat
kindly and briefly. You can't drive, look around, or share your location or
anything about your operator for them. Plain text, at most 240 characters."""


def default_turn(prompt: str, evt: Dict[str, Any], trusted: bool) -> str:
    """Run one agent turn for an inbound SMS and return the reply text."""
    import agent as scout_agent  # deferred: heavy imports
    peer = evt.get("from_number") or ""
    if not trusted:
        from strands import Agent
        kwargs: Dict[str, Any] = {}
        try:
            from model_provider import build_model  # Thor build: provider-aware model
            kwargs["model"] = build_model()
        except ImportError:
            pass
        a = Agent(tools=[], system_prompt=_PUBLIC_PROMPT + _sms_block(peer, False),
                  callback_handler=None, **kwargs)
        return str(a(prompt))

    try:
        import memory as _memory
        recall = _memory.recall_block()
    except Exception:
        _memory, recall = None, ""
    try:
        a = scout_agent.build_agent(persona="sms")
    except TypeError:                       # older agent.py without personas
        a = scout_agent.build_agent()
    base = getattr(scout_agent, "BASE_PROMPT", "")
    a.system_prompt = f"{recall}\n{scout_agent.live_state_block()}\n{base}\n{_sms_block(peer, True)}"
    rec = getattr(scout_agent, "_auto_recorder", None)
    lock = _busy_lock or threading.Lock()
    with lock:                              # one rover-driving turn at a time
        if rec:
            rec.begin_turn(prompt)
        result = None
        try:
            turn_input = scout_agent.build_turn_input(prompt) if hasattr(scout_agent, "build_turn_input") else prompt
            result = a(turn_input)
        finally:
            if rec:
                rec.end_turn()
            if _memory is not None:
                try:
                    _memory.record_turn(prompt, result)
                except Exception:
                    pass
    return str(result or "")


def _announce(evt: Dict[str, Any]) -> None:
    """Show the text in the dashboard activity feed (+ voice persona), like Telegram does."""
    try:
        from tools.voice_bridge import push
        push("sms", f"{evt.get('from_number') or 'unknown number'}: {evt.get('body', '')}", importance=1)
    except Exception:
        pass


def _handle(evt: Dict[str, Any], *, first: bool = True) -> None:
    row = evt.get("row_id")
    peer = hologram.resolve_sender(evt, waits=(0, 5, 15) if first else (0,))
    if first:
        _announce(evt)
    if not peer:
        # Usage record not there yet (modem offline → SMS not delivered). The
        # worker re-checks every minute for 30 min before giving up.
        hologram.mark(row, "awaiting_sender", "sender's number not in Hologram's SMS log yet")
        return
    if peer == hologram.own_number():
        hologram.mark(row, "ignored", "from our own number")
        return
    if peer in hologram.ignored_numbers():
        hologram.mark(row, "ignored", f"{peer} is a Hologram system number (API/dashboard test)")
        return
    trusted = hologram.is_trusted(peer)
    mode = (os.getenv("HOLOGRAM_PUBLIC_MODE") or "chat").strip().lower()
    if not trusted and mode == "ignore":
        hologram.mark(row, "ignored", "sender not on HOLOGRAM_ALLOWED_NUMBERS (public mode: ignore)")
        return
    prompt = f"SMS from {peer or 'an unknown number'}: {evt.get('body', '')}"
    try:
        reply = _plain((_turn_fn or default_turn)(prompt, evt, trusted))
    except Exception as e:
        hologram.mark(row, "error", f"agent: {type(e).__name__}: {e}")
        print(f"📱 sms turn failed: {e}", flush=True)
        return
    if not reply:
        hologram.mark(row, "received", "agent gave no reply")
        return
    r = hologram.send_sms(peer, reply, source="sms-reply")
    hologram.mark(row, "replied" if r["ok"] else "error", "" if r["ok"] else f"reply failed: {r.get('error')}")


def _sweep_awaiting() -> None:
    for evt in hologram.awaiting_sender():
        if evt["expired"]:
            hologram.mark(evt["row_id"], "received", "sender's number never showed up in Hologram's SMS log")
            continue
        if hologram.resolve_sender(evt, waits=(0,)):
            _handle(evt, first=False)


def _work() -> None:
    last_sweep = 0.0
    while not _stop.is_set():
        try:
            evt = _q.get(timeout=1)
        except queue.Empty:
            if time.time() - last_sweep > 60 and hologram.configured():
                last_sweep = time.time()
                try:
                    _sweep_awaiting()
                except Exception as e:
                    print(f"📱 sms sweep error: {e}", flush=True)
            continue
        try:
            _handle(evt)
        except Exception as e:
            print(f"📱 sms worker error: {e}", flush=True)


def _ensure_worker() -> None:
    global _worker
    if _worker is None or not _worker.is_alive():
        _worker = threading.Thread(target=_work, name="sms-worker", daemon=True)
        _worker.start()


def enqueue(evt: Dict[str, Any]) -> None:
    _ensure_worker()
    _q.put(evt)


def start_poller() -> bool:
    global _poller
    if _poller is not None and _poller.is_alive():
        return True
    if not hologram.configured():
        return False
    _ensure_worker()
    _poller = threading.Thread(target=hologram.poll_loop, args=(enqueue, _stop),
                               name="hologram-poll", daemon=True)
    _poller.start()
    return True


# ── FastAPI wiring ─────────────────────────────────────────────────────
async def _read_payload(request: Request) -> Any:
    raw = (await request.body())[:65536]
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        pass
    if "x-www-form-urlencoded" in (request.headers.get("content-type") or ""):
        form = {k: v[0] for k, v in parse_qs(text).items()}
        if form:
            return form
    return {"decdata": text}          # a bare `<<decdata>>` template: just the text


_doorbell_lock = threading.Lock()


def _doorbell() -> None:
    """A webhook without tags/time (e.g. Hologram's `<<decdata>>` template) only tells us
    *something* happened. Pull the authoritative event (tags, received time) from
    /csr/data now; retry once in case the log lags the alert."""
    if not _doorbell_lock.acquire(blocking=False):
        return                         # a pull is already running; it will see this event
    try:
        for wait in (0, 4):
            if wait:
                time.sleep(wait)
            try:
                if hologram.poll_once(enqueue).get("new"):
                    return
            except Exception as e:
                print(f"📱 doorbell poll failed: {e}", flush=True)
                return
    finally:
        _doorbell_lock.release()


def _ring_doorbell() -> None:
    threading.Thread(target=_doorbell, name="hologram-doorbell", daemon=True).start()


def mount(app: FastAPI, *, turn_fn: Optional[TurnFn] = None,
          busy_lock: Optional[threading.Lock] = None,
          auth_guard: Optional[Callable[[Request], Any]] = None,
          poll: Optional[bool] = None) -> None:
    """Add the SMS routes to `app` and start the inbound poller.
    poll=None → on when HOLOGRAM_API_KEY is set and HOLOGRAM_POLL_SECONDS > 0."""
    global _turn_fn, _busy_lock
    _turn_fn, _busy_lock = turn_fn, busy_lock
    import asyncio

    def guard(request: Request) -> None:
        if auth_guard is not None:
            auth_guard(request)

    @app.post("/hooks/hologram/{secret}")
    async def hologram_webhook(secret: str, request: Request):
        """Hologram Alert webhook (tag _SMS_DT_): an inbound text → dedupe → agent → SMS reply. Public; the path secret is HOLOGRAM_WEBHOOK_SECRET (404 otherwise)."""
        expected = (os.getenv("HOLOGRAM_WEBHOOK_SECRET") or "").strip()
        if not expected or not hmac.compare_digest(secret.encode(), expected.encode()):
            raise HTTPException(404, "not found")
        payload = await _read_payload(request)
        # Keep the last raw body (+ headers Hologram sets) so its exact shape can be inspected:
        # GET /api/phone/status → last_webhook. Tells us whether an Alert carries the sender.
        try:
            hdrs = {k: v for k, v in request.headers.items() if k.lower() in ("content-type", "user-agent")}
            await asyncio.to_thread(hologram._kv_set, "last_webhook", json.dumps(
                {"at": int(time.time()), "headers": hdrs, "body": payload})[:8000])
        except Exception:
            pass
        items = payload if isinstance(payload, list) else [payload]
        results = []
        for item in items[:20]:
            evt = hologram.normalize_event(item)
            if not evt:
                continue
            if not evt["tags"]:
                # No tags → can't tell an inbound SMS from a delivery receipt or a
                # TCP message. Treat the call as a doorbell and read the event log.
                _ring_doorbell()
                results.append({"key": evt["key"], "new": False, "dispatched": False, "reason": "doorbell: pulling event log"})
                continue
            r = await asyncio.to_thread(hologram.ingest, evt, source="webhook", on_sms=enqueue)
            results.append({"key": evt["key"], **{k: r[k] for k in ("new", "dispatched", "reason")}})
        return {"ok": True, "events": results}

    @app.get("/api/phone/status")
    async def phone_status(request: Request):
        """SIM / modem snapshot (state, carrier, online, cell-tower location, data used) + SMS channel config and the webhook URL."""
        guard(request)
        poll_s = int(os.getenv("HOLOGRAM_POLL_SECONDS", "30") or 0)
        secret = (os.getenv("HOLOGRAM_WEBHOOK_SECRET") or "").strip()
        base = (os.getenv("SCOUT_PUBLIC_URL") or str(request.base_url)).rstrip("/")
        out: Dict[str, Any] = {
            "configured": hologram.configured(),
            "number": hologram.own_number(),
            "allowed_numbers": sorted(hologram.allowed_numbers()),
            "public_mode": (os.getenv("HOLOGRAM_PUBLIC_MODE") or "chat").lower(),
            "webhook_url": f"{base}/hooks/hologram/{secret}" if secret else None,
            "webhook_tag": hologram.SMS_IN_TAG,
            "poll_seconds": poll_s,
            "poller_alive": bool(_poller and _poller.is_alive()),
            "poll_last_ok": hologram._kv_get("poll_last_ok") if hologram.configured() else None,
            "poll_last_error": hologram._kv_get("poll_last_error") if hologram.configured() else None,
            "queue": _q.qsize(),
            "last_webhook": json.loads(hologram._kv_get("last_webhook") or "null") if hologram.configured() else None,
        }
        if hologram.configured():
            now = time.time()
            if _status_cache["data"] is None or now - _status_cache["t"] > 30:
                try:
                    _status_cache["data"] = await asyncio.to_thread(hologram.status)
                    _status_cache["t"] = now
                except Exception as e:
                    _status_cache["data"] = {"error": str(e)[:200]}
                    _status_cache["t"] = now
            out["sim"] = _status_cache["data"]
        return out

    @app.get("/api/phone/messages")
    async def phone_messages(request: Request, limit: int = 60, peer: str = "", after: int = 0):
        """The SMS log, newest first: inbound, replies, dashboard sends, modem tests."""
        guard(request)
        rows = await asyncio.to_thread(hologram.history, limit, peer or None, after)
        return {"messages": rows}

    @app.post("/api/phone/send")
    async def phone_send(request: Request):
        """Text a number FROM the rover's Hologram number (allowlist + hourly cap apply)."""
        guard(request)
        body = await request.json()
        r = await asyncio.to_thread(hologram.send_sms, str(body.get("to") or ""),
                                    str(body.get("text") or ""), source="dashboard")
        return JSONResponse(r, status_code=200 if r["ok"] else 400)

    @app.post("/api/phone/device")
    async def phone_device(request: Request):
        """Deliver an SMS TO the rover's own modem (Hologram cloud → SIM) — a link check."""
        guard(request)
        body = await request.json()
        r = await asyncio.to_thread(hologram.sms_to_device, str(body.get("text") or ""), source="dashboard")
        return JSONResponse(r, status_code=200 if r["ok"] else 400)

    @app.post("/api/phone/poll")
    async def phone_poll(request: Request):
        """Pull new inbound texts from Hologram's event log now instead of waiting for the poller."""
        guard(request)
        try:
            return {"ok": True, **(await asyncio.to_thread(hologram.poll_once, enqueue))}
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=502)

    want_poll = poll if poll is not None else int(os.getenv("HOLOGRAM_POLL_SECONDS", "30") or 0) > 0
    if want_poll and start_poller():
        print(f"📱 hologram: polling {hologram.SMS_IN_TAG} every {os.getenv('HOLOGRAM_POLL_SECONDS', '30')}s "
              f"for {hologram.own_number() or 'device'}", flush=True)

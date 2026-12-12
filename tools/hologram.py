"""📱 Hologram phone — scout's cellular identity.

The rover's Quectel EG25-G modem carries a Hologram SIM with a real phone
number. The rover firmware never exposes the modem to us (the Earth Rovers
SDK only relays drive/camera/audio over Agora), so everything here goes
through Hologram's cloud REST API instead of AT commands:

    agent → phone(send_sms)  → POST /sms/outgoing   → SMS from the rover's number
    agent → phone(sms_device)→ POST /sms/incoming   → SMS delivered TO the modem
    agent → phone(send_data) → POST /devices/messages → TCP/UDP to the modem
    phone → rover's number   → Hologram logs a `_SMS_DT_` event
                             → Alert webhook → dashboard /hooks/hologram/<secret>
                             → (or) poll_loop() reads GET /csr/data
                             → ingest() → dedupe → on_sms(event) → agent reply

`_SMS_DT_` events carry the message text but NOT the sender's number
(`source` is the device id). The sender is recovered from the SMS usage
log (GET /usage/sms/ → `other_number`, direction MT) by timestamp.

Env:
    HOLOGRAM_API_KEY          required (dashboard → Account → API key)
    HOLOGRAM_DEVICE_ID        the SIM's device id (auto-discovered by number if unset)
    HOLOGRAM_ORG_ID           org that owns the SIM (only used for discovery)
    HOLOGRAM_PHONE_NUMBER     the rover's number, E.164 (+1…)
    HOLOGRAM_ALLOWED_NUMBERS  comma list: numbers that get the FULL agent (can drive).
                              Everyone else gets a chat-only reply (or none, see below).
                              Also the outbound allowlist when set (plus anyone who
                              texted in during the last 24 h).
    HOLOGRAM_PUBLIC_MODE      chat (default) | ignore — what unknown senders get
    HOLOGRAM_IGNORE_NUMBERS   extra numbers never answered (Hologram's cloud numbers always are)
    HOLOGRAM_WEBHOOK_SECRET   path secret for the inbound Alert webhook
    HOLOGRAM_POLL_SECONDS     /csr/data poll period, 0 = webhook only (default 30)
    HOLOGRAM_SMS_MAX_PER_HOUR outbound cap, all destinations (default 30)
    HOLOGRAM_SMS_MAX_CHARS    outbound body cap (default 480 ≈ 3 segments)
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests
from strands import tool

API_BASE = "https://dashboard.hologram.io/api/1"
ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / ".memory" / "mem.db"

SMS_IN_TAG = "_SMS_DT_"          # an SMS was received by the SIM
SMS_OUT_TAG = "_SMS_DO_"         # an SMS was sent from the SIM


# ── config (read at call time so dashboard env edits apply live) ───────
def _env(key: str, default: str = "") -> str:
    return (os.getenv(key) or default).strip().strip("'\"")


def _int_env(key: str, default: int) -> int:
    try:
        return int(_env(key, str(default)))
    except ValueError:
        return default


def configured() -> bool:
    return bool(_env("HOLOGRAM_API_KEY"))


def normalize_number(raw: Any) -> str:
    """'(830) 555-0148' / '18305550148' / '+1 830…' → '+18305550148'.
    Non-phone values (device ids, empty) → ''."""
    s = re.sub(r"[^\d+]", "", str(raw or ""))
    if not s:
        return ""
    if s.startswith("+"):
        digits = s[1:]
        return "+" + digits if 7 <= len(digits) <= 15 else ""
    if len(s) == 10:
        return "+1" + s
    if len(s) == 11 and s.startswith("1"):
        return "+" + s
    return "+" + s if 11 <= len(s) <= 15 else ""


def own_number() -> str:
    return normalize_number(_env("HOLOGRAM_PHONE_NUMBER"))


def allowed_numbers() -> set:
    return {n for n in (normalize_number(x) for x in _env("HOLOGRAM_ALLOWED_NUMBERS").split(",")) if n}


# Hologram's own cloud SMS numbers (G1 / G3 profiles). Texts injected through the API
# or dashboard arrive from these — never answer them. Extend with HOLOGRAM_IGNORE_NUMBERS.
HOLOGRAM_SYSTEM_NUMBERS = ("+447937405250", "+467190002980389")


def ignored_numbers() -> set:
    extra = (normalize_number(x) for x in _env("HOLOGRAM_IGNORE_NUMBERS").split(","))
    return {*HOLOGRAM_SYSTEM_NUMBERS, *(n for n in extra if n)}


def is_trusted(number: str) -> bool:
    return bool(number) and normalize_number(number) in allowed_numbers()


# ── HTTP ───────────────────────────────────────────────────────────────
class HologramError(RuntimeError):
    pass


def api(method: str, path: str, *, params: Optional[dict] = None,
        body: Optional[dict] = None, timeout: float = 20) -> Dict[str, Any]:
    """Call the Hologram REST API. Returns the decoded body ({success, data|error}).
    Retries once on HTTP 429 (Hologram asks for a 5–10 s back-off)."""
    key = _env("HOLOGRAM_API_KEY")
    if not key:
        raise HologramError("HOLOGRAM_API_KEY not set")
    url = f"{API_BASE}/{path.lstrip('/')}"
    for attempt in (1, 2):
        r = requests.request(method, url, params=params, json=body,
                             auth=("apikey", key), timeout=timeout)
        if r.status_code == 429 and attempt == 1:
            time.sleep(6)
            continue
        try:
            data = r.json()
        except ValueError:
            data = {"success": False, "error": f"HTTP {r.status_code}: {r.text[:200]}"}
        if r.status_code >= 400 and data.get("success") is not False:
            data = {"success": False, "error": f"HTTP {r.status_code}", **data}
        return data
    return {"success": False, "error": "rate limited"}


_device_id_cache: Dict[str, int] = {}


def device_id() -> int:
    """HOLOGRAM_DEVICE_ID, else find the device whose number is HOLOGRAM_PHONE_NUMBER."""
    raw = _env("HOLOGRAM_DEVICE_ID")
    if raw.isdigit():
        return int(raw)
    number = own_number()
    if number in _device_id_cache:
        return _device_id_cache[number]
    params = {"limit": 50}
    if _env("HOLOGRAM_ORG_ID").isdigit():
        params["orgid"] = int(_env("HOLOGRAM_ORG_ID"))
    for p in (params, {"limit": 50}):
        res = api("GET", "devices", params=p)
        for d in res.get("data") or []:
            if not number or normalize_number(d.get("phonenumber")) == number:
                _device_id_cache[number] = int(d["id"])
                return int(d["id"])
    raise HologramError("no Hologram device found — set HOLOGRAM_DEVICE_ID")


# ── history (same SQLite file as telegram's tg_history) ────────────────
_db_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=10)
    c.execute("""
        CREATE TABLE IF NOT EXISTS sms_history(
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            event_key  TEXT UNIQUE,          -- dedupe across webhook + poller
            direction  TEXT NOT NULL,        -- in | out | to_device
            peer       TEXT,                 -- E.164 of the other party ('' = unknown)
            body       TEXT NOT NULL,
            status     TEXT,                 -- received | sent | error | echo | ignored | replied
            detail     TEXT,
            source     TEXT,                 -- webhook | poll | agent | dashboard | …
            epoch      INTEGER,              -- Hologram's received time (inbound)
            ts         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    c.execute("CREATE INDEX IF NOT EXISTS idx_sms_peer ON sms_history(peer, id DESC)")
    c.execute("CREATE TABLE IF NOT EXISTS sms_kv(k TEXT PRIMARY KEY, v TEXT)")
    return c


def _record(direction: str, peer: str, body: str, status: str, *,
            event_key: Optional[str] = None, detail: str = "", source: str = "",
            epoch: Optional[int] = None) -> Optional[int]:
    """Insert one row. Returns the row id, or None if event_key was already seen."""
    with _db_lock:
        c = _conn()
        try:
            cur = c.execute(
                "INSERT OR IGNORE INTO sms_history(event_key, direction, peer, body, status, detail, source, epoch)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (event_key, direction, peer or "", (body or "")[:4000], status, (detail or "")[:500], source, epoch),
            )
            c.commit()
            return cur.lastrowid if cur.rowcount else None
        finally:
            c.close()


def _update(row_id: int, **fields) -> None:
    if not row_id or not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with _db_lock:
        c = _conn()
        try:
            c.execute(f"UPDATE sms_history SET {cols} WHERE id=?", (*fields.values(), row_id))
            c.commit()
        finally:
            c.close()


def history(limit: int = 50, peer: Optional[str] = None, after_id: int = 0) -> List[Dict[str, Any]]:
    """Newest-first message rows."""
    q = "SELECT id, direction, peer, body, status, detail, source, ts FROM sms_history WHERE id > ?"
    args: list = [int(after_id)]
    if peer:
        q += " AND peer=?"
        args.append(normalize_number(peer))
    q += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(500, int(limit))))
    with _db_lock:
        c = _conn()
        try:
            rows = c.execute(q, args).fetchall()
        finally:
            c.close()
    keys = ("id", "direction", "peer", "body", "status", "detail", "source", "ts")
    return [dict(zip(keys, r)) for r in rows]


def thread_block(peer: str, limit: int = 12) -> str:
    """Oldest-first SMS thread with one number, for a system prompt."""
    rows = list(reversed(history(limit=limit, peer=peer))) if peer else []
    rows = [r for r in rows if r["direction"] in ("in", "out")]
    if not rows:
        return "(no earlier texts)"
    return "\n".join(f"[{r['ts']}] {'them' if r['direction'] == 'in' else 'you'}: {r['body'][:300]}" for r in rows)


def _kv_get(k: str) -> Optional[str]:
    with _db_lock:
        c = _conn()
        try:
            row = c.execute("SELECT v FROM sms_kv WHERE k=?", (k,)).fetchone()
            return row[0] if row else None
        finally:
            c.close()


def _kv_set(k: str, v: str) -> None:
    with _db_lock:
        c = _conn()
        try:
            c.execute("INSERT OR REPLACE INTO sms_kv(k, v) VALUES(?,?)", (k, v))
            c.commit()
        finally:
            c.close()


def _count_out_since(seconds: int) -> int:
    with _db_lock:
        c = _conn()
        try:
            return c.execute(
                "SELECT COUNT(*) FROM sms_history WHERE direction='out' AND status='sent' "
                "AND ts >= datetime('now', ?)", (f"-{int(seconds)} seconds",)).fetchone()[0]
        finally:
            c.close()


def _recent_inbound_peers(hours: int = 24) -> set:
    with _db_lock:
        c = _conn()
        try:
            rows = c.execute(
                "SELECT DISTINCT peer FROM sms_history WHERE direction='in' AND peer != '' "
                "AND ts >= datetime('now', ?)", (f"-{int(hours)} hours",)).fetchall()
        finally:
            c.close()
    return {r[0] for r in rows}


def _same_text_nearby(body: str, epoch: int, window: int = 30) -> bool:
    """An inbound row with this exact text logged within `window` s of `epoch`?"""
    with _db_lock:
        c = _conn()
        try:
            return c.execute(
                "SELECT 1 FROM sms_history WHERE direction='in' AND body=? AND "
                "abs(coalesce(epoch, CAST(strftime('%s', ts) AS INTEGER)) - ?) <= ? LIMIT 1",
                (body, int(epoch), window)).fetchone() is not None
        finally:
            c.close()


def _sent_to_device_recently(body: str, seconds: int = 900) -> bool:
    """Did WE push this exact text to the modem? Then its _SMS_DT_ event is our own echo."""
    with _db_lock:
        c = _conn()
        try:
            return c.execute(
                "SELECT 1 FROM sms_history WHERE direction='to_device' AND body=? "
                "AND ts >= datetime('now', ?) LIMIT 1", (body, f"-{int(seconds)} seconds")).fetchone() is not None
        finally:
            c.close()


# ── actions ────────────────────────────────────────────────────────────
def send_sms(to: str, body: str, *, source: str = "agent") -> Dict[str, Any]:
    """Text `to` FROM the rover's number. Enforces allowlist + hourly cap."""
    dest = normalize_number(to)
    body = (body or "").strip()
    if not dest:
        return {"ok": False, "error": f"not a phone number: {to!r}"}
    if not body:
        return {"ok": False, "error": "empty message"}
    if dest == own_number():
        return {"ok": False, "error": "refusing to text the rover's own number"}
    if dest in ignored_numbers():
        return {"ok": False, "error": f"{dest} is a Hologram system number"}
    allow = allowed_numbers()
    if allow and dest not in allow and dest not in _recent_inbound_peers():
        return {"ok": False, "error": f"{dest} is not in HOLOGRAM_ALLOWED_NUMBERS and hasn't texted in the last 24 h"}
    cap = _int_env("HOLOGRAM_SMS_MAX_PER_HOUR", 30)
    if _count_out_since(3600) >= cap:
        return {"ok": False, "error": f"hourly SMS cap reached ({cap}/h, HOLOGRAM_SMS_MAX_PER_HOUR)"}
    max_chars = _int_env("HOLOGRAM_SMS_MAX_CHARS", 480)
    if len(body) > max_chars:
        body = body[: max_chars - 1].rstrip() + "…"
    try:
        res = api("POST", "sms/outgoing/", body={
            "deviceid": device_id(), "destinationphonenumber": dest, "body": body})
    except Exception as e:  # network / config
        res = {"success": False, "error": str(e)}
    ok = bool(res.get("success"))
    err = "" if ok else str(res.get("error") or res)[:300]
    _record("out", dest, body, "sent" if ok else "error", detail=err, source=source)
    return {"ok": ok, "to": dest, "chars": len(body), **({} if ok else {"error": err})}


def sms_to_device(body: str, *, source: str = "agent") -> Dict[str, Any]:
    """Deliver an SMS TO the rover's modem (Hologram cloud → SIM)."""
    body = (body or "").strip()
    if not body:
        return {"ok": False, "error": "empty message"}
    try:
        res = api("POST", "sms/incoming/", body={"deviceid": device_id(), "body": body[:600]})
    except Exception as e:
        res = {"success": False, "error": str(e)}
    ok = bool(res.get("success"))
    err = "" if ok else str(res.get("error") or res)[:300]
    _record("to_device", own_number(), body[:600], "sent" if ok else "error", detail=err, source=source)
    return {"ok": ok, **({} if ok else {"error": err})}


def send_data(data: str, port: int, protocol: str = "TCP") -> Dict[str, Any]:
    """Raw TCP/UDP cloud message to the modem. Only useful if something on the
    rover listens on `port` — stock Earth Rover firmware does not."""
    proto = protocol.upper()
    if proto not in ("TCP", "UDP"):
        return {"ok": False, "error": "protocol must be TCP or UDP"}
    try:
        res = api("POST", "devices/messages", body={
            "deviceids": [device_id()], "port": int(port), "protocol": proto, "data": data[:10000]})
    except Exception as e:
        res = {"success": False, "error": str(e)}
    return {"ok": bool(res.get("success")), "result": res.get("data") or res.get("error")}


def status() -> Dict[str, Any]:
    """SIM + modem snapshot: state, network, last session, cell-tower location, usage."""
    did = device_id()
    d = (api("GET", f"devices/{did}").get("data")) or {}
    link = ((d.get("links") or {}).get("cellular") or [{}])[0]
    sess = d.get("lastsession") or {}
    plan = link.get("plan") or {}
    return {
        "device_id": did,
        "name": d.get("name"),
        "phone_number": d.get("phonenumber") or own_number(),
        "modem": " ".join(x for x in (d.get("manufacturer"), d.get("model")) if x) or None,
        "sim_state": link.get("state"),
        "pending": [a.get("request_type") for a in link.get("async_change_requests") or []
                    if a.get("state") == "in_progress"],
        "plan": plan.get("name"),
        "network": sess.get("network_name") or link.get("last_network_used"),
        "rat": sess.get("radio_access_technology"),
        "online": bool(sess.get("active")),
        "session_begin": sess.get("session_begin"),
        "session_end": sess.get("session_end"),
        "last_connect": link.get("last_connect_time"),
        "cell_location": ({"lat": sess.get("latitude"), "lon": sess.get("longitude"),
                           "range_m": sess.get("range")} if sess.get("latitude") else None),
        "data_used_bytes": link.get("cur_billing_data_used"),
        "sms_limit": link.get("smslimit"),
    }


# ── inbound events ─────────────────────────────────────────────────────
def _epoch(ts: Any) -> Optional[int]:
    if ts in (None, ""):
        return None
    if isinstance(ts, (int, float)):
        return int(ts)
    s = str(ts).strip().replace("Z", "+00:00")
    if " " in s and "T" not in s:
        s = s.replace(" ", "T")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _b64text(s: str) -> str:
    try:
        raw = base64.b64decode(s, validate=True)
        return raw.decode("utf-8")
    except Exception:
        return s


def normalize_event(obj: Any) -> Optional[Dict[str, Any]]:
    """Accept any shape Hologram hands us and return one event dict:
         • a GET /csr/data record (outer row, `data` = JSON string of the inner event)
         • the inner event / an Alert's default body (`data` = base64 payload)
         • a custom Alert template ({"decdata": "...", "received": "...", "tags": [...]})
    → {key, tags, received, epoch, body, from_number, device_id, record_id}"""
    if not isinstance(obj, dict):
        return None
    ev = obj
    if isinstance(obj.get("data"), str) and obj["data"].lstrip().startswith("{"):
        try:
            ev = {**obj, **json.loads(obj["data"])}      # csr record → merge inner
        except ValueError:
            ev = obj
    tags = ev.get("tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = [t.strip() for t in tags.split(",") if t.strip()]
    if "decdata" in ev:
        body = str(ev.get("decdata") or "")
    elif "body" in ev or "text" in ev:
        body = str(ev.get("body") or ev.get("text") or "")
    else:
        body = _b64text(str(ev.get("data") or ""))
    dev = ev.get("device") if isinstance(ev.get("device"), dict) else {}
    did = ev.get("device_id") or ev.get("deviceid") or dev.get("id")
    received = ev.get("received") or ev.get("timestamp") or ev.get("logged")
    # A sender number, if the payload has one. `source` is usually the device id.
    sender = ""
    for k in ("fromnumber", "from_number", "from", "other_number", "sender", "source"):
        v = ev.get(k)
        if v is None or (k == "source" and str(v) == str(did)):
            continue
        sender = normalize_number(v)
        if sender:
            break
    epoch = _epoch(received)
    key = hashlib.sha1(f"{epoch}|{body}".encode()).hexdigest()[:24]
    return {
        "key": key, "tags": list(tags), "received": received, "epoch": epoch,
        "body": body, "from_number": sender,
        "device_id": int(did) if str(did or "").isdigit() else None,
        "record_id": ev.get("record_id"),
    }


def is_inbound_sms(evt: Dict[str, Any]) -> bool:
    return SMS_IN_TAG in (evt.get("tags") or [])


_simcard_cache: Dict[int, int] = {}


def lookup_sender(epoch: Optional[int], window: int = 180) -> str:
    """Find the external number of the MT (inbound) SMS logged closest to `epoch`."""
    if not epoch:
        return ""
    try:
        did = device_id()
        sim = _simcard_cache.get(did)
        if not sim:
            d = (api("GET", f"devices/{did}").get("data")) or {}
            link = ((d.get("links") or {}).get("cellular") or [{}])[0]
            sim = _simcard_cache[did] = link.get("simcardid") or d.get("simcardid")
        res = api("GET", "usage/sms/", params={
            "simcardid": sim, "timestart": epoch - window, "timeend": epoch + window, "limit": 25})
        best, best_dt = "", None
        for r in res.get("data") or []:
            if str(r.get("direction", "")).upper() != "MT":
                continue
            t = _epoch(r.get("timestamp"))
            num = normalize_number(r.get("other_number"))
            if t is None or not num:
                continue
            dt = abs(t - epoch)
            if best_dt is None or dt < best_dt:
                best, best_dt = num, dt
        return best
    except Exception:
        return ""


def resolve_sender(evt: Dict[str, Any], waits: tuple = (0, 5, 15)) -> str:
    """Fill evt['from_number'] from the SMS usage log if the event lacked it.
    Usage records trail the event by a few seconds, so retry briefly. Slow —
    call it from a worker thread, never from the webhook request."""
    if evt.get("from_number"):
        return evt["from_number"]
    for wait in waits:
        if wait:
            time.sleep(wait)
        num = lookup_sender(evt.get("epoch"))
        if num:
            evt["from_number"] = num
            if evt.get("row_id"):
                _update(evt["row_id"], peer=num)
            return num
    return ""


def mark(row_id: Optional[int], status: str, detail: str = "") -> None:
    if row_id:
        _update(row_id, status=status, detail=detail[:500])


def awaiting_sender(max_age_s: int = 1800) -> List[Dict[str, Any]]:
    """Inbound texts parked because the sender's number wasn't in the usage log
    yet (the modem was offline, so the SMS hadn't been delivered/billed)."""
    with _db_lock:
        c = _conn()
        try:
            rows = c.execute(
                "SELECT id, body, epoch, ts FROM sms_history WHERE direction='in' "
                "AND status='awaiting_sender' ORDER BY id").fetchall()
        finally:
            c.close()
    now = int(time.time())
    out = []
    for rid, body, epoch, ts in rows:
        age = now - (epoch or _epoch(ts) or now)
        out.append({"row_id": rid, "body": body, "epoch": epoch, "from_number": "",
                    "tags": [SMS_IN_TAG], "expired": age > max_age_s})
    return out


def ingest(evt: Dict[str, Any], *, source: str,
           on_sms: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """Store one event (deduped) and, if it's a NEW inbound SMS, hand it to on_sms.
    Fast (one SQLite insert) — on_sms should queue, not block.
    Returns {"new": bool, "dispatched": bool, "row_id": int|None, "reason": str}."""
    if not is_inbound_sms(evt):
        return {"new": False, "dispatched": False, "row_id": None, "reason": "not an inbound SMS"}
    mine = evt.get("device_id")
    try:
        if mine and _env("HOLOGRAM_DEVICE_ID").isdigit() and int(_env("HOLOGRAM_DEVICE_ID")) != mine:
            return {"new": False, "dispatched": False, "row_id": None, "reason": "other device"}
    except ValueError:
        pass
    if evt.get("epoch") is None:
        evt["epoch"] = int(time.time())          # payload had no time → arrival time
    if _same_text_nearby(evt["body"], evt["epoch"]):
        # same text within seconds = the same SMS seen twice (webhook + poller with
        # different payload shapes, so their event keys differ)
        return {"new": False, "dispatched": False, "row_id": None, "reason": "duplicate"}
    echo = _sent_to_device_recently(evt["body"])
    row_id = _record("in", evt.get("from_number", ""), evt["body"],
                     "echo" if echo else "received", event_key=evt["key"], source=source,
                     epoch=evt.get("epoch"))
    if row_id is None:
        return {"new": False, "dispatched": False, "row_id": None, "reason": "duplicate"}
    if echo:
        return {"new": True, "dispatched": False, "row_id": row_id, "reason": "echo of our own sms_to_device"}
    if evt.get("from_number") and evt["from_number"] == own_number():
        mark(row_id, "ignored", "from our own number")
        return {"new": True, "dispatched": False, "row_id": row_id, "reason": "loopback"}
    evt["row_id"] = row_id
    if on_sms is None:
        return {"new": True, "dispatched": False, "row_id": row_id, "reason": "no handler"}
    on_sms(evt)
    return {"new": True, "dispatched": True, "row_id": row_id, "reason": ""}


def fetch_events(since_epoch: int, topics: str = SMS_IN_TAG, limit: int = 50) -> List[Dict[str, Any]]:
    res = api("GET", "csr/data", params={
        "deviceid": device_id(), "topicnames": topics, "timestart": int(since_epoch), "limit": limit})
    if not res.get("success"):
        raise HologramError(str(res.get("error") or res))
    out = [e for e in (normalize_event(r) for r in res.get("data") or []) if e]
    out.sort(key=lambda e: e.get("epoch") or 0)
    return out


def poll_once(on_sms: Optional[Callable[[Dict[str, Any]], None]] = None, *,
              overlap: int = 180) -> Dict[str, Any]:
    """Fetch recent `_SMS_DT_` events and ingest them. First run starts from now
    (we never replay old texts at boot)."""
    now = int(time.time())
    mark = _kv_get("poll_mark")
    if mark is None:
        _kv_set("poll_mark", str(now))
        return {"fetched": 0, "new": 0, "first_run": True}
    events = fetch_events(int(mark) - overlap)
    new = 0
    for evt in events:
        if ingest(evt, source="poll", on_sms=on_sms)["new"]:
            new += 1
    _kv_set("poll_mark", str(now))
    _kv_set("poll_last_ok", str(now))
    return {"fetched": len(events), "new": new}


def poll_loop(on_sms: Callable[[Dict[str, Any]], None], stop: Optional[threading.Event] = None) -> None:
    """Background poller — the fallback (or sole) inbound path."""
    stop = stop or threading.Event()
    backoff = 0
    while not stop.is_set():
        period = _int_env("HOLOGRAM_POLL_SECONDS", 30)
        if period <= 0 or not configured():
            stop.wait(30)
            continue
        try:
            r = poll_once(on_sms)
            if r.get("new"):
                print(f"📱 hologram poll: {r['new']} new SMS", flush=True)
            backoff = 0
        except Exception as e:
            backoff = min(300, max(30, backoff * 2))
            _kv_set("poll_last_error", f"{int(time.time())} {str(e)[:200]}")
            print(f"📱 hologram poll error: {e} (retry in {backoff}s)", flush=True)
        stop.wait(max(period, backoff))


# ── the Strands tool ───────────────────────────────────────────────────
@tool
def phone(
    action: str = "status",
    to: Optional[str] = None,
    text: Optional[str] = None,
    limit: int = 10,
    port: int = 4010,
    protocol: str = "TCP",
) -> Dict[str, Any]:
    """scout's phone — the rover's own cellular number (Hologram SIM in its modem).

    Actions:
      send_sms    to + text  → text a phone number FROM the rover's number
                                (keep it short: ≤300 chars, plain text)
      inbox       [limit]    → latest texts people sent the rover
      history     [to, limit]→ the SMS thread with one number (or everything)
      status                 → SIM state, carrier, online?, last session,
                                cell-tower location (lat/lon ± range), data used
      sms_device  text       → deliver an SMS TO the rover's own modem (diagnostic)
      send_data   text, port, protocol → raw TCP/UDP to the modem (diagnostic;
                                nothing on stock firmware listens)

    Texts sent to the rover's number reach you automatically as a new turn;
    your final answer in that turn is texted back — you don't need send_sms
    to reply. Use send_sms to reach someone proactively.
    """
    if not configured():
        return {"status": "error", "content": [{"text": "phone: HOLOGRAM_API_KEY not set"}]}

    def ok(msg: str, data: Any = None) -> Dict[str, Any]:
        content: list = [{"text": msg}]
        if data is not None:
            content.append({"json": data})
        return {"status": "success", "content": content}

    def err(msg: str) -> Dict[str, Any]:
        return {"status": "error", "content": [{"text": msg}]}

    try:
        if action == "send_sms":
            if not (to and text):
                return err("send_sms needs to + text")
            r = send_sms(to, text, source="agent")
            return ok(f"✓ texted {r['to']} ({r['chars']} chars)", r) if r["ok"] else err(f"✗ {r['error']}")
        if action == "inbox":
            rows = [r for r in history(limit=max(limit, 1) * 3) if r["direction"] == "in"][:limit]
            if not rows:
                return ok("no texts received yet")
            return ok("\n".join(f"[{r['ts']}] {r['peer'] or 'unknown'}: {r['body'][:200]}" for r in rows), rows)
        if action == "history":
            rows = list(reversed(history(limit=limit, peer=to)))
            if not rows:
                return ok("no SMS history")
            arrow = {"in": "←", "out": "→", "to_device": "⇢modem"}
            return ok("\n".join(f"[{r['ts']}] {arrow.get(r['direction'], '?')} {r['peer'] or '?'} "
                                f"({r['status']}): {r['body'][:200]}" for r in rows), rows)
        if action == "status":
            s = status()
            loc = s.get("cell_location")
            where = f"{loc['lat']:.3f},{loc['lon']:.3f} ±{(loc.get('range_m') or 0)/1000:.0f} km" if loc else "unknown"
            return ok(
                f"📱 {s['phone_number']} · SIM {s['sim_state']} · {s['network'] or '?'} {s.get('rat') or ''} · "
                f"{'online' if s['online'] else 'offline (last session ended ' + str(s['session_end']) + ' UTC)'} · "
                f"cell location {where}", s)
        if action == "sms_device":
            if not text:
                return err("sms_device needs text")
            r = sms_to_device(text, source="agent")
            return ok("✓ queued for the modem", r) if r["ok"] else err(f"✗ {r['error']}")
        if action == "send_data":
            if not text:
                return err("send_data needs text")
            r = send_data(text, port, protocol)
            return ok(f"✓ {protocol} message queued for port {port}", r) if r["ok"] else err(f"✗ {r['result']}")
        return err(f"unknown action: {action}")
    except Exception as e:
        return err(f"phone {action} failed: {e}")

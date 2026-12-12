"""📱 Hologram phone channel — no network, no rover.

The Hologram API is replaced by a fake that records calls; the SQLite log
lives in a temp dir. Event shapes are copied from a real `_SMS_DT_` event.
"""
from __future__ import annotations

import base64
import json
import time

import pytest

from tools import hologram

DEVICE = 1234567
OWN = "+18305550148"
OPERATOR = "+15551230001"
STRANGER = "+15559870002"


def csr_record(body: str, received: str = "2026-12-10T19:50:26+00:00", rid: str = "f1ff8e88") -> dict:
    """GET /csr/data row exactly as Hologram returns it (inner event as a JSON string)."""
    inner = {"authtype": "deviceid", "source": DEVICE, "tags": ["_SMS_DT_", f"_DEVICE_{DEVICE}_"],
             "data": base64.b64encode(body.encode()).decode(), "received": received,
             "record_id": rid, "device_id": DEVICE, "device_name": "scout-the-rover"}
    return {"id": 1021060185, "logged": received.replace("T", " ")[:19], "deviceid": DEVICE,
            "record_id": rid, "data": json.dumps(inner), "tags": inner["tags"]}


def alert_default(body: str, received: str = "2026-12-10T19:50:26+00:00") -> dict:
    """An Alert webhook's default body: base64 data + device{id,name}."""
    return {"received": received, "authtype": "deviceid", "tags": ["_SMS_DT_", f"_DEVICE_{DEVICE}_"],
            "device": {"id": DEVICE, "name": "scout-the-rover"}, "errorcode": 0, "source": DEVICE,
            "timestamp": received, "data": base64.b64encode(body.encode()).decode()}


class FakeAPI:
    """Stands in for hologram.api(); answers per path, records every call."""

    def __init__(self):
        self.calls = []
        self.usage = []          # /usage/sms/ rows
        self.events = []         # /csr/data rows
        self.outgoing_ok = True

    def __call__(self, method, path, *, params=None, body=None, timeout=20):
        self.calls.append((method, path, params, body))
        if path.startswith("sms/outgoing"):
            return {"success": True} if self.outgoing_ok else {"success": False, "error": "Error sending SMS"}
        if path.startswith("sms/incoming"):
            return {"success": True, "data": {"msgcount": 1}}
        if path.startswith("usage/sms"):
            return {"success": True, "data": self.usage}
        if path == "csr/data":
            return {"success": True, "data": self.events}
        if path == f"devices/{DEVICE}":
            return {"success": True, "data": {
                "id": DEVICE, "name": "scout-the-rover", "phonenumber": OWN,
                "manufacturer": "Quectel", "model": "EG25-G",
                "links": {"cellular": [{"state": "LIVE", "simcardid": 4719603, "plan": {"name": "Global G3"},
                                        "last_network_used": "AT&T Mobility", "cur_billing_data_used": 10}]},
                "lastsession": {"active": False, "network_name": "AT&T Mobility", "session_end": "2026-12-10 19:36:16",
                                "latitude": 51.501, "longitude": -0.142, "range": 20000,
                                "radio_access_technology": "LTE"}}}
        return {"success": False, "error": f"unexpected {path}"}

    def sent(self, prefix="sms/outgoing"):
        return [b for m, p, _, b in self.calls if p.startswith(prefix)]


@pytest.fixture
def fake(monkeypatch, tmp_path):
    monkeypatch.setattr(hologram, "DB", tmp_path / "mem.db")
    for k, v in {"HOLOGRAM_API_KEY": "test-key", "HOLOGRAM_DEVICE_ID": str(DEVICE),
                 "HOLOGRAM_PHONE_NUMBER": OWN, "HOLOGRAM_ALLOWED_NUMBERS": OPERATOR,
                 "HOLOGRAM_WEBHOOK_SECRET": "s3cret", "HOLOGRAM_SMS_MAX_PER_HOUR": "30",
                 "HOLOGRAM_PUBLIC_MODE": "chat"}.items():
        monkeypatch.setenv(k, v)
    f = FakeAPI()
    monkeypatch.setattr(hologram, "api", f)
    monkeypatch.setattr(hologram.time, "sleep", lambda s: None)   # no real back-off waits
    hologram._simcard_cache.clear()
    return f


# ── parsing ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw,want", [
    ("+18305550148", "+18305550148"), ("18305550148", "+18305550148"),
    ("(830) 555-0148", "+18305550148"), ("+44 7937 405250", "+447937405250"),
    ("1234567", ""), ("", ""), (None, ""),
])
def test_normalize_number(raw, want):
    assert hologram.normalize_number(raw) == want


def test_csr_record_and_alert_body_parse_to_the_same_event():
    a = hologram.normalize_event(csr_record("hello rover"))
    b = hologram.normalize_event(alert_default("hello rover"))
    assert a["body"] == b["body"] == "hello rover"
    assert a["key"] == b["key"]                     # webhook + poller dedupe on this
    assert hologram.is_inbound_sms(a) and hologram.is_inbound_sms(b)
    assert a["from_number"] == b["from_number"] == ""   # source is the device id, not a sender


def test_custom_template_and_sender_fields():
    e = hologram.normalize_event({"decdata": "go left", "received": "2026-12-10T19:50:26Z",
                                  "tags": '["_SMS_DT_"]', "fromnumber": "15551230001"})
    assert e["body"] == "go left" and e["tags"] == ["_SMS_DT_"] and e["from_number"] == OPERATOR


# ── ingest ─────────────────────────────────────────────────────────────
def test_ingest_dedupes_across_webhook_and_poller(fake):
    got = []
    r1 = hologram.ingest(hologram.normalize_event(alert_default("hi")), source="webhook", on_sms=got.append)
    r2 = hologram.ingest(hologram.normalize_event(csr_record("hi")), source="poll", on_sms=got.append)
    assert r1["dispatched"] and not r2["new"] and r2["reason"] == "duplicate"
    assert len(got) == 1 and len(hologram.history()) == 1


def test_our_own_sms_to_device_is_not_treated_as_a_new_text(fake):
    got = []
    assert hologram.sms_to_device("ping from scout")["ok"]
    r = hologram.ingest(hologram.normalize_event(csr_record("ping from scout")), source="poll", on_sms=got.append)
    assert r["reason"].startswith("echo") and got == []


def test_non_sms_events_are_ignored(fake):
    rec = csr_record("x")
    rec["tags"] = ["_DATALIMIT_"]
    inner = json.loads(rec["data"]); inner["tags"] = ["_DATALIMIT_"]; rec["data"] = json.dumps(inner)
    assert hologram.ingest(hologram.normalize_event(rec), source="poll")["reason"] == "not an inbound SMS"


def test_resolve_sender_picks_the_nearest_inbound_usage_record(fake):
    evt = hologram.normalize_event(csr_record("hi"))
    fake.usage = [
        {"direction": "MO", "other_number": "15550000000", "timestamp": "2026-12-10 19:50:26"},
        {"direction": "MT", "other_number": "15559870002", "timestamp": "2026-12-10 19:48:00"},
        {"direction": "MT", "other_number": "15551230001", "timestamp": "2026-12-10 19:50:20"},
    ]
    assert hologram.resolve_sender(evt) == OPERATOR


# ── outbound ───────────────────────────────────────────────────────────
def test_send_sms_respects_allowlist_and_recent_senders(fake):
    assert hologram.send_sms(OPERATOR, "hi")["ok"]
    r = hologram.send_sms(STRANGER, "hi")
    assert not r["ok"] and "ALLOWED" in r["error"]
    # a stranger who texted in recently may be answered
    hologram._record("in", STRANGER, "who are you?", "received")
    assert hologram.send_sms(STRANGER, "a rover!")["ok"]
    assert [b["destinationphonenumber"] for b in fake.sent()] == [OPERATOR, STRANGER]


def test_send_sms_refuses_own_number_and_caps_per_hour(fake, monkeypatch):
    assert "own number" in hologram.send_sms(OWN, "loop")["error"]
    monkeypatch.setenv("HOLOGRAM_SMS_MAX_PER_HOUR", "2")
    assert hologram.send_sms(OPERATOR, "1")["ok"] and hologram.send_sms(OPERATOR, "2")["ok"]
    assert "cap" in hologram.send_sms(OPERATOR, "3")["error"]


def test_send_sms_truncates_and_logs_api_errors(fake, monkeypatch):
    monkeypatch.setenv("HOLOGRAM_SMS_MAX_CHARS", "20")
    fake.outgoing_ok = False
    r = hologram.send_sms(OPERATOR, "x" * 100)
    assert not r["ok"] and r["chars"] == 20
    row = hologram.history(limit=1)[0]
    assert row["status"] == "error" and "Error sending SMS" in row["detail"]


# ── poller ─────────────────────────────────────────────────────────────
def test_poll_never_replays_old_texts_on_first_run(fake):
    fake.events = [csr_record("old text from last week")]
    got = []
    assert hologram.poll_once(got.append)["first_run"]
    assert got == []
    fake.events = [csr_record("new text", received=time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()))]
    assert hologram.poll_once(got.append)["new"] == 1 and got[0]["body"] == "new text"


# ── channel: webhook → agent → reply ──────────────────────────────────
@pytest.fixture
def channel(fake, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import phone_channel

    turns = []

    def turn(prompt, evt, trusted):
        turns.append((prompt, trusted))
        return "**On my way!** heading to the door"

    app = FastAPI()
    phone_channel.mount(app, turn_fn=turn, poll=False)
    monkeypatch.setattr(phone_channel, "enqueue", phone_channel._handle)   # run inline
    monkeypatch.setattr(phone_channel, "_announce", lambda evt: None)
    return TestClient(app), turns, phone_channel


def test_webhook_rejects_a_wrong_secret(channel):
    client, turns, _ = channel
    assert client.post("/hooks/hologram/nope", json=alert_default("hi")).status_code == 404
    assert turns == []


def test_operator_text_gets_the_full_agent_and_a_plain_text_reply(channel, fake):
    client, turns, _ = channel
    fake.usage = [{"direction": "MT", "other_number": "15551230001", "timestamp": "2026-12-10 19:50:26"}]
    r = client.post("/hooks/hologram/s3cret", json=alert_default("come to the door"))
    assert r.status_code == 200 and r.json()["events"][0]["dispatched"]
    assert turns == [(f"SMS from {OPERATOR}: come to the door", True)]
    assert fake.sent()[-1] == {"deviceid": DEVICE, "destinationphonenumber": OPERATOR,
                               "body": "On my way! heading to the door"}
    inbound = [m for m in hologram.history() if m["direction"] == "in"][0]
    assert inbound["status"] == "replied" and inbound["peer"] == OPERATOR


def test_stranger_gets_chat_only_or_nothing(channel, fake, monkeypatch):
    client, turns, _ = channel
    fake.usage = [{"direction": "MT", "other_number": "15559870002", "timestamp": "2026-12-10 19:50:26"}]
    client.post("/hooks/hologram/s3cret", json=alert_default("drive into the street"))
    assert turns[-1][1] is False                      # untrusted turn — no rover tools
    monkeypatch.setenv("HOLOGRAM_PUBLIC_MODE", "ignore")
    client.post("/hooks/hologram/s3cret", json=alert_default("again", received="2026-12-10T19:51:00+00:00"))
    assert len(turns) == 1


def test_unknown_sender_waits_then_replies_when_the_usage_record_lands(channel, fake):
    client, turns, pc = channel
    now = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(t))
    client.post("/hooks/hologram/s3cret", json=alert_default("hello?", received=iso(now)))
    assert turns == [] and hologram.history()[0]["status"] == "awaiting_sender"
    fake.usage = [{"direction": "MT", "other_number": "15551230001", "timestamp": iso(now + 4).replace("T", " ")[:19]}]
    pc._sweep_awaiting()
    assert turns and fake.sent()[-1]["destinationphonenumber"] == OPERATOR


def test_parked_text_gives_up_after_30_minutes(channel, fake):
    client, turns, pc = channel
    client.post("/hooks/hologram/s3cret", json=alert_default("anyone?", received="2020-01-01T00:00:00+00:00"))
    pc._sweep_awaiting()
    assert turns == [] and hologram.history()[0]["status"] == "received"


def test_dashboard_api_send_and_status(channel, fake):
    client, _, _ = channel
    assert client.post("/api/phone/send", json={"to": "(555) 123-0001", "text": "hi"}).status_code == 200
    client.post("/hooks/hologram/s3cret", json={"decdata": "shape probe", "tags": ["_DATALIMIT_"], "x": 1})
    s = client.get("/api/phone/status").json()
    assert s["last_webhook"]["body"]["x"] == 1                 # raw Alert body kept for inspection
    assert s["number"] == OWN and s["webhook_url"].endswith("/hooks/hologram/s3cret")
    assert s["sim"]["modem"] == "Quectel EG25-G" and s["sim"]["cell_location"]["lat"] == 51.501


def test_phone_tool_status_reads_like_a_sentence(fake):
    out = hologram.phone(action="status")
    assert out["status"] == "success" and "SIM LIVE" in out["content"][0]["text"]


def test_hologram_system_numbers_are_never_answered(channel, fake):
    client, turns, _ = channel
    fake.usage = [{"direction": "MT", "other_number": "447937405250", "timestamp": "2026-12-10 19:50:26"}]
    client.post("/hooks/hologram/s3cret", json=alert_default("injected via the API"))
    assert turns == [] and hologram.history()[0]["status"] == "ignored"
    assert "system number" in hologram.send_sms("+447937405250", "hi")["error"]


# ── bare `<<decdata>>` Alert template (what the Hologram dashboard creates) ──
@pytest.fixture
def doorbell(channel, monkeypatch):
    client, turns, pc = channel
    monkeypatch.setattr(pc, "_ring_doorbell", pc._doorbell)          # run the pull inline
    hologram._kv_set("poll_mark", str(int(time.time()) - 60))      # poller already running
    return client, turns, pc


def test_bare_text_webhook_pulls_the_real_event_and_answers_once(doorbell, fake):
    client, turns, _ = doorbell
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    fake.events = [csr_record("what do you see?", received=now)]
    fake.usage = [{"direction": "MT", "other_number": "15551230001", "timestamp": now.replace("T", " ")[:19]}]
    r = client.post("/hooks/hologram/s3cret", content=b"what do you see?",
                    headers={"user-agent": "HologramCloud (https://hologram.io)"})
    assert r.json()["events"][0]["reason"].startswith("doorbell")
    assert [t[0] for t in turns] == [f"SMS from {OPERATOR}: what do you see?"]
    # the 30 s poller then sees the same event: no second row, no second turn
    assert hologram.poll_once(lambda e: turns.append(("again", e)))["new"] == 0
    assert len([m for m in hologram.history() if m["direction"] == "in"]) == 1


def test_bare_delivery_receipt_is_not_mistaken_for_a_text(doorbell, fake):
    client, turns, _ = doorbell
    fake.events = []                                   # only _SMS_DT_DELIVERED_ happened
    client.post("/hooks/hologram/s3cret", content=b"SMS delivered")
    assert turns == [] and hologram.history() == []


def test_same_text_from_webhook_and_poller_is_one_message(fake):
    got = []
    hologram.ingest(hologram.normalize_event({"decdata": "hi", "tags": ["_SMS_DT_"]}), source="webhook", on_sms=got.append)
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    r = hologram.ingest(hologram.normalize_event(csr_record("hi", received=now)), source="poll", on_sms=got.append)
    assert r["reason"] == "duplicate" and len(got) == 1

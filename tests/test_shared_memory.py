"""One Scout across channels: the shared interaction memory and how voice uses it."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import memory  # noqa: E402


@pytest.fixture
def mem(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "MEM_DIR", tmp_path)
    monkeypatch.setattr(memory, "DB_FILE", tmp_path / "interactions.sqlite")
    monkeypatch.setattr(memory, "_LEGACY_FILES", (tmp_path / "turns.jsonl",))
    monkeypatch.setattr(memory, "_ready", False)
    return memory


def test_every_channel_lands_in_one_ordered_window(mem):
    t = time.time() - 600
    mem.record("telegram", "owner", "go check the kitchen", ts=t)
    mem.record("telegram", "scout", "On my way", ts=t + 5)
    mem.record("voice", "owner", "stop there", ts=t + 60)
    mem.record("voice", "scout", "Stopped by the fridge", ts=t + 62)
    mem.record("cockpit", "owner", "what did you see?", ts=t + 300)
    rows = mem.recent(channel="cockpit")
    assert [(r["channel"], r["role"]) for r in rows] == [
        ("telegram", "owner"), ("telegram", "scout"), ("voice", "owner"), ("voice", "scout"), ("cockpit", "owner")]
    block = mem.recall_block(channel="cockpit")
    assert block.index("telegram] owner: go check the kitchen") < block.index("voice] owner: stop there")
    assert "[10m ago · telegram]" in block and "cockpit] owner: what did you see?" in block
    assert [r["text"] for r in mem.recent(2, channel="cockpit")] == ["stop there", "Stopped by the fridge",
                                                                      "what did you see?"]   # last 2 exchanges


def test_the_thinkers_own_cycles_stay_out_of_the_owners_window(mem):
    mem.record("telegram", "owner", "hello")
    mem.record_turn("autonomous exploration", "Explored the hallway", channel="thinker")
    assert [r["channel"] for r in mem.recent(channel="voice")] == ["telegram"]
    assert [r["role"] for r in mem.recent(channel="thinker")] == ["owner", "prompt", "scout"]
    assert "thinker: autonomous exploration" in mem.recall_block(channel="thinker")


def test_reading_on_from_an_id_and_long_text_is_truncated(mem, monkeypatch):
    monkeypatch.setattr(mem, "MAX_PROMPT_CHARS", 20)
    a = mem.record("voice", "owner", "x" * 50)
    mem.record("telegram", "owner", "new one")
    rows = mem.recent(since_id=a, channel="voice")
    assert [r["text"] for r in rows] == ["new one"]
    assert len(mem.recent(channel="voice")[0]["text"]) == 20
    assert mem.last_id() == a + 1
    assert mem.record("voice", "owner", "   ") is None


def test_the_old_per_process_log_is_imported_once(mem, tmp_path):
    (tmp_path / "turns.jsonl").write_text(
        json.dumps({"ts": "2026-12-01T10:00:00", "prompt": "drive", "reply": "driving"}) + "\n")
    rows = mem.recent(channel="cli")
    assert [(r["channel"], r["role"], r["text"]) for r in rows] == [("cli", "owner", "drive"), ("cli", "scout", "driving")]
    mem.record("cli", "owner", "again")
    mem._ready = False                                  # a new process: no second import
    assert len(mem.recent(channel="cli")) == 3


def test_telegram_history_is_mirrored_into_the_shared_memory(mem, tmp_path, monkeypatch):
    pytest.importorskip("strands")
    import importlib
    tg = importlib.import_module("tools.telegram")      # the module (tools.telegram is also a tool name)
    monkeypatch.setattr(tg, "DB", tmp_path / "mem.db")
    tg.record_message(42, "user", "are you charged?", username="owner")
    tg.record_message(42, "assistant", "82%, ready to roll")
    assert [(r["channel"], r["role"], r["text"]) for r in mem.recent(channel="voice")] == [
        ("telegram", "owner", "are you charged?"), ("telegram", "scout", "82%, ready to roll")]


def test_voice_records_transcripts_and_hears_the_other_channels_quietly(mem, monkeypatch):
    pytest.importorskip("strands")
    try:
        import pywebrtc_audio  # noqa: F401
    except ImportError:
        pytest.skip("voice deps")
    import voice_agent as va

    mem.record("telegram", "owner", "earlier on telegram")
    sent = []

    class _Model:
        _connection_id = "c1"
        _websocket = object()

        async def _send_event(self, ev):
            sent.append(ev)

    class _Agent:
        model = _Model()

    class _Speaker:
        cut_id = "resp_2"

    sm = va._SharedMemory("voice", _Speaker())
    sm.POLL_S = 0.02

    async def go():
        await sm.start(_Agent())
        await asyncio.sleep(0.1)                         # the window goes in on connect
        await sm({"type": "bidi_transcript_block", "role": "user", "transcript": "hi scout", "content_id": "i1"})
        await sm({"type": "bidi_transcript_block", "role": "assistant", "transcript": "Hello!", "content_id": "resp_1"})
        await sm({"type": "bidi_transcript_block", "role": "assistant", "transcript": "Let me tell you", "content_id": "resp_2"})
        await sm({"type": "bidi_transcript_stop", "role": "user", "content_id": "i2"})    # no text on 1.59 stops
        mem.record("cockpit", "owner", "typed in the cockpit")
        await asyncio.sleep(0.15)
        _Model._connection_id = "c2"                     # a scheduled reconnect: the window again
        await asyncio.sleep(0.15)
        await sm.stop()

    asyncio.run(go())
    notes = [e["item"]["content"][0]["text"] for e in sent]
    assert all(e["type"] == "conversation.item.create" and e["item"]["role"] == "system" for e in sent)
    assert not any(e.get("type") == "response.create" for e in sent)
    assert notes[0].startswith("Recent interactions") and "earlier on telegram" in notes[0]
    assert notes[1].startswith("Meanwhile on other channels") and "typed in the cockpit" in notes[1]
    assert "hi scout" not in notes[1]                    # its own words are not echoed back
    assert notes[2].startswith("Recent interactions") and "hi scout" in notes[2]
    assert len(notes) == 3
    voice = [(r["role"], r["text"]) for r in mem.recent(channel="voice") if r["channel"] == "voice"]
    assert voice == [("owner", "hi scout"), ("scout", "Hello!"),
                     ("scout", "Let me tell you …(cut off: the owner talked over it)")]

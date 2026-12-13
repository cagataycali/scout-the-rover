"""🧠 Scout's shared memory of what was said, on every channel.

Scout talks through several personas in separate processes (voice, Telegram, the cockpit chat,
the CLI, fleet relays). They are one robot, so they share one sliding window of recent
interactions: what the owner said on Telegram is in the voice session's context, what was said
out loud is in the next cockpit turn's prompt.

Every interaction is one row in a SQLite file in the mounted .memory dir (SCOUT_MEMORY_DIR),
WAL mode, written by every container:

    id · ts (epoch) · channel (voice | telegram | cockpit | cli | fleet | thinker …)
       · role (owner | scout | prompt) · text

The thinker's own cycles (role "prompt") are visible only to the thinker: they are machine
prompts, not things the owner said.

Public surface:
    record(channel, role, text, ts=None)       → append one row, returns its id
    record_turn(prompt, result, stats=None, channel=None, started=None)
                                               → both sides of a finished turn
    reply_text(result)                         → the text of a Strands result
    recent(n=None, since_id=None, channel=None) → visible rows, oldest first
    recall_block(n=None, channel=None)         → prompt block of the last N exchanges
    format_rows(rows, now=None)                → the lines of that block
    iter_turns(), stats()
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

_REPO = Path(__file__).resolve().parent
MEM_DIR = Path(os.getenv("SCOUT_MEMORY_DIR") or _REPO / ".memory")
DB_FILE = MEM_DIR / "interactions.sqlite"
_LEGACY_FILES = (MEM_DIR / "turns.jsonl", _REPO / ".scout_memory" / "turns.jsonl")
MAX_PROMPT_CHARS = int(os.getenv("SCOUT_MEMORY_PROMPT_MAX", "1000"))
MAX_REPLY_CHARS = int(os.getenv("SCOUT_MEMORY_REPLY_MAX", "1500"))
MAX_RECALL_TURNS = int(os.getenv("SCOUT_MEMORY_RECALL_TURNS", "8"))
_LINE_CHARS = 400                 # per row in the prompt block

_lock = threading.Lock()
_ready = False

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS interactions (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    channel TEXT NOT NULL,
    role    TEXT NOT NULL,
    text    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inter_ts ON interactions(ts);
"""


def _trunc(s: str, n: int) -> str:
    s = (s or "").strip()
    if len(s) <= n:
        return s
    return s[: n - 1].rstrip() + "…"


def _default_channel() -> str:
    return (os.getenv("SCOUT_PERSONA") or Path(sys.argv[0] or "cli").stem or "cli").lower()


def _connect() -> sqlite3.Connection:
    global _ready
    MEM_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB_FILE), timeout=5)
    if not _ready:
        with _lock:
            c.executescript(_SCHEMA)
            _import_legacy(c)
            _ready = True
    return c


def _import_legacy(c: sqlite3.Connection) -> None:
    """One time: bring turns from the old per-process JSONL log into the shared table."""
    if c.execute("SELECT 1 FROM interactions LIMIT 1").fetchone():
        return
    for f in _LEGACY_FILES:
        if not f.exists():
            continue
        rows = []
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                t = json.loads(line)
                ts = time.mktime(time.strptime(t.get("ts", "")[:19], "%Y-%m-%dT%H:%M:%S"))
            except Exception:
                continue
            if t.get("prompt"):
                rows.append((ts, "cli", "owner", t["prompt"]))
            if t.get("reply"):
                rows.append((ts, "cli", "scout", t["reply"]))
        c.executemany("INSERT INTO interactions(ts, channel, role, text) VALUES(?,?,?,?)", rows)
        c.commit()
        return


def reply_text(result: Any) -> str:
    """Pull a plain-text reply out of whatever Strands handed back."""
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    msg = getattr(result, "message", None)
    if msg is not None:
        content = getattr(msg, "content", None) or (msg.get("content") if isinstance(msg, dict) else None)
        if isinstance(content, list):
            parts = [c.get("text") for c in content if isinstance(c, dict) and c.get("text")]
            if parts:
                return "\n".join(parts)
    return str(result)


_extract_text = reply_text            # old name


def record(channel: str, role: str, text: str, ts: Optional[float] = None) -> Optional[int]:
    """Append one interaction. role: owner | scout | prompt. Best-effort; never raises."""
    text = _trunc(text or "", MAX_REPLY_CHARS if role == "scout" else MAX_PROMPT_CHARS)
    if not text:
        return None
    try:
        c = _connect()
        try:
            cur = c.execute("INSERT INTO interactions(ts, channel, role, text) VALUES(?,?,?,?)",
                            (float(ts or time.time()), str(channel).lower(), role, text))
            c.commit()
            return cur.lastrowid
        finally:
            c.close()
    except Exception as e:
        print(f"🧠 memory: record failed ({e})", flush=True)
        return None


def record_turn(prompt: str, result: Any = None, stats: Optional[Dict[str, Any]] = None,
                channel: Optional[str] = None, started: Optional[float] = None) -> None:
    """Both sides of a finished turn (the owner's words at `started`, the reply now)."""
    ch = channel or _default_channel()
    record(ch, "prompt" if ch == "thinker" else "owner", prompt, ts=started)
    reply = reply_text(result)
    if stats and stats.get("actions"):
        reply = f"{reply} (actions: {stats['actions']})"
    record(ch, "scout", reply)


def _visible(row: dict, channel: Optional[str]) -> bool:
    return row["channel"] != "thinker" or channel == "thinker"


def _row(r) -> dict:
    return {"id": r[0], "ts": r[1], "channel": r[2], "role": r[3], "text": r[4]}


def recent(n: Optional[int] = None, since_id: Optional[int] = None, channel: Optional[str] = None,
           limit: int = 80) -> List[dict]:
    """Rows visible to `channel`, oldest first: everything after `since_id`, or the last `n`
    exchanges (from the n-th most recent owner/prompt row on)."""
    n = MAX_RECALL_TURNS if n is None else n
    try:
        c = _connect()
        try:
            if since_id is not None:
                rows = [_row(r) for r in c.execute(
                    "SELECT id, ts, channel, role, text FROM interactions WHERE id > ? ORDER BY id LIMIT ?",
                    (since_id, limit))]
            else:
                rows = [_row(r) for r in c.execute(
                    "SELECT id, ts, channel, role, text FROM interactions ORDER BY id DESC LIMIT ?", (limit,))]
                rows.reverse()
        finally:
            c.close()
    except Exception as e:
        print(f"🧠 memory: read failed ({e})", flush=True)
        return []
    rows = [r for r in rows if _visible(r, channel)]
    if since_id is None:
        starts = [i for i, r in enumerate(rows) if r["role"] in ("owner", "prompt")]
        if n <= 0:
            return []
        if len(starts) >= n:
            rows = rows[starts[-n]:]
    return rows


def last_id() -> int:
    try:
        c = _connect()
        try:
            return int(c.execute("SELECT COALESCE(MAX(id), 0) FROM interactions").fetchone()[0])
        finally:
            c.close()
    except Exception:
        return 0


def _ago(s: float) -> str:
    s = max(0.0, s)
    if s < 60:
        return "just now" if s < 10 else f"{int(s)}s ago"
    if s < 3600:
        return f"{int(s // 60)}m ago"
    if s < 86400:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


def format_rows(rows: List[dict], now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    who = {"owner": "owner", "scout": "scout", "prompt": "thinker"}
    return "\n".join(
        f"[{_ago(now - r['ts'])} · {r['channel']}] {who.get(r['role'], r['role'])}: "
        f"{_trunc(r['text'].replace(chr(10), ' '), _LINE_CHARS)}"
        for r in rows)


def recall_block(n: Optional[int] = None, channel: Optional[str] = None) -> str:
    """The last N exchanges on every channel, ready to drop into a prompt ('' when empty)."""
    rows = recent(n, channel=channel or _default_channel())
    if not rows:
        return ""
    return ("## 🧠 RECENT INTERACTIONS (every channel; voice, Telegram and the cockpit are all you; oldest first):\n"
            + format_rows(rows)
            + "\nContinue from here: remember what the owner asked on any channel and what you already did.\n")


def iter_turns() -> Iterator[Dict[str, Any]]:
    """Every row, oldest first, as {ts (ISO), channel, role, text}."""
    try:
        c = _connect()
        try:
            for r in c.execute("SELECT id, ts, channel, role, text FROM interactions ORDER BY id"):
                d = _row(r)
                d["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(d["ts"]))
                yield d
        finally:
            c.close()
    except Exception:
        return


def stats() -> Dict[str, Any]:
    """Quick health check for debugging."""
    try:
        c = _connect()
        try:
            n = c.execute("SELECT COUNT(*) FROM interactions").fetchone()[0]
            by = dict(c.execute("SELECT channel, COUNT(*) FROM interactions GROUP BY channel").fetchall())
        finally:
            c.close()
    except Exception as e:
        return {"file": str(DB_FILE), "error": str(e)}
    return {"file": str(DB_FILE), "rows": n, "by_channel": by,
            "bytes": DB_FILE.stat().st_size if DB_FILE.exists() else 0}


if __name__ == "__main__":
    # quick CLI: `python memory.py` → print the recall block; `python memory.py stats`
    if len(sys.argv) > 1 and sys.argv[1] == "stats":
        print(json.dumps(stats(), indent=2))
    else:
        print(recall_block(channel="cli") or "(memory is empty)")

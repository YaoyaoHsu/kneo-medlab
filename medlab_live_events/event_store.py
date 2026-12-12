"""Board-owned SQLite record of actual lab sessions and camera transitions."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sqlite3
import time

TAIPEI = timezone(timedelta(hours=8))
SLOTS = ("A", "B", "C")


def now_ms():
    return time.time_ns() // 1_000_000


def local_time(ms):
    return datetime.fromtimestamp(ms / 1000, TAIPEI).isoformat(timespec="seconds")


def connect(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(folder / "medlab.sqlite3", timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS capture_sessions (
            id TEXT PRIMARY KEY, backend TEXT NOT NULL, surface TEXT NOT NULL,
            model_sha256 TEXT NOT NULL, opened_ms INTEGER NOT NULL,
            armed_ms INTEGER, stopped_ms INTEGER, end_reason TEXT
        );
        CREATE TABLE IF NOT EXISTS bottle_events (
            id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES capture_sessions(id),
            slot TEXT NOT NULL CHECK(slot IN ('A','B','C')),
            kind TEXT NOT NULL CHECK(kind IN ('pickup','return')), frame_ms INTEGER NOT NULL,
            UNIQUE(session_id, slot, kind, frame_ms)
        );
        CREATE INDEX IF NOT EXISTS bottle_event_session_time ON bottle_events(session_id, frame_ms, id);
        CREATE TABLE IF NOT EXISTS session_push (
            session_id TEXT PRIMARY KEY REFERENCES capture_sessions(id),
            retry_key TEXT NOT NULL, created_ms INTEGER NOT NULL, accepted_ms INTEGER
        );
    """)
    return conn


def report(conn, session):
    row = conn.execute("SELECT * FROM capture_sessions WHERE id=?", (session,)).fetchone()
    if row is None:
        raise ValueError("找不到這輪的板端紀錄")
    events = [dict(v) for v in conn.execute(
        "SELECT id,slot,kind,frame_ms FROM bottle_events WHERE session_id=? ORDER BY id", (session,))]
    counts = dict.fromkeys(SLOTS, 0)
    for e in events:
        e["taipei"] = local_time(e["frame_ms"])
        if e["kind"] == "pickup":
            counts[e["slot"]] += 1
    return {**dict(row), "events": events, "counts": counts}

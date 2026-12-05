"""Durable capture of timestamped NSE chain snapshots."""
import json
import sqlite3
import zlib
from contextlib import closing
from datetime import datetime, time

from sx import market

ARCHIVE = market.DATA / "nifty_chain.sqlite3"
UPSTOX_SOURCE = "Upstox V3 WebSocket"


def _connect(path):
    db = sqlite3.connect(path, timeout=5)
    return db


def save(snapshot, received, session_open, nearest, path=ARCHIVE):
    source = datetime.fromisoformat(snapshot["as_of"])
    age = (received - source).total_seconds()
    live = (session_open and received.date() == source.date() and 0 <= age <= 90
            and time(9, 15) <= source.time() < time(15, 30))
    payload = zlib.compress(json.dumps(snapshot, allow_nan=False, separators=(",", ":")).encode(), level=3)
    with closing(_connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""
            CREATE TABLE IF NOT EXISTS snapshots (
                expiry TEXT NOT NULL, as_of TEXT NOT NULL, received TEXT NOT NULL,
                live INTEGER NOT NULL, nearest INTEGER NOT NULL, payload BLOB NOT NULL,
                PRIMARY KEY(expiry, as_of)
            ) WITHOUT ROWID
        """)
        db.execute("""CREATE INDEX IF NOT EXISTS snapshots_replay
                      ON snapshots(live, nearest, received)""")
        db.execute("""
            INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(expiry, as_of) DO NOTHING
        """, (snapshot["expiry"], snapshot["as_of"], received.isoformat(), live, nearest, payload))


def coverage(path=ARCHIVE):
    if not path.is_file():
        return {"snapshots": 0, "live_snapshots": 0, "nearest_live_sessions": 0,
                "latest_received": None, "upstox_cadence": None}
    with closing(_connect(path)) as db:
        row = db.execute("""
            SELECT COUNT(*), COALESCE(SUM(live), 0),
              COUNT(DISTINCT CASE WHEN live AND nearest THEN substr(received, 1, 10) END),
              MAX(received)
            FROM snapshots
        """).fetchone()
        recent = db.execute("""
            SELECT expiry, as_of, received, payload FROM snapshots
            WHERE live = 1 AND nearest = 1 ORDER BY received DESC LIMIT 60
        """).fetchall()
    totals = dict(zip(("snapshots", "live_snapshots", "nearest_live_sessions", "latest_received"), row))
    return {**totals, "upstox_cadence": _upstox_cadence(recent)}


def _upstox_cadence(records):
    timestamps = []
    delays_ms = []
    latest = None
    for expiry, as_of, received, payload in records:
        if latest and (expiry != latest[0] or as_of[:10] != latest[1][:10]):
            break
        snapshot = json.loads(zlib.decompress(payload))
        if snapshot.get("source") != UPSTOX_SOURCE:
            if latest:
                break
            continue
        if latest is None:
            latest = (expiry, as_of, received)
        timestamps.append(datetime.fromisoformat(as_of))
        if snapshot.get("provider_at"):
            delay = datetime.fromisoformat(received) - datetime.fromisoformat(snapshot["provider_at"])
            delays_ms.append(round(delay.total_seconds() * 1000))
    if latest is None:
        return None
    gaps = [(a - b).total_seconds() for a, b in zip(timestamps, timestamps[1:])]
    return {"expiry": latest[0], "latest_as_of": latest[1], "latest_received": latest[2],
            "snapshots": len(timestamps), "gaps": len(gaps),
            "one_second_gaps": sum(gap == 1 for gap in gaps),
            "longest_gap_seconds": max(gaps, default=None),
            "latest_ingest_delay_ms": delays_ms[0] if delays_ms else None,
            "max_ingest_delay_ms": max(delays_ms, default=None)}


def iter_live(path=ARCHIVE, start=None, end=None):
    if not path.is_file():
        return
    with closing(_connect(path)) as db:
        statement = "SELECT received, payload FROM snapshots WHERE live = 1 AND nearest = 1"
        parameters = []
        if start:
            statement += " AND received >= ?"
            parameters.append(start.isoformat())
        if end:
            statement += " AND received < ?"
            parameters.append(end.isoformat())
        for received, payload in db.execute(statement + " ORDER BY received", parameters):
            yield {"received": received, **json.loads(zlib.decompress(payload))}

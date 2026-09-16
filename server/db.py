"""
Thin sqlite3 wrapper around a local database file holding the raw heartbeat log.

Each call opens and closes its own short-lived connection rather than sharing one
across threads — heartbeats arrive at most every few minutes per workstation, so
connection setup cost is a non-issue, and this sidesteps sqlite3's per-thread
connection rules entirely. WAL mode lets the report generator (and the on-demand CLI)
read concurrently while the listener is writing.
"""
from __future__ import annotations

import fnmatch
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass
class PresenceEvent:
    id: int
    received_at_utc: datetime  # timezone-aware, UTC
    domain: str
    user: str
    host: str
    source_ip: str


@dataclass
class LatestHeartbeat:
    domain: str
    user: str
    host: str
    last_seen_utc: datetime  # timezone-aware, UTC


class PresenceRepository:
    def __init__(self, db_path: str, excluded_host_patterns: list[str] | None = None):
        """
        excluded_host_patterns: glob patterns (e.g. "WS-RDP*", "WS-EX*") matched
        case-insensitively against the computer name. Matching events are still
        recorded (insert() ignores this — nothing is dropped from the raw log), but
        never returned by get_events()/get_latest_heartbeats(), so they're invisible
        to reports and the dashboard alike. Typically these are terminal-server/
        Exchange-type boxes that many people remote into — logging into one doesn't
        mean that person is physically in the office, so counting it as "presence"
        would be actively misleading.
        """
        self.db_path = db_path
        self._excluded_patterns = [p.lower() for p in (excluded_host_patterns or [])]
        directory = os.path.dirname(db_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._initialize()

    def _is_excluded_host(self, host: str) -> bool:
        host_lower = host.lower()
        return any(fnmatch.fnmatch(host_lower, pattern) for pattern in self._excluded_patterns)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS presence_events (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at_utc TEXT    NOT NULL,
                    domain          TEXT    NOT NULL,
                    user_name       TEXT    NOT NULL,
                    host_name       TEXT    NOT NULL,
                    source_ip       TEXT    NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_presence_events_time ON presence_events (received_at_utc);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_presence_events_user ON presence_events (domain, user_name, received_at_utc);"
            )

    def insert(self, domain: str, user: str, host: str, source_ip: str, received_at_utc: datetime | None = None) -> None:
        received_at_utc = received_at_utc or datetime.now(timezone.utc)
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO presence_events (received_at_utc, domain, user_name, host_name, source_ip) "
                "VALUES (?, ?, ?, ?, ?)",
                (received_at_utc.isoformat(), domain, user, host, source_ip),
            )

    def get_events(self, from_utc_inclusive: datetime, to_utc_exclusive: datetime) -> list[PresenceEvent]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, received_at_utc, domain, user_name, host_name, source_ip "
                "FROM presence_events "
                "WHERE received_at_utc >= ? AND received_at_utc < ? "
                "ORDER BY domain, user_name, received_at_utc",
                (from_utc_inclusive.isoformat(), to_utc_exclusive.isoformat()),
            ).fetchall()

        events = []
        for row in rows:
            if self._is_excluded_host(row["host_name"]):
                continue
            events.append(
                PresenceEvent(
                    id=row["id"],
                    received_at_utc=datetime.fromisoformat(row["received_at_utc"]),
                    domain=row["domain"],
                    user=row["user_name"],
                    host=row["host_name"],
                    source_ip=row["source_ip"],
                )
            )
        return events

    def get_latest_heartbeats(self, since_utc: datetime) -> list[LatestHeartbeat]:
        """
        The most recent heartbeat for each (domain, user) seen since `since_utc` —
        used by the dashboard's "who's in the office right now" view. Bounding by
        `since_utc` keeps this cheap regardless of how much history the database has
        accumulated (pass e.g. "last 24h" — anyone whose last heartbeat is older than
        that is obviously not currently in the office anyway).
        """
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT domain, user_name, host_name, received_at_utc "
                "FROM presence_events "
                "WHERE received_at_utc >= ? "
                "ORDER BY received_at_utc ASC",
                (since_utc.isoformat(),),
            ).fetchall()

        latest: dict[tuple[str, str], LatestHeartbeat] = {}
        for row in rows:
            if self._is_excluded_host(row["host_name"]):
                continue
            key = (row["domain"], row["user_name"])
            latest[key] = LatestHeartbeat(
                domain=row["domain"],
                user=row["user_name"],
                host=row["host_name"],
                last_seen_utc=datetime.fromisoformat(row["received_at_utc"]),
            )
        return sorted(latest.values(), key=lambda h: h.last_seen_utc, reverse=True)

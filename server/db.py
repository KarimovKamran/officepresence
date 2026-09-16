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
    def __init__(self, db_path: str, office_groups: dict[str, list[str]] | None = None):
        """
        office_groups: named office -> list of glob patterns matched case-insensitively
        against the computer name, e.g. {"Москва": ["WS-MSK*"], "Дубай": ["WS-DXB*"],
        "Гонконг": ["WS-HK*"]}. Only computers matching a pattern in one of these groups
        count as "office presence" — get_events()/get_latest_heartbeats() (used by the
        summary/periods/raw-events sheets and the dashboard's "who's in the office now"
        list) only ever return events from these hosts. Group names/order (dict
        insertion order) are also what the dashboard groups and sorts by — see
        office_group_for_host().

        Every other computer (a home PC over VPN, a laptop, anything not named like an
        office workstation) is still recorded in full (insert() never drops anything),
        but is only surfaced through get_other_activity_events() — the report's separate
        "Прочая активность" sheet — never mixed into office-presence hours or the
        dashboard.

        If office_groups is empty (not configured), every host is treated as an office
        host — this avoids the surprising failure mode of a cleared/misconfigured setting
        silently hiding everyone from the dashboard (though in that case there's no named
        group to sort/group by; office_group_for_host() returns None).
        """
        self.db_path = db_path
        self._office_groups: dict[str, list[str]] = {
            name: [p.lower() for p in patterns] for name, patterns in (office_groups or {}).items()
        }
        self._office_patterns = [p for patterns in self._office_groups.values() for p in patterns]
        directory = os.path.dirname(db_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._initialize()

    def _is_office_host(self, host: str) -> bool:
        if not self._office_patterns:
            return True
        host_lower = host.lower()
        return any(fnmatch.fnmatch(host_lower, pattern) for pattern in self._office_patterns)

    def office_group_for_host(self, host: str) -> str | None:
        """Which named office (in office_groups insertion order) this host belongs to, or
        None if it doesn't match any configured group (e.g. office_groups is empty)."""
        host_lower = host.lower()
        for name, patterns in self._office_groups.items():
            if any(fnmatch.fnmatch(host_lower, pattern) for pattern in patterns):
                return name
        return None

    def office_group_order(self) -> list[str]:
        """Office names in the order they were configured — what the dashboard sorts by."""
        return list(self._office_groups.keys())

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

    def _query_events(self, from_utc_inclusive: datetime, to_utc_exclusive: datetime, want_office: bool) -> list[PresenceEvent]:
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
            if self._is_office_host(row["host_name"]) != want_office:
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

    def get_events(self, from_utc_inclusive: datetime, to_utc_exclusive: datetime) -> list[PresenceEvent]:
        """Events from office computers only (matching office_host_patterns) — this is
        what presence hours, the summary/periods sheets and the dashboard are built from."""
        return self._query_events(from_utc_inclusive, to_utc_exclusive, want_office=True)

    def get_other_activity_events(self, from_utc_inclusive: datetime, to_utc_exclusive: datetime) -> list[PresenceEvent]:
        """Events from everything NOT matching office_host_patterns — feeds the report's
        separate "Прочая активность" sheet. Never counted as office presence."""
        return self._query_events(from_utc_inclusive, to_utc_exclusive, want_office=False)

    def get_latest_heartbeats(self, since_utc: datetime) -> list[LatestHeartbeat]:
        """
        The most recent heartbeat for each (domain, user, office) seen since `since_utc`,
        from office computers only — used by the dashboard's "who's in the office right
        now" view. Keyed by office as well as user (not just (domain, user)) so that
        someone who happens to show up in two offices the same day (business travel, a
        shared/VPN'd-in account) gets a row for each office instead of one silently
        overwriting the other with whichever heartbeat happens to be more recent.
        Bounding by `since_utc` keeps this cheap regardless of how much history the
        database has accumulated (pass e.g. "last 24h" — anyone whose last heartbeat is
        older than that is obviously not currently in the office anyway).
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

        latest: dict[tuple[str, str, str | None], LatestHeartbeat] = {}
        for row in rows:
            if not self._is_office_host(row["host_name"]):
                continue
            key = (row["domain"], row["user_name"], self.office_group_for_host(row["host_name"]))
            latest[key] = LatestHeartbeat(
                domain=row["domain"],
                user=row["user_name"],
                host=row["host_name"],
                last_seen_utc=datetime.fromisoformat(row["received_at_utc"]),
            )
        return sorted(latest.values(), key=lambda h: h.last_seen_utc, reverse=True)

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
import ipaddress
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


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
    source_ip: str
    last_seen_utc: datetime  # timezone-aware, UTC


def _parse_utc(value: str) -> datetime:
    """A stored timestamp as an aware UTC datetime. Old or hand-made rows may lack the offset (read as UTC)."""
    dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00") if str(value).strip().endswith("Z") else str(value).strip())
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


@dataclass
class UserLastSeen:
    domain: str
    user: str
    host: str          # computer of the LAST packet
    source_ip: str     # source IP of the last packet
    last_seen_utc: datetime
    first_seen_utc: datetime
    category: str      # "office" / "remote" / "other" — where the last packet came from
    office: str | None  # office of the last packet (by IP for "office", by computer name for "remote")


class PresenceRepository:
    def __init__(
        self,
        db_path: str,
        office_groups: dict[str, dict] | None = None,
        default_timezone: str = "UTC",
    ):
        """
        office_groups: named office -> {"networks": [CIDR strings...], "timezone": IANA
        name, "remote_hostname_patterns": [fnmatch patterns...]}, e.g. {"Москва":
        {"networks": ["10.77.2.0/24"], "timezone": "Europe/Moscow",
        "remote_hostname_patterns": ["ws-msk*"]}, "Дубай": {"networks":
        ["10.255.254.0/24"], "timezone": "Asia/Dubai", "remote_hostname_patterns":
        ["ws-dxb*"]}, "Гонконг": {"networks": ["10.254.254.0/24"], "timezone":
        "Asia/Hong_Kong", "remote_hostname_patterns": ["ws-hk*"]}}. A computer's office is
        decided by which network its UDP packets actually arrive FROM (`source_ip`, the
        sender address the OS socket sees — not anything the client claims about itself),
        never by its computer name. Only computers whose source IP falls in one of these
        networks count as "office presence" — get_events()/get_latest_heartbeats() (used
        by the summary/periods/raw-events sheets and the dashboard's "who's in the office
        now" list) only ever return events from these IPs. Group names/order (dict
        insertion order) are also what the dashboard groups and sorts by — see
        office_group_for_ip(). An IP can only ever belong to the first group (in this
        order) whose network contains it — this only matters if two offices' networks are
        configured to overlap, which shouldn't normally happen.

        Each group's own `timezone` is what dashboard/report times for its computers are
        displayed in (see timezone_for_ip()) — not one company-wide timezone.
        `default_timezone` is the fallback used for anything that doesn't match any
        office group (typically the same as the top-level `timezone` setting).

        Now that the server can be reached from outside the office networks (people
        working from home/on the road), a computer whose source IP is NOT in any office
        network is further split in two: if its hostname matches one of an office's
        `remote_hostname_patterns` (case-insensitive fnmatch, e.g. a known WSP laptop
        "WS-MSK-014" matching Moscow's "ws-msk*"), it counts as that office's REMOTE work
        — see get_remote_events()/get_latest_remote_heartbeats(), its own "Удалёнка"
        sheet/table, never mixed into office-presence hours. Everything else (an
        unrecognized device — a guest PC, an RDP/Exchange server, an unmanaged VPN
        client) is still recorded in full (insert() never drops anything), but only
        surfaced through get_other_activity_events() — the report's separate "Прочая
        активность" sheet.

        If office_groups has no networks configured at all (not configured), every IP is
        treated as an office IP — this avoids the surprising failure mode of a
        cleared/misconfigured setting silently hiding everyone from the dashboard (though
        in that case there's no named group to sort/group by; office_group_for_ip()
        returns None, and everything displays in `default_timezone`).
        """
        self.db_path = db_path
        self._office_groups: dict[str, dict] = {
            name: {
                "networks": [ipaddress.ip_network(n, strict=False) for n in group.get("networks", [])],
                "timezone": group.get("timezone") or default_timezone,
                "remote_hostname_patterns": list(group.get("remote_hostname_patterns", [])),
            }
            for name, group in (office_groups or {}).items()
        }
        self._office_networks = [n for group in self._office_groups.values() for n in group["networks"]]
        self._default_timezone = default_timezone
        self._ignore_provider = None
        directory = os.path.dirname(db_path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._initialize()

    def set_ignore_provider(self, provider) -> None:
        """`provider() -> {(domain lower, user lower): [(from_utc, to_utc, host lower or ""), ...]}`: the periods in which the
        packets of a login must not count as work (the computer was handed over to a colleague, see AttendanceStore.
        handover_windows). Applied in every query below, so the dashboard, all reports, the API and the summaries agree.
        The packets stay in the database (nothing is deleted): remove the period and they count again."""
        self._ignore_provider = provider

    def _ignored(self):
        """A function (domain, user, host, when_utc) -> True for a packet that must not be counted (or None: nothing is ignored)."""
        windows = self._ignore_provider() if self._ignore_provider else None
        if not windows:
            return None

        def check(domain: str, user: str, host: str, when: datetime) -> bool:
            spans = windows.get(((domain or "").strip().lower(), (user or "").strip().lower()))
            if not spans:
                return False
            h = (host or "").strip().lower()
            return any(a <= when < b and (not wh or wh == h) for a, b, wh in spans)

        return check

    def count_packets(self, domain: str, user: str, from_utc: datetime, to_utc: datetime, host: str = "") -> int:
        """Raw number of packets of one login in [from, to), optionally of one computer — what a handover period ignores."""
        sql = "SELECT COUNT(*) FROM presence_events WHERE lower(domain) = ? AND lower(user_name) = ? AND received_at_utc >= ? AND received_at_utc < ?"
        args: list = [domain.strip().lower(), user.strip().lower(), from_utc.isoformat(), to_utc.isoformat()]
        if host:
            sql += " AND lower(host_name) = ?"
            args.append(host.strip().lower())
        with self._connect() as conn:
            return int(conn.execute(sql, args).fetchone()[0])

    def _is_office_ip(self, source_ip: str) -> bool:
        if not self._office_networks:
            return True
        try:
            addr = ipaddress.ip_address(source_ip)
        except ValueError:
            return False
        return any(addr in network for network in self._office_networks)

    def remote_home_office_for_host(self, host: str) -> str | None:
        """Which office's `remote_hostname_patterns` this computer NAME matches
        (case-insensitive fnmatch), in office_groups order — first match wins. This is
        only ever consulted for a computer whose source IP is OUTSIDE every office
        network (an office-subnet computer is always classified by IP, never by name —
        see _category_for()): it recognizes a known WSP laptop working from home or on
        the road, e.g. "WS-MSK-014" matching Moscow's "ws-msk*". Returns None if the name
        doesn't match any configured pattern — an unrecognized device is never guessed
        at, it just stays "Прочая активность"."""
        host_lower = (host or "").lower()
        for name, group in self._office_groups.items():
            if any(fnmatch.fnmatch(host_lower, pattern.lower()) for pattern in group["remote_hostname_patterns"]):
                return name
        return None

    def remote_timezone_for_host(self, host: str) -> ZoneInfo:
        """The timezone a remote computer's events should be displayed in — its home
        office's own timezone (decided by hostname, see remote_home_office_for_host()),
        or `default_timezone` if the hostname doesn't match any office's patterns."""
        return ZoneInfo(self.office_timezone(self.remote_home_office_for_host(host)))

    def _category_for(self, source_ip: str, host: str) -> str:
        """"office" (source IP inside a configured office network — always wins,
        regardless of hostname) / "remote" (outside every office network, but the
        hostname matches a recognized office's remote_hostname_patterns — a known WSP
        laptop working off-site) / "other" (neither — an unrecognized device)."""
        if self._is_office_ip(source_ip):
            return "office"
        if self.remote_home_office_for_host(host) is not None:
            return "remote"
        return "other"

    def office_group_for_ip(self, source_ip: str) -> str | None:
        """Which named office (in office_groups insertion order) this source IP belongs
        to, or None if it doesn't fall in any configured office network (e.g.
        office_groups is empty, or the IP is unparseable)."""
        try:
            addr = ipaddress.ip_address(source_ip)
        except ValueError:
            return None
        for name, group in self._office_groups.items():
            if any(addr in network for network in group["networks"]):
                return name
        return None

    def office_group_order(self) -> list[str]:
        """Office names in the order they were configured — what the dashboard sorts by."""
        return list(self._office_groups.keys())

    def office_timezone(self, office_name: str | None) -> str:
        """The IANA timezone name configured for a given office, or the fallback
        `default_timezone` if office_name is None or unknown."""
        if office_name is not None and office_name in self._office_groups:
            return self._office_groups[office_name]["timezone"]
        return self._default_timezone

    def timezone_for_ip(self, source_ip: str) -> ZoneInfo:
        """The timezone a given computer's events should be displayed in — its office's
        own timezone (decided by source IP), or `default_timezone` if the IP doesn't
        belong to any office (e.g. a "Прочая активность" host). This is the single place
        report.py and webapp.py go to convert a UTC timestamp to the right local time for
        that computer."""
        return ZoneInfo(self.office_timezone(self.office_group_for_ip(source_ip)))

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

    def _query_events(
        self, from_utc_inclusive: datetime, to_utc_exclusive: datetime, want_category: str
    ) -> list[PresenceEvent]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, received_at_utc, domain, user_name, host_name, source_ip "
                "FROM presence_events "
                "WHERE received_at_utc >= ? AND received_at_utc < ? "
                "ORDER BY domain, user_name, received_at_utc",
                (from_utc_inclusive.isoformat(), to_utc_exclusive.isoformat()),
            ).fetchall()

        ignored = self._ignored()
        events = []
        for row in rows:
            if self._category_for(row["source_ip"], row["host_name"]) != want_category:
                continue
            if ignored and ignored(row["domain"], row["user_name"], row["host_name"], _parse_utc(row["received_at_utc"])):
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

    def get_login_events(
        self, logins: list[tuple[str, str]], from_utc_inclusive: datetime, to_utc_exclusive: datetime
    ) -> list[tuple[PresenceEvent, str]]:
        """All packets (office, remote and other) of the given logins [(domain, user), ...] in [from, to), oldest first,
        each with its category ("office" / "remote" / "other"). Handover periods are skipped as everywhere else.
        Used by the admin page «Первый и последний пакет» (server/packets_web.py)."""
        wanted = {((d or "").strip().lower(), (u or "").strip().lower()) for d, u in logins if (u or "").strip()}
        if not wanted:
            return []
        users = sorted({u for _, u in wanted})
        marks = ",".join("?" * len(users))
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, received_at_utc, domain, user_name, host_name, source_ip FROM presence_events "
                f"WHERE lower(user_name) IN ({marks}) AND received_at_utc >= ? AND received_at_utc < ? "
                "ORDER BY received_at_utc",
                (*users, from_utc_inclusive.isoformat(), to_utc_exclusive.isoformat()),
            ).fetchall()
        ignored = self._ignored()
        out = []
        for row in rows:
            if ((row["domain"] or "").strip().lower(), (row["user_name"] or "").strip().lower()) not in wanted:
                continue
            when = _parse_utc(row["received_at_utc"])
            if ignored and ignored(row["domain"], row["user_name"], row["host_name"], when):
                continue
            out.append((PresenceEvent(id=row["id"], received_at_utc=when, domain=row["domain"], user=row["user_name"],
                                      host=row["host_name"], source_ip=row["source_ip"]),
                        self._category_for(row["source_ip"], row["host_name"])))
        return out

    def get_events(self, from_utc_inclusive: datetime, to_utc_exclusive: datetime) -> list[PresenceEvent]:
        """Events from office computers only (source IP inside a configured office_groups
        network) — this is what presence hours, the summary/periods sheets and the
        dashboard are built from."""
        return self._query_events(from_utc_inclusive, to_utc_exclusive, want_category="office")

    def get_remote_events(self, from_utc_inclusive: datetime, to_utc_exclusive: datetime) -> list[PresenceEvent]:
        """Events from computers recognized as WSP laptops (hostname matches some
        office's remote_hostname_patterns) seen from OUTSIDE that office's — or any —
        network, i.e. working remotely (from home, on the road). Feeds the report's
        "Удалёнка" sheet and the dashboard's remote table. Never counted as office
        presence."""
        return self._query_events(from_utc_inclusive, to_utc_exclusive, want_category="remote")

    def get_other_activity_events(self, from_utc_inclusive: datetime, to_utc_exclusive: datetime) -> list[PresenceEvent]:
        """Events from everything else — source IP outside every office_groups network
        AND hostname not recognized as any office's remote pattern — feeds the report's
        separate "Прочая активность" sheet. Never counted as office presence or as
        remote work."""
        return self._query_events(from_utc_inclusive, to_utc_exclusive, want_category="other")

    def _latest_heartbeats_for_category(self, since_utc: datetime, category: str) -> list[LatestHeartbeat]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT domain, user_name, host_name, source_ip, received_at_utc "
                "FROM presence_events "
                "WHERE received_at_utc >= ? "
                "ORDER BY received_at_utc ASC",
                (since_utc.isoformat(),),
            ).fetchall()

        ignored = self._ignored()
        latest: dict[tuple[str, str, str | None], LatestHeartbeat] = {}
        for row in rows:
            if self._category_for(row["source_ip"], row["host_name"]) != category:
                continue
            if ignored and ignored(row["domain"], row["user_name"], row["host_name"], _parse_utc(row["received_at_utc"])):
                continue
            group_key = (
                self.office_group_for_ip(row["source_ip"])
                if category == "office"
                else self.remote_home_office_for_host(row["host_name"])
            )
            key = (row["domain"], row["user_name"], group_key)
            latest[key] = LatestHeartbeat(
                domain=row["domain"],
                user=row["user_name"],
                host=row["host_name"],
                source_ip=row["source_ip"],
                last_seen_utc=datetime.fromisoformat(row["received_at_utc"]),
            )
        return sorted(latest.values(), key=lambda h: h.last_seen_utc, reverse=True)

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
        return self._latest_heartbeats_for_category(since_utc, "office")

    def get_latest_remote_heartbeats(self, since_utc: datetime) -> list[LatestHeartbeat]:
        """Same idea as get_latest_heartbeats(), but for the remote category — the most
        recent heartbeat for each (domain, user, home_office) seen since `since_utc`,
        from computers recognized as working remotely (see get_remote_events()). Feeds
        the dashboard's "Удалёнка" table."""
        return self._latest_heartbeats_for_category(since_utc, "remote")


    def get_all_users_last_seen(self) -> list[UserLastSeen]:
        """Every (domain, user) that ever sent a heartbeat, with the time and origin of the LAST packet and the time of
        the first one — the whole history, whatever its age. Newest last packet first. One pass over the
        (domain, user_name, received_at_utc) index, so it stays cheap on a big database."""
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT e.domain AS domain, e.user_name AS user_name, e.host_name AS host_name, e.source_ip AS source_ip, "
                "       e.received_at_utc AS last_at, g.first_at AS first_at "
                "FROM presence_events e "
                "JOIN (SELECT domain, user_name, MIN(received_at_utc) AS first_at, MAX(received_at_utc) AS last_at "
                "      FROM presence_events GROUP BY domain, user_name) g "
                "  ON e.domain = g.domain AND e.user_name = g.user_name AND e.received_at_utc = g.last_at"
            ).fetchall()
        out: dict[tuple[str, str], UserLastSeen] = {}
        for r in rows:                      # two packets with the very same timestamp: the later row wins
            category = self._category_for(r["source_ip"], r["host_name"])
            office = (self.office_group_for_ip(r["source_ip"]) if category == "office"
                      else self.remote_home_office_for_host(r["host_name"]) if category == "remote" else None)
            out[(r["domain"], r["user_name"])] = UserLastSeen(
                domain=r["domain"], user=r["user_name"], host=r["host_name"], source_ip=r["source_ip"],
                last_seen_utc=_parse_utc(r["last_at"]), first_seen_utc=_parse_utc(r["first_at"]),
                category=category, office=office,
            )
        return sorted(out.values(), key=lambda u: u.last_seen_utc, reverse=True)

    def delete_user_packets(self, domain: str, user: str, last_before_utc: datetime | None = None) -> int | None:
        """Deletes EVERY packet of one login (exact domain / user as stored). If `last_before_utc` is given, the
        deletion happens only when the login's newest packet is older than that moment — a login that has started
        sending again since the page was opened is left alone (returns None). Returns the number of deleted rows
        (0 = no such login)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MAX(received_at_utc) FROM presence_events WHERE domain = ? AND user_name = ?", (domain, user)
            ).fetchone()
            if row is None or row[0] is None:
                return 0
            if last_before_utc is not None and _parse_utc(row[0]) >= last_before_utc:
                return None
            cur = conn.execute("DELETE FROM presence_events WHERE domain = ? AND user_name = ?", (domain, user))
            return cur.rowcount

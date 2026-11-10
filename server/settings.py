"""Loads and validates server/config.json into a plain, typed settings object."""
from __future__ import annotations

import ipaddress
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from datetime import time
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from server.vacation import load_rules

if getattr(sys, "frozen", False):
    # Running as a PyInstaller-frozen exe: __file__ points into the bootloader's
    # temporary extraction folder, not where the exe (and its config.json) actually
    # live — use the exe's own location instead.
    _APP_DIR = Path(sys.executable).resolve().parent
else:
    _APP_DIR = Path(__file__).resolve().parent

DEFAULT_CONFIG_PATH = _APP_DIR / "config.json"

# Each office is now identified by which IP subnet its packets arrive from — not by
# computer name — plus its own display timezone: dashboard/report times for a computer
# are shown in the timezone of whichever office that computer's source IP belongs to
# (not one company-wide timezone). This replaces the earlier hostname-pattern-based
# scheme entirely (including the old WS-DXB-001-under-Moscow exception, which is no
# longer needed — a computer is classified by which physical office network it's
# actually plugged into, regardless of what it's named).
#
# `remote_hostname_patterns` is a second, narrower use of hostnames: now that the server
# can be reached from the internet (for people working from home/on the road), a packet
# arriving from OUTSIDE every office network is only counted as that office's remote
# work if the sending computer's name matches one of these patterns (case-insensitive
# fnmatch, e.g. "ws-msk*") — otherwise it's an unrecognized device and stays "Прочая
# активность". This never affects office classification itself (IP always decides that);
# it only decides whether an off-network computer is a known WSP laptop working
# remotely, and if so, which office it "belongs" to for display/timezone purposes.
_DEFAULT_OFFICE_GROUPS = {
    "Москва": {
        "networks": ["10.77.2.0/24"],
        "timezone": "Europe/Moscow",
        "remote_hostname_patterns": ["ws-msk*"],
    },
    "Дубай": {
        "networks": ["10.255.254.0/24"],
        "timezone": "Asia/Dubai",
        "remote_hostname_patterns": ["ws-dxb*"],
    },
    "Гонконг": {
        "networks": ["10.254.254.0/24"],
        "timezone": "Asia/Hong_Kong",
        "remote_hostname_patterns": ["ws-hk*"],
    },
}


def _load_office_groups(raw: dict) -> dict:
    """
    Normalizes server/config.json's `office_groups` into {name: {"networks": [...],
    "timezone": "...", "remote_hostname_patterns": [...]}}, whatever shape it was written in:
      - current shape: {"Москва": {"networks": ["10.77.2.0/24"], "timezone":
        "Europe/Moscow", "remote_hostname_patterns": ["ws-msk*"]}, ...} — each network is
        a CIDR string; a computer belongs to whichever office's network(s) contain its
        source IP. `remote_hostname_patterns` is optional (defaults to none configured,
        i.e. that office's off-network computers are never recognized as remote work).
      - older, now-retired shape (matched by computer NAME instead of IP):
        {"Москва": {"patterns": [...], "timezone": "..."}} or a bare list of patterns.
        These no longer match anything (there's no hostname matching left in the code),
        so a group written this way ends up with no networks and effectively no
        computers — it's read without error, but every host that used to match it will
        show up in "Прочая активность" instead until `patterns` is migrated to
        `networks` in config.json.
      - oldest shape (pre office grouping entirely): flat `office_host_patterns` list —
        also retired the same way (ignored, matches nothing).
      - nothing configured at all: the WSP defaults above (Moscow/Dubai/Hong Kong office
        subnets with their real local timezones and remote_hostname_patterns).
    """
    fallback_tz = raw.get("timezone", "Europe/Moscow")

    if "office_groups" in raw:
        groups: dict = {}
        for name, value in raw["office_groups"].items():
            if isinstance(value, dict):
                networks = list(value.get("networks", []))
                tz_name = value.get("timezone") or fallback_tz
                remote_patterns = [str(p) for p in value.get("remote_hostname_patterns", [])]
                if not networks and value.get("patterns"):
                    print(
                        f"[settings] Внимание: office_groups[\"{name}\"] задан старыми "
                        f"\"patterns\" (по имени компьютера) вместо \"networks\" (по IP-подсети) "
                        f"— определение по имени больше не поддерживается, этот офис не "
                        f"будет находить свои компьютеры, пока вы не пропишете \"networks\".",
                        file=sys.stderr,
                    )
            else:
                # Older shape: a bare list of (now-unused) hostname patterns.
                networks = []
                tz_name = fallback_tz
                remote_patterns = []
            groups[str(name)] = {
                "networks": networks,
                "timezone": tz_name,
                "remote_hostname_patterns": remote_patterns,
            }
        return groups

    if "office_host_patterns" in raw:
        print(
            "[settings] Внимание: office_host_patterns (определение офиса по имени "
            "компьютера) больше не поддерживается — задайте office_groups с \"networks\" "
            "(IP-подсетями) в config.json.",
            file=sys.stderr,
        )
        return {"Офис": {"networks": [], "timezone": fallback_tz, "remote_hostname_patterns": []}}

    return {name: dict(value) for name, value in _DEFAULT_OFFICE_GROUPS.items()}


def _validate_office_timezones(office_groups: dict) -> None:
    """Fail fast and clearly at startup if a configured timezone name is invalid, rather
    than an obscure ZoneInfoNotFoundError the first time some request touches it."""
    for name, group in office_groups.items():
        tz_name = group.get("timezone", "")
        try:
            ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise RuntimeError(
                f"office_groups[\"{name}\"].timezone = \"{tz_name}\" is not a valid IANA timezone name "
                f"(e.g. \"Europe/Moscow\", \"Asia/Dubai\", \"Asia/Hong_Kong\"). Fix it in config.json."
            ) from exc


def _validate_office_networks(office_groups: dict) -> None:
    """Fail fast and clearly at startup if a configured network isn't a valid CIDR
    string, rather than an obscure ValueError the first time a packet is classified."""
    for name, group in office_groups.items():
        for cidr in group.get("networks", []):
            try:
                ipaddress.ip_network(cidr, strict=False)
            except ValueError as exc:
                raise RuntimeError(
                    f"office_groups[\"{name}\"].networks contains \"{cidr}\", which is not a "
                    f"valid IP network in CIDR form (e.g. \"10.77.2.0/24\"). Fix it in config.json."
                ) from exc


@dataclass
class Settings:
    # Heartbeat listener
    udp_port: int
    interval_minutes: int
    pause_threshold_minutes: int
    shared_secret: Optional[str]
    timezone: str  # fallback/reference timezone: report period boundaries, and display tz for anything not in a configured office group
    online_threshold_minutes: int  # how stale a heartbeat can be and still count as "in the office now"

    database_path: str
    log_file: Optional[str]
    local_output_folder: str  # where reports generated from the web UI/CLI are saved
    office_groups: dict  # named office -> {"networks": [...], "timezone": "...", "remote_hostname_patterns": [...]}; source IPs in these networks count as office presence (own timezone); an off-network computer whose name matches remote_hostname_patterns counts as that office's remote work instead

    # Web dashboard
    web_host: str
    web_port: int
    web_secret_key: str
    admin_username: str
    admin_password_hash: str

    # Web accounts. Each: {"username": str, "password_hash": str, "role": "admin" | "assistant" | "hr",
    # "offices": None | tuple[str, ...]}.
    # "admin" sees everything (dashboard, every report, attendance pages); "assistant" only
    # gets the attendance pages (employees, calendar, holidays, attendance report) and can
    # download nothing else. An assistant's "offices" limits them to those offices' people,
    # calendar rows, holidays and report block; None (key missing or "*") = every office. The legacy admin_username/admin_password_hash pair is always included as
    # an admin account, so existing config.json files keep working unchanged.
    users: tuple = ()
    # A day counts as "Office" in the attendance report when at least this many hours were
    # worked from office networks that day; otherwise (but with remote packets) "Remote".
    office_day_min_hours: float = 1.0
    # Tokens for the read-only status API (server/status_api.py). Each: {"name": str,
    # "token_sha256": 64 hex chars, "offices": None | tuple[str, ...], "statuses": tuple[str, ...]}.
    # Empty = the API is switched off. Generate with: python -m server.hash_password --api-token NAME
    api_tokens: tuple = ()
    # The login-free read-only calendar page (/public/calendar, current month +-1). Keys:
    # "enabled" (default true), "show_sick" (default false: sick leave appears as a neutral
    # "Отсутствует" because it is health information), "offices" (default null = every office).
    public_calendar: dict = None
    # The login-free "Наша команда" page (/public/team, server/public_team.py). Keys: "enabled" (default true), "base_url" (optional, the address put into the QR code), "editor_offices" (default ["Москва"]: an assistant limited ONLY to these offices may edit the team page too; [] = only the assistants of all offices).
    public_team: dict = None
    # The self-service vacation page (server/self_vacation.py): its OWN program and port (officepresence-self.service,
    # 8181), no login — the employee is recognised by the computer. Keys: "enabled" (default true), "port" (default 8181;
    # informational and for `python -m server.self_vacation`, the real port is the --bind of the unit),
    # "identify_window_minutes" (60: how fresh the last packet of the computer must be), "max_days" (60: the longest
    # period in one request).
    self_vacation: dict = None
    # Employee surveys (server/surveys.py). The form is a static page on ANOTHER host (office.whitesquarepartners.com) that posts the
    # answers to the self-service program (port 8181, officepresence-self); the results page «Опросы» is admin only.
    # Keys: "enabled" (default true), "allowed_origins" (the pages that may post, e.g. ["https://office.whitesquarepartners.com"]),
    # "rate_limit_per_hour" (30, per address), "trusted_proxies" (addresses of a reverse proxy whose X-Forwarded-For is believed).
    surveys: dict = None
    # Options of the "Сводка дня (Word)" button of the assistants' calendar (server/daily_summary.py);
    # all optional, see _load_daily_summary.
    daily_summary: dict = None
    # The working day: "workday_start" (HH:MM, default 08:30) is where the dashboard's business day begins
    # (local time of each office; packets earlier than that belong to the previous business day), and the
    # "Начало работы" report: "late_after" (HH:MM, default 11:00) — arrival later than this is a late
    # arrival; "systematic_over" (default 10) — more late arrivals in a month than this are marked
    # "Систематические опоздания". See _load_workday.
    workday_start: time = time(8, 30)
    work_start_report: dict = None
    # HR calendar counters (vacation norm / formulas per office, SK and study-leave limits): the "vacation" block
    # of config.json, see server/vacation.py. None = the defaults.
    vacation: object = None


def load_settings(config_path: Path | str = DEFAULT_CONFIG_PATH) -> Settings:
    with open(config_path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    web_secret_key = raw.get("web_secret_key") or ""
    admin_password_hash = raw.get("admin_password_hash") or ""

    timezone_name = raw.get("timezone", "Europe/Moscow")
    office_groups = _load_office_groups(raw)
    _validate_office_timezones(office_groups)
    _validate_office_networks(office_groups)

    users = _load_users(raw, admin_password_hash, list(office_groups.keys()))
    api_tokens = _load_api_tokens(raw, list(office_groups.keys()))
    public_calendar = _load_public_calendar(raw, list(office_groups.keys()))
    daily_summary = _load_daily_summary(raw)
    workday_start, work_start_report = _load_workday(raw)
    vacation = load_rules(raw.get("vacation"))

    return Settings(
        udp_port=int(raw.get("udp_port", 5140)),
        interval_minutes=int(raw.get("interval_minutes", 5)),
        pause_threshold_minutes=int(raw.get("pause_threshold_minutes", 15)),
        shared_secret=raw.get("shared_secret") or None,
        timezone=timezone_name,
        online_threshold_minutes=int(raw.get("online_threshold_minutes", 2 * int(raw.get("interval_minutes", 5)))),
        database_path=raw["database_path"],
        log_file=raw.get("log_file"),
        local_output_folder=raw["local_output_folder"],
        office_groups=office_groups,
        web_host=raw.get("web_host", "0.0.0.0"),
        web_port=int(raw.get("web_port", 8080)),
        web_secret_key=web_secret_key,
        admin_username=raw.get("admin_username", "admin"),
        admin_password_hash=admin_password_hash,
        users=users,
        office_day_min_hours=float(raw.get("office_day_min_hours", 1.0)),
        api_tokens=api_tokens,
        public_calendar=public_calendar,
        public_team=_load_public_team(raw),
        self_vacation=_load_self_vacation(raw),
        surveys=_load_surveys(raw),
        daily_summary=daily_summary,
        workday_start=workday_start,
        work_start_report=work_start_report,
        vacation=vacation,
    )


_VALID_ROLES = ("admin", "assistant", "hr")


def _load_users(raw: dict, legacy_admin_hash: str, office_names: list[str]) -> tuple:
    """Parses config "users" (+ the legacy single admin) into a validated tuple of dicts.
    Raises RuntimeError on a malformed entry, a bad role, an unknown office name or a
    duplicate username (fail fast at startup, same as the other config checks)."""
    users: list[dict] = []
    seen: set[str] = set()
    for entry in raw.get("users") or []:
        if not isinstance(entry, dict):
            raise RuntimeError("config.json: every item of \"users\" must be an object.")
        username = str(entry.get("username") or "").strip()
        password_hash = str(entry.get("password_hash") or "").strip()
        role = str(entry.get("role") or "").strip().lower()
        if not username or not password_hash:
            raise RuntimeError("config.json: every user needs \"username\" and \"password_hash\".")
        if role not in _VALID_ROLES:
            raise RuntimeError(
                f"config.json: user {username!r} has role {role!r}; allowed: {', '.join(_VALID_ROLES)}."
            )
        if username.lower() in seen:
            raise RuntimeError(f"config.json: duplicate username {username!r}.")
        seen.add(username.lower())

        offices = entry.get("offices")
        if offices is None or offices == "*" or role in ("admin", "hr"):
            scope = None
        else:
            if isinstance(offices, str):
                offices = [offices]
            if not isinstance(offices, list) or not offices:
                raise RuntimeError(f"config.json: user {username!r}: \"offices\" must be a non-empty list or \"*\".")
            if "*" in offices:
                scope = None
            else:
                unknown = [o for o in offices if o not in office_names]
                if unknown:
                    raise RuntimeError(
                        f"config.json: user {username!r}: unknown office(s) {unknown}; "
                        f"configured offices: {office_names}."
                    )
                scope = tuple(offices)
        users.append({"username": username, "password_hash": password_hash, "role": role, "offices": scope})

    legacy_name = str(raw.get("admin_username", "admin")).strip()
    if legacy_admin_hash and legacy_name.lower() not in seen:
        users.append({"username": legacy_name, "password_hash": legacy_admin_hash, "role": "admin", "offices": None})
    return tuple(users)


_API_STATUSES = ("vacation", "sick", "trip", "remote", "late", "training")


def _load_api_tokens(raw: dict, office_names: list[str]) -> tuple:
    """Validates config "api_tokens" (fail fast at startup like the other checks)."""
    out: list[dict] = []
    seen: set[str] = set()
    for entry in raw.get("api_tokens") or []:
        if not isinstance(entry, dict):
            raise RuntimeError("config.json: every item of \"api_tokens\" must be an object.")
        name = str(entry.get("name") or "").strip()
        digest = str(entry.get("token_sha256") or "").strip().lower()
        if not name:
            raise RuntimeError("config.json: every api_tokens item needs a \"name\".")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise RuntimeError(
                f"config.json: api token {name!r}: \"token_sha256\" must be 64 hex characters "
                f"(use: python -m server.hash_password --api-token {name})."
            )
        if name.lower() in seen or any(o["token_sha256"] == digest for o in out):
            raise RuntimeError(f"config.json: duplicate api token {name!r}.")
        seen.add(name.lower())
        offices = entry.get("offices")
        if offices is None or offices == "*":
            scope = None
        else:
            if isinstance(offices, str):
                offices = [offices]
            if not isinstance(offices, list) or not offices:
                raise RuntimeError(f"config.json: api token {name!r}: \"offices\" must be a non-empty list or \"*\".")
            if "*" in offices:
                scope = None
            else:
                unknown = [o for o in offices if o not in office_names]
                if unknown:
                    raise RuntimeError(
                        f"config.json: api token {name!r}: unknown office(s) {unknown}; configured offices: {office_names}."
                    )
                scope = tuple(offices)
        statuses = entry.get("statuses")
        if statuses is None:
            statuses = list(_API_STATUSES)
        if not isinstance(statuses, list) or not statuses or any(s not in _API_STATUSES for s in statuses):
            raise RuntimeError(
                f"config.json: api token {name!r}: \"statuses\" must be a non-empty list from {list(_API_STATUSES)}."
            )
        out.append({"name": name, "token_sha256": digest, "offices": scope, "statuses": tuple(statuses)})
    return tuple(out)


def _load_public_calendar(raw: dict, office_names: list[str]) -> dict:
    cfg = raw.get("public_calendar")
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        raise RuntimeError("config.json: \"public_calendar\" must be an object, e.g. {\"enabled\": true}.")
    offices = cfg.get("offices")
    if offices is not None and offices != "*":
        if isinstance(offices, str):
            offices = [offices]
        if not isinstance(offices, list) or not offices:
            raise RuntimeError("config.json: public_calendar.offices must be a non-empty list (or omitted for all offices).")
        unknown = [o for o in offices if o not in office_names]
        if unknown:
            raise RuntimeError(
                f"config.json: public_calendar.offices: unknown office(s) {unknown}; configured offices: {office_names}."
            )
        offices = tuple(offices)
    else:
        offices = None
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "show_sick": bool(cfg.get("show_sick", False)),
        "offices": offices,
    }


def _load_public_team(raw: dict) -> dict:
    cfg = raw.get("public_team")
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        raise RuntimeError("config.json: \"public_team\" must be an object, e.g. {\"enabled\": true}.")
    base = str(cfg.get("base_url") or "").strip().rstrip("/")
    if base and not base.lower().startswith(("http://", "https://")):
        raise RuntimeError("config.json: \"public_team.base_url\" must start with http:// or https://.")
    eo = cfg.get("editor_offices", ["Москва"])
    if not isinstance(eo, list) or not all(isinstance(x, str) and x.strip() for x in eo):
        raise RuntimeError("config.json: \"public_team.editor_offices\" must be a list of office names, e.g. [\"Москва\"].")
    return {"enabled": bool(cfg.get("enabled", True)), "base_url": base, "editor_offices": [x.strip() for x in eo]}


def _load_surveys(raw: dict) -> dict:
    import ipaddress

    cfg = raw.get("surveys")
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        raise RuntimeError("config.json: \"surveys\" must be an object, e.g. {\"allowed_origins\": [\"https://office.example.com\"]}.")
    origins = cfg.get("allowed_origins", [])
    if not isinstance(origins, list) or not all(isinstance(o, str) for o in origins):
        raise RuntimeError("config.json: \"surveys.allowed_origins\" must be a list of strings.")
    clean = []
    for o in origins:
        o = o.strip().rstrip("/").lower()
        if not o.startswith(("http://", "https://")) or "/" in o.split("://", 1)[1]:
            raise RuntimeError("config.json: \"surveys.allowed_origins\" entries look like https://office.example.com (scheme and host, no path).")
        clean.append(o)
    proxies = cfg.get("trusted_proxies", [])
    if not isinstance(proxies, list):
        raise RuntimeError("config.json: \"surveys.trusted_proxies\" must be a list of addresses.")
    for p_ in proxies:
        try:
            ipaddress.ip_network(str(p_), strict=False)
        except ValueError:
            raise RuntimeError(f"config.json: \"surveys.trusted_proxies\": {p_!r} is not an address or network.") from None
    try:
        rate = int(cfg.get("rate_limit_per_hour", 30))
    except (TypeError, ValueError):
        raise RuntimeError("config.json: \"surveys.rate_limit_per_hour\" must be a whole number.") from None
    if not 1 <= rate <= 100000:
        raise RuntimeError("config.json: \"surveys.rate_limit_per_hour\" must be between 1 and 100000.")
    return {"enabled": bool(cfg.get("enabled", True)), "allowed_origins": clean, "rate_limit_per_hour": rate, "trusted_proxies": [str(x) for x in proxies]}


def _load_self_vacation(raw: dict) -> dict:
    cfg = raw.get("self_vacation")
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        raise RuntimeError("config.json: \"self_vacation\" must be an object, e.g. {\"enabled\": true, \"port\": 8181}.")

    def num(key: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(cfg.get(key, default))
        except (TypeError, ValueError):
            raise RuntimeError(f"config.json: \"self_vacation.{key}\" must be a whole number.") from None
        if not lo <= value <= hi:
            raise RuntimeError(f"config.json: \"self_vacation.{key}\" must be between {lo} and {hi}.")
        return value

    return {
        "enabled": bool(cfg.get("enabled", True)),
        "port": num("port", 8181, 1, 65535),
        "identify_window_minutes": num("identify_window_minutes", 60, 5, 1440),
        "max_days": num("max_days", 60, 1, 366),
    }


def _load_daily_summary(raw: dict) -> dict:
    """config.json "daily_summary" (optional): {"planned_days_ahead": 45, "training_suffix": "at the university",
    "office_names_en": {"Москва": "Moscow"}}. An old "mail" block (v5.4, e-mail sending was withdrawn) is ignored."""
    cfg = raw.get("daily_summary")
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        raise RuntimeError("config.json: \"daily_summary\" must be an object.")
    out = {
        "planned_days_ahead": int(cfg.get("planned_days_ahead", 45)),
        "training_suffix": str(cfg.get("training_suffix", "at the university")),
        "office_names_en": dict(cfg.get("office_names_en") or {}),
    }
    if out["planned_days_ahead"] < 1:
        raise RuntimeError("config.json: daily_summary.planned_days_ahead must be a positive number of days.")
    return out


def _parse_hhmm(value, key: str) -> "time":
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise RuntimeError(f"config.json: {key} must be a time like \"08:30\" (got {value!r}).")
    return time(int(m.group(1)), int(m.group(2)))


def _load_workday(raw: dict) -> tuple:
    """config.json: "workday_start": "08:30" and optional "work_start_report": {"late_after": "11:00",
    "systematic_over": 10, "min_packets": 3, "confirm_minutes": 60}.
    min_packets/confirm_minutes: a lone stray packet (somebody touched the mouse) is not an arrival — see server/arrival.py."""
    start = _parse_hhmm(raw.get("workday_start", "08:30"), "workday_start")
    cfg = raw.get("work_start_report")
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        raise RuntimeError("config.json: \"work_start_report\" must be an object.")
    out = {
        "late_after": _parse_hhmm(cfg.get("late_after", "11:00"), "work_start_report.late_after"),
        "systematic_over": int(cfg.get("systematic_over", 10)),
        "min_packets": int(cfg.get("min_packets", 3)),
        "confirm_minutes": int(cfg.get("confirm_minutes", 60)),
    }
    if out["systematic_over"] < 0:
        raise RuntimeError("config.json: work_start_report.systematic_over must be 0 or more.")
    if out["min_packets"] < 1:
        raise RuntimeError("config.json: work_start_report.min_packets must be 1 or more (1 = no check).")
    if out["confirm_minutes"] < 1:
        raise RuntimeError("config.json: work_start_report.confirm_minutes must be 1 or more.")
    return start, out

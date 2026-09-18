"""Loads and validates server/config.json into a plain, typed settings object."""
from __future__ import annotations

import ipaddress
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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


def load_settings(config_path: Path | str = DEFAULT_CONFIG_PATH) -> Settings:
    with open(config_path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    web_secret_key = raw.get("web_secret_key") or ""
    admin_password_hash = raw.get("admin_password_hash") or ""

    timezone_name = raw.get("timezone", "Europe/Moscow")
    office_groups = _load_office_groups(raw)
    _validate_office_timezones(office_groups)
    _validate_office_networks(office_groups)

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
    )

"""Loads and validates server/config.json into a plain, typed settings object."""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

if getattr(sys, "frozen", False):
    # Running as a PyInstaller-frozen exe: __file__ points into the bootloader's
    # temporary extraction folder, not where the exe (and its config.json) actually
    # live — use the exe's own location instead.
    _APP_DIR = Path(sys.executable).resolve().parent
else:
    _APP_DIR = Path(__file__).resolve().parent

DEFAULT_CONFIG_PATH = _APP_DIR / "config.json"

_DEFAULT_OFFICE_GROUPS = {
    "Москва": ["WS-MSK*"],
    "Дубай": ["WS-DXB*"],
    "Гонконг": ["WS-HK*"],
}


def _load_office_groups(raw: dict) -> dict:
    if "office_groups" in raw:
        return {str(name): list(patterns) for name, patterns in raw["office_groups"].items()}
    if "office_host_patterns" in raw:
        # Back-compat with the older flat list (pre office grouping/sorting): no named
        # per-office info in that shape, so everything lands in a single implicit group.
        return {"Офис": list(raw["office_host_patterns"])}
    return dict(_DEFAULT_OFFICE_GROUPS)


@dataclass
class Settings:
    # Heartbeat listener
    udp_port: int
    interval_minutes: int
    pause_threshold_minutes: int
    shared_secret: Optional[str]
    timezone: str
    online_threshold_minutes: int  # how stale a heartbeat can be and still count as "in the office now"

    database_path: str
    log_file: Optional[str]
    local_output_folder: str  # where reports generated from the web UI/CLI are saved
    office_groups: dict  # named office -> glob patterns, e.g. {"Москва": ["WS-MSK*"]}; only matching hosts count as office presence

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

    return Settings(
        udp_port=int(raw.get("udp_port", 5140)),
        interval_minutes=int(raw.get("interval_minutes", 5)),
        pause_threshold_minutes=int(raw.get("pause_threshold_minutes", 15)),
        shared_secret=raw.get("shared_secret") or None,
        timezone=raw.get("timezone", "Europe/Moscow"),
        online_threshold_minutes=int(raw.get("online_threshold_minutes", 2 * int(raw.get("interval_minutes", 5)))),
        database_path=raw["database_path"],
        log_file=raw.get("log_file"),
        local_output_folder=raw["local_output_folder"],
        office_groups=_load_office_groups(raw),
        web_host=raw.get("web_host", "0.0.0.0"),
        web_port=int(raw.get("web_port", 8080)),
        web_secret_key=web_secret_key,
        admin_username=raw.get("admin_username", "admin"),
        admin_password_hash=admin_password_hash,
    )

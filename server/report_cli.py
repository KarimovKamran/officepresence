"""
On-demand report export from the command line.

The web dashboard's /reports page (server/webapp.py) covers this for interactive use;
this is the same thing scriptable — e.g. a cron job that drops a monthly archive copy
somewhere, or a quick one-off from an SSH session. Reuses the exact same
report-building code as the web page, so the two are always computed the same way.

Examples:
    # Last 7 days, saved to local_output_folder from config.json
    python -m server.report_cli

    # A specific date range, saved to a folder of your choice
    python -m server.report_cli --from 2026-09-01 --to 2026-09-08 --output-dir /tmp/out

    # Last 30 days
    python -m server.report_cli --days 30
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server import report  # noqa: E402
from server.attendance_db import AttendanceStore  # noqa: E402
from server.db import PresenceRepository  # noqa: E402
from server.settings import DEFAULT_CONFIG_PATH, load_settings  # noqa: E402


def _parse_local_date(value: str, tz: ZoneInfo) -> datetime:
    naive = datetime.strptime(value, "%Y-%m-%d")
    return naive.replace(tzinfo=tz)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate an OfficePresence report on demand.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    parser.add_argument("--from", dest="date_from", help="Period start, local date, YYYY-MM-DD (inclusive)")
    parser.add_argument("--to", dest="date_to", help="Period end, local date, YYYY-MM-DD (exclusive)")
    parser.add_argument(
        "--days", type=int, default=7, help="If --from/--to are omitted: report the last N days up to now (default 7)"
    )
    parser.add_argument("--output-dir", help="Where to save the report (default: local_output_folder from config.json)")
    args = parser.parse_args()

    settings = load_settings(args.config)
    tz = ZoneInfo(settings.timezone)

    if args.date_from or args.date_to:
        if not (args.date_from and args.date_to):
            parser.error("--from and --to must be given together")
        period_start_utc = _parse_local_date(args.date_from, tz).astimezone(timezone.utc)
        period_end_utc = _parse_local_date(args.date_to, tz).astimezone(timezone.utc)
        if period_end_utc <= period_start_utc:
            parser.error("--to must be after --from")
    else:
        period_end_utc = datetime.now(timezone.utc)
        period_start_utc = period_end_utc - timedelta(days=args.days)

    output_dir = args.output_dir or settings.local_output_folder

    repository = PresenceRepository(
        settings.database_path, office_groups=settings.office_groups, default_timezone=settings.timezone
    )
    handover_store = AttendanceStore(settings.database_path)       # computers handed over to a colleague are not counted here either
    repository.set_ignore_provider(lambda: handover_store.handover_windows(lambda office: ZoneInfo(repository.office_timezone(office))))
    events = repository.get_events(period_start_utc, period_end_utc)
    remote_events = repository.get_remote_events(period_start_utc, period_end_utc)
    other_events = repository.get_other_activity_events(period_start_utc, period_end_utc)
    print(f"Найдено событий за период (офисные компьютеры): {len(events)}")
    print(f"Найдено событий за период (удалённая работа): {len(remote_events)}")
    print(f"Найдено событий за период (прочая активность): {len(other_events)}")

    local_path = report.generate_report(
        events,
        period_start_utc,
        period_end_utc,
        settings.interval_minutes,
        settings.pause_threshold_minutes,
        settings.timezone,
        output_dir,
        other_events=other_events,
        office_lookup=repository.office_group_for_ip,
        office_order=repository.office_group_order(),
        tz_lookup=repository.timezone_for_ip,
        remote_events=remote_events,
        host_office_lookup=repository.remote_home_office_for_host,
        host_tz_lookup=repository.remote_timezone_for_host,
    )
    print(f"Отчёт сохранён: {local_path}")


if __name__ == "__main__":
    main()

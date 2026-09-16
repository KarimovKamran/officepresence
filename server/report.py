"""
Turns the raw heartbeat log into the weekly/on-demand report: total hours per user per
day, plus a period-by-period breakdown (when each continuous stretch of presence
started and ended, and where the pauses in between were).

There is no explicit clock-in/clock-out event — only heartbeats every
`interval_minutes`. So "sessions" are reconstructed from heartbeat density: consecutive
heartbeats from the same user are considered one continuous session as long as the gap
between them doesn't exceed `pause_threshold_minutes` (a little more forgiving than the
interval itself, so a single dropped/delayed packet doesn't get misread as the person
having stepped out). A gap bigger than that is reported as a pause.

A session's displayed end time is its last heartbeat plus one interval: the last
heartbeat only tells us the person was still there *at that moment*, and since the
next one never came, they left sometime in the following interval — using the
interval's midpoint would be more "correct" on average but a plain single-interval
add is simpler to explain in the report and errs on the side the sysadmin using this
data would prefer (undercounting looks like someone left early; overcounting by at
most one interval is the explicitly documented margin of error).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from server.db import PresenceEvent


@dataclass
class Session:
    start: datetime  # local, tz-aware
    end: datetime  # local, tz-aware — last heartbeat + one interval

    @property
    def duration(self) -> timedelta:
        return self.end - self.start


@dataclass
class Pause:
    start: datetime  # = end of the preceding session
    end: datetime  # = start of the following session

    @property
    def duration(self) -> timedelta:
        return self.end - self.start


def _format_hm(td: timedelta) -> str:
    total_minutes = max(0, round(td.total_seconds() / 60))
    return f"{total_minutes // 60}:{total_minutes % 60:02d}"


def build_sessions(
    timestamps: list[datetime], interval_minutes: int, pause_threshold_minutes: int
) -> tuple[list[Session], list[Pause]]:
    """
    timestamps: sorted, local, tz-aware datetimes of heartbeats from one user on one day.
    Returns (sessions, pauses), both in chronological order.
    """
    if not timestamps:
        return [], []

    interval = timedelta(minutes=interval_minutes)
    threshold = timedelta(minutes=pause_threshold_minutes)

    sessions: list[Session] = []
    run_start = timestamps[0]
    run_last = timestamps[0]

    for ts in timestamps[1:]:
        if ts - run_last <= threshold:
            run_last = ts
        else:
            sessions.append(Session(start=run_start, end=run_last + interval))
            run_start = ts
            run_last = ts
    sessions.append(Session(start=run_start, end=run_last + interval))

    pauses = [
        Pause(start=sessions[i].end, end=sessions[i + 1].start) for i in range(len(sessions) - 1)
    ]

    return sessions, pauses


def group_events_by_user_day(
    events: list[PresenceEvent], tz: ZoneInfo
) -> tuple[dict[tuple[str, str], dict[object, list[datetime]]], dict[tuple[str, str], set[str]]]:
    """(domain, user) -> local date -> sorted heartbeat timestamps; plus hosts seen per user."""
    by_user_day: dict[tuple[str, str], dict[object, list[datetime]]] = {}
    hosts_by_user: dict[tuple[str, str], set[str]] = {}

    for evt in events:
        key = (evt.domain, evt.user)
        local_dt = evt.received_at_utc.astimezone(tz)
        day = local_dt.date()
        by_user_day.setdefault(key, {}).setdefault(day, []).append(local_dt)
        hosts_by_user.setdefault(key, set()).add(evt.host)

    for day_map in by_user_day.values():
        for day_list in day_map.values():
            day_list.sort()

    return by_user_day, hosts_by_user


def build_breakdown(
    events: list[PresenceEvent], tz: ZoneInfo, interval_minutes: int, pause_threshold_minutes: int
) -> tuple[dict[tuple[str, str], dict[object, tuple[list[Session], list[Pause]]]], dict[tuple[str, str], set[str]]]:
    """
    (domain, user) -> local date -> (sessions, pauses) for that day, plus hosts seen per
    user. This is the shared core both the .xlsx report and the web dashboard's "hours
    today" figures are built from, so they can never disagree with each other.
    """
    by_user_day, hosts_by_user = group_events_by_user_day(events, tz)

    breakdown: dict[tuple[str, str], dict[object, tuple[list[Session], list[Pause]]]] = {}
    for key, day_map in by_user_day.items():
        breakdown[key] = {}
        for day, timestamps in day_map.items():
            breakdown[key][day] = build_sessions(timestamps, interval_minutes, pause_threshold_minutes)

    return breakdown, hosts_by_user


def group_events_by_user(
    events: list[PresenceEvent], tz: ZoneInfo
) -> tuple[dict[tuple[str, str], list[datetime]], dict[tuple[str, str], set[str]]]:
    """(domain, user) -> sorted heartbeat timestamps; plus hosts seen per user. Unlike
    group_events_by_user_day(), does not bucket by calendar date — for callers that
    already restrict `events` to exactly one logical period of their own (e.g. the
    dashboard's "today" window, which starts at 04:00 local and so can span two calendar
    dates for the couple of hours after midnight)."""
    by_user: dict[tuple[str, str], list[datetime]] = {}
    hosts_by_user: dict[tuple[str, str], set[str]] = {}

    for evt in events:
        key = (evt.domain, evt.user)
        local_dt = evt.received_at_utc.astimezone(tz)
        by_user.setdefault(key, []).append(local_dt)
        hosts_by_user.setdefault(key, set()).add(evt.host)

    for timestamps in by_user.values():
        timestamps.sort()

    return by_user, hosts_by_user


def build_user_sessions(
    events: list[PresenceEvent], tz: ZoneInfo, interval_minutes: int, pause_threshold_minutes: int
) -> tuple[dict[tuple[str, str], tuple[list[Session], list[Pause]]], dict[tuple[str, str], set[str]]]:
    """Like build_breakdown() but without the calendar-day bucketing — see
    group_events_by_user() for when this is the right one to use."""
    by_user, hosts_by_user = group_events_by_user(events, tz)

    sessions_by_user: dict[tuple[str, str], tuple[list[Session], list[Pause]]] = {}
    for key, timestamps in by_user.items():
        sessions_by_user[key] = build_sessions(timestamps, interval_minutes, pause_threshold_minutes)

    return sessions_by_user, hosts_by_user


def daily_total_hours(breakdown: dict, key: tuple[str, str], day) -> float:
    """Total hours for one user on one day, from a breakdown produced by build_breakdown()."""
    sessions, _ = breakdown.get(key, {}).get(day, ([], []))
    total = sum((s.duration for s in sessions), timedelta())
    return round(total.total_seconds() / 3600, 2)


def _enumerate_local_days(period_start_utc: datetime, period_end_utc: datetime, tz: ZoneInfo) -> list:
    start_day = period_start_utc.astimezone(tz).date()
    end_day = (period_end_utc - timedelta(seconds=1)).astimezone(tz).date()
    days = []
    day = start_day
    while day <= end_day:
        days.append(day)
        day += timedelta(days=1)
    return days


def generate_report(
    events: list[PresenceEvent],
    period_start_utc: datetime,
    period_end_utc: datetime,
    interval_minutes: int,
    pause_threshold_minutes: int,
    timezone_name: str,
    output_folder: str,
    other_events: list[PresenceEvent] | None = None,
) -> str:
    """
    Builds the workbook and saves it under output_folder. Returns the saved file's full path.

    `events` must already be restricted to office computers (see PresenceRepository.get_events) —
    this is what "Итоги"/"Периоды"/"Все события" and the office-presence hours are built from.

    `other_events` (optional) are events from everything else — computers not matching
    office_host_patterns (see PresenceRepository.get_other_activity_events). When given
    (even an empty list), an extra "Прочая активность" sheet is added so that activity is
    visible without ever being counted as office presence. Pass None to omit the sheet
    entirely (e.g. for callers that don't distinguish office/other at all).
    """
    tz = ZoneInfo(timezone_name)
    days = _enumerate_local_days(period_start_utc, period_end_utc, tz)
    breakdown, hosts_by_user = build_breakdown(events, tz, interval_minutes, pause_threshold_minutes)

    Path(output_folder).mkdir(parents=True, exist_ok=True)
    file_name = f"OfficePresence_{days[0].isoformat()}_{days[-1].isoformat()}.xlsx"
    full_path = str(Path(output_folder) / file_name)

    workbook = Workbook()
    _build_summary_sheet(workbook, days, breakdown, hosts_by_user)
    _build_periods_sheet(workbook, breakdown)
    _build_raw_events_sheet(workbook, events, tz)
    if other_events is not None:
        _build_other_activity_sheet(workbook, other_events, tz, days, interval_minutes, pause_threshold_minutes)

    workbook.save(full_path)
    return full_path


def _autosize(sheet) -> None:
    for col_cells in sheet.columns:
        length = max((len(str(c.value)) if c.value is not None else 0) for c in col_cells)
        sheet.column_dimensions[get_column_letter(col_cells[0].column)].width = min(60, max(10, length + 2))


def _display_user(key: tuple[str, str]) -> str:
    domain, user = key
    return f"{domain}\\{user}" if domain else user


def _build_summary_sheet(workbook: Workbook, days: list, breakdown: dict, hosts_by_user: dict) -> None:
    sheet = workbook.active
    sheet.title = "Итоги"

    headers = ["Пользователь", "Компьютер(ы)"] + [d.strftime("%d.%m (%a)") for d in days] + ["Итого за период, ч"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)

    for key in sorted(breakdown.keys(), key=lambda k: (k[0], k[1])):
        row = [_display_user(key), ", ".join(sorted(hosts_by_user.get(key, [])))]
        week_total = 0.0
        for day in days:
            day_total = daily_total_hours(breakdown, key, day)
            week_total += day_total
            row.append(day_total)
        row.append(round(week_total, 2))
        sheet.append(row)

    sheet.freeze_panes = "A2"
    _autosize(sheet)


def _build_periods_sheet(workbook: Workbook, breakdown: dict) -> None:
    sheet = workbook.create_sheet("Периоды")
    headers = ["Пользователь", "Дата", "Тип", "Начало", "Конец", "Длительность (ч:мм)", "Длительность, ч"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)

    for key in sorted(breakdown.keys(), key=lambda k: (k[0], k[1])):
        for day in sorted(breakdown[key].keys()):
            sessions, pauses = breakdown[key][day]
            # Interleave sessions and the pauses that follow them, in chronological order.
            timeline: list[tuple[str, Session | Pause]] = []
            for i, s in enumerate(sessions):
                timeline.append(("Работа", s))
                if i < len(pauses):
                    timeline.append(("Перерыв", pauses[i]))

            for kind, item in timeline:
                sheet.append(
                    [
                        _display_user(key),
                        day.strftime("%d.%m.%Y"),
                        kind,
                        item.start.strftime("%H:%M"),
                        item.end.strftime("%H:%M"),
                        _format_hm(item.duration),
                        round(item.duration.total_seconds() / 3600, 2),
                    ]
                )

    sheet.freeze_panes = "A2"
    _autosize(sheet)


def _build_raw_events_sheet(workbook: Workbook, events: list[PresenceEvent], tz: ZoneInfo) -> None:
    sheet = workbook.create_sheet("Все события")
    headers = ["Дата/время (локально)", "Домен", "Пользователь", "Компьютер", "IP-адрес источника"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)

    for evt in sorted(events, key=lambda e: e.received_at_utc):
        local_dt = evt.received_at_utc.astimezone(tz)
        sheet.append([local_dt.strftime("%Y-%m-%d %H:%M:%S"), evt.domain, evt.user, evt.host, evt.source_ip])

    sheet.freeze_panes = "A2"
    _autosize(sheet)


def _build_other_activity_sheet(
    workbook: Workbook,
    other_events: list[PresenceEvent],
    tz: ZoneInfo,
    days: list,
    interval_minutes: int,
    pause_threshold_minutes: int,
) -> None:
    """
    Everything seen from computers NOT matching office_host_patterns — kept entirely
    separate from office-presence hours (a different sheet, never merged into "Итоги"),
    but still visible so nothing simply disappears. Same session/pause reconstruction as
    the office sheets is reused just to give per-day activity totals; these numbers are
    activity-on-that-computer, not "presence in the office".
    """
    sheet = workbook.create_sheet("Прочая активность")
    sheet.append(["Компьютеры, не входящие в список офисных — не считаются присутствием в офисе, показаны здесь справочно."])
    sheet.append([])

    if not other_events:
        sheet.append(["За выбранный период активности на прочих компьютерах не было."])
        _autosize(sheet)
        return

    breakdown, hosts_by_user = build_breakdown(other_events, tz, interval_minutes, pause_threshold_minutes)

    headers = ["Пользователь", "Компьютер(ы)"] + [d.strftime("%d.%m (%a)") for d in days] + ["Итого за период, ч"]
    sheet.append(headers)
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)

    for key in sorted(breakdown.keys(), key=lambda k: (k[0], k[1])):
        row = [_display_user(key), ", ".join(sorted(hosts_by_user.get(key, [])))]
        period_total = 0.0
        for day in days:
            day_total = daily_total_hours(breakdown, key, day)
            period_total += day_total
            row.append(day_total)
        row.append(round(period_total, 2))
        sheet.append(row)

    sheet.append([])
    sheet.append(["Все события (прочие компьютеры)"])
    sheet.append(["Дата/время (локально)", "Домен", "Пользователь", "Компьютер", "IP-адрес источника"])
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)

    for evt in sorted(other_events, key=lambda e: e.received_at_utc):
        local_dt = evt.received_at_utc.astimezone(tz)
        sheet.append([local_dt.strftime("%Y-%m-%d %H:%M:%S"), evt.domain, evt.user, evt.host, evt.source_ip])

    _autosize(sheet)

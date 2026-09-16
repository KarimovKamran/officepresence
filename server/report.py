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

Sessions are grouped per (domain, user, office) — not just per (domain, user) — via the
optional `office_lookup` callable threaded through every grouping function below. This
matters for anyone who might show up on computers in more than one office on the same
day (business travel, a shared/VPN'd-in account): their Moscow presence and their Dubai
presence are kept as separate rows/sessions rather than silently blended into one
continuous-looking block. `events` is always expected to already be restricted to office
computers only (see PresenceRepository.get_events()) — this module never decides that on
its own, it only optionally labels which office each already-office event belongs to.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from server.db import PresenceEvent

OfficeLookup = Optional[Callable[[str], Optional[str]]]
UserKey = tuple  # (domain, user, office) — office is None when no office_lookup was given


def _office_of(host: str, office_lookup: OfficeLookup) -> Optional[str]:
    return office_lookup(host) if office_lookup else None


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
    timestamps: sorted, local, tz-aware datetimes of heartbeats from one user (in one
    office) on one day. Returns (sessions, pauses), both in chronological order.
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
    events: list[PresenceEvent], tz: ZoneInfo, office_lookup: OfficeLookup = None
) -> tuple[dict[UserKey, dict[object, list[datetime]]], dict[UserKey, set[str]]]:
    """(domain, user, office) -> local date -> sorted heartbeat timestamps; plus hosts
    seen per (user, office). `office_lookup(host) -> office name or None` keeps a user's
    activity in different offices on the same day as separate rows/sessions instead of
    merging them; pass None to skip this (office is always None in every key)."""
    by_user_day: dict[UserKey, dict[object, list[datetime]]] = {}
    hosts_by_user: dict[UserKey, set[str]] = {}

    for evt in events:
        key = (evt.domain, evt.user, _office_of(evt.host, office_lookup))
        local_dt = evt.received_at_utc.astimezone(tz)
        day = local_dt.date()
        by_user_day.setdefault(key, {}).setdefault(day, []).append(local_dt)
        hosts_by_user.setdefault(key, set()).add(evt.host)

    for day_map in by_user_day.values():
        for day_list in day_map.values():
            day_list.sort()

    return by_user_day, hosts_by_user


def build_breakdown(
    events: list[PresenceEvent],
    tz: ZoneInfo,
    interval_minutes: int,
    pause_threshold_minutes: int,
    office_lookup: OfficeLookup = None,
) -> tuple[dict[UserKey, dict[object, tuple[list[Session], list[Pause]]]], dict[UserKey, set[str]]]:
    """
    (domain, user, office) -> local date -> (sessions, pauses) for that day, plus hosts
    seen per (user, office). This is the shared core both the .xlsx report and the web
    dashboard's "hours today" figures are built from, so they can never disagree with
    each other.
    """
    by_user_day, hosts_by_user = group_events_by_user_day(events, tz, office_lookup)

    breakdown: dict[UserKey, dict[object, tuple[list[Session], list[Pause]]]] = {}
    for key, day_map in by_user_day.items():
        breakdown[key] = {}
        for day, timestamps in day_map.items():
            breakdown[key][day] = build_sessions(timestamps, interval_minutes, pause_threshold_minutes)

    return breakdown, hosts_by_user


def group_events_by_user(
    events: list[PresenceEvent], tz: ZoneInfo, office_lookup: OfficeLookup = None
) -> tuple[dict[UserKey, list[datetime]], dict[UserKey, set[str]]]:
    """(domain, user, office) -> sorted heartbeat timestamps; plus hosts seen. Unlike
    group_events_by_user_day(), does not bucket by calendar date — for callers that
    already restrict `events` to exactly one logical period of their own (e.g. the
    dashboard's "today" window, which starts at 04:00 local and so can span two calendar
    dates for the couple of hours after midnight)."""
    by_user: dict[UserKey, list[datetime]] = {}
    hosts_by_user: dict[UserKey, set[str]] = {}

    for evt in events:
        key = (evt.domain, evt.user, _office_of(evt.host, office_lookup))
        local_dt = evt.received_at_utc.astimezone(tz)
        by_user.setdefault(key, []).append(local_dt)
        hosts_by_user.setdefault(key, set()).add(evt.host)

    for timestamps in by_user.values():
        timestamps.sort()

    return by_user, hosts_by_user


def build_user_sessions(
    events: list[PresenceEvent],
    tz: ZoneInfo,
    interval_minutes: int,
    pause_threshold_minutes: int,
    office_lookup: OfficeLookup = None,
) -> tuple[dict[UserKey, tuple[list[Session], list[Pause]]], dict[UserKey, set[str]]]:
    """Like build_breakdown() but without the calendar-day bucketing — see
    group_events_by_user() for when this is the right one to use."""
    by_user, hosts_by_user = group_events_by_user(events, tz, office_lookup)

    sessions_by_user: dict[UserKey, tuple[list[Session], list[Pause]]] = {}
    for key, timestamps in by_user.items():
        sessions_by_user[key] = build_sessions(timestamps, interval_minutes, pause_threshold_minutes)

    return sessions_by_user, hosts_by_user


def daily_total_hours(breakdown: dict, key: UserKey, day) -> float:
    """Total hours for one user (in one office) on one day, from a breakdown produced by
    build_breakdown()."""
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


def _office_sort_index(office: Optional[str], office_order: Optional[list]) -> int:
    if office_order and office in office_order:
        return office_order.index(office)
    return len(office_order) if office_order else 0


def _sorted_keys(breakdown_keys, office_order: Optional[list] = None) -> list:
    return sorted(
        breakdown_keys,
        key=lambda k: (_office_sort_index(k[2], office_order), k[2] or "", k[0], k[1]),
    )


def generate_report(
    events: list[PresenceEvent],
    period_start_utc: datetime,
    period_end_utc: datetime,
    interval_minutes: int,
    pause_threshold_minutes: int,
    timezone_name: str,
    output_folder: str,
    other_events: list[PresenceEvent] | None = None,
    office_lookup: OfficeLookup = None,
    office_order: list | None = None,
) -> str:
    """
    Builds the workbook and saves it under output_folder. Returns the saved file's full path.

    `events` must already be restricted to office computers (see PresenceRepository.get_events) —
    this is what "Итоги"/"Периоды"/"Все события" and the office-presence hours are built from.
    Office-presence hours are computed purely from these events (never from `other_events`),
    so time spent on non-office computers is never counted towards them.

    `office_lookup` (typically PresenceRepository.office_group_for_host) labels each event's
    host with its office name; when given, "Итоги"/"Периоды"/"Все события" get an "Офис"
    column and Excel's native filter dropdowns (AutoFilter) on every header row, so the
    file can be filtered by office and/or user directly in Excel. `office_order`
    (typically PresenceRepository.office_group_order()) controls the row order (e.g.
    Москва/Дубай/Гонконг) — omit either to fall back to a single unlabeled group, sorted
    just by user.

    `other_events` (optional) are events from everything else — computers not matching
    the configured office groups (see PresenceRepository.get_other_activity_events). When
    given (even an empty list), an extra "Прочая активность" sheet is added so that
    activity is visible without ever being counted as office presence. Pass None to omit
    the sheet entirely (e.g. for callers that don't distinguish office/other at all).
    """
    tz = ZoneInfo(timezone_name)
    days = _enumerate_local_days(period_start_utc, period_end_utc, tz)
    breakdown, hosts_by_user = build_breakdown(
        events, tz, interval_minutes, pause_threshold_minutes, office_lookup=office_lookup
    )

    Path(output_folder).mkdir(parents=True, exist_ok=True)
    file_name = f"OfficePresence_{days[0].isoformat()}_{days[-1].isoformat()}.xlsx"
    full_path = str(Path(output_folder) / file_name)

    workbook = Workbook()
    _build_summary_sheet(workbook, days, breakdown, hosts_by_user, office_order)
    _build_periods_sheet(workbook, breakdown, office_order)
    _build_raw_events_sheet(workbook, events, tz, office_lookup)
    if other_events is not None:
        _build_other_activity_sheet(workbook, other_events, tz, days, interval_minutes, pause_threshold_minutes)

    workbook.save(full_path)
    return full_path


def _autosize(sheet) -> None:
    for col_cells in sheet.columns:
        length = max((len(str(c.value)) if c.value is not None else 0) for c in col_cells)
        sheet.column_dimensions[get_column_letter(col_cells[0].column)].width = min(60, max(10, length + 2))


def _enable_filters(sheet) -> None:
    """Turns on Excel's native column-header filter dropdowns (AutoFilter) over the
    sheet's whole used range, so any column — office, user, whatever — can be filtered
    directly in Excel without extra setup."""
    if sheet.max_row >= 1 and sheet.max_column >= 1:
        sheet.auto_filter.ref = sheet.dimensions


def _display_user(key: UserKey) -> str:
    domain, user = key[0], key[1]
    return f"{domain}\\{user}" if domain else user


def _office_label(key: UserKey) -> str:
    office = key[2] if len(key) > 2 else None
    return office or "—"


def _build_summary_sheet(workbook: Workbook, days: list, breakdown: dict, hosts_by_user: dict, office_order: list | None = None) -> None:
    sheet = workbook.active
    sheet.title = "Итоги"

    headers = ["Офис", "Пользователь", "Компьютер(ы)"] + [d.strftime("%d.%m (%a)") for d in days] + ["Итого за период, ч"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)

    for key in _sorted_keys(breakdown.keys(), office_order):
        row = [_office_label(key), _display_user(key), ", ".join(sorted(hosts_by_user.get(key, [])))]
        week_total = 0.0
        for day in days:
            day_total = daily_total_hours(breakdown, key, day)
            week_total += day_total
            row.append(day_total)
        row.append(round(week_total, 2))
        sheet.append(row)

    sheet.freeze_panes = "A2"
    _enable_filters(sheet)
    _autosize(sheet)


def _build_periods_sheet(workbook: Workbook, breakdown: dict, office_order: list | None = None) -> None:
    sheet = workbook.create_sheet("Периоды")
    headers = ["Офис", "Пользователь", "Дата", "Тип", "Начало", "Конец", "Длительность (ч:мм)", "Длительность, ч"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)

    for key in _sorted_keys(breakdown.keys(), office_order):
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
                        _office_label(key),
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
    _enable_filters(sheet)
    _autosize(sheet)


def _build_raw_events_sheet(workbook: Workbook, events: list[PresenceEvent], tz: ZoneInfo, office_lookup: OfficeLookup = None) -> None:
    sheet = workbook.create_sheet("Все события")
    headers = ["Дата/время (локально)", "Офис", "Домен", "Пользователь", "Компьютер", "IP-адрес источника"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True)

    for evt in sorted(events, key=lambda e: e.received_at_utc):
        local_dt = evt.received_at_utc.astimezone(tz)
        office = _office_of(evt.host, office_lookup) or "—"
        sheet.append([local_dt.strftime("%Y-%m-%d %H:%M:%S"), office, evt.domain, evt.user, evt.host, evt.source_ip])

    sheet.freeze_panes = "A2"
    _enable_filters(sheet)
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
    Everything seen from computers NOT in a configured office group — kept entirely
    separate from office-presence hours (a different sheet, never merged into "Итоги"),
    but still visible so nothing simply disappears. Same session/pause reconstruction as
    the office sheets is reused just to give per-day activity totals; these numbers are
    activity-on-that-computer, not "presence in the office". There's no office to label
    these with (that's what makes them "other"), so no "Офис" column here.
    """
    sheet = workbook.create_sheet("Прочая активность")
    sheet.append(["Компьютеры, не входящие в список офисных — не считаются присутствием в офисе, показаны здесь справочно."])
    sheet.append([])

    if not other_events:
        sheet.append(["За выбранный период активности на прочих компьютерах не было."])
        _autosize(sheet)
        return

    breakdown, hosts_by_user = build_breakdown(other_events, tz, interval_minutes, pause_threshold_minutes)

    summary_header_row = sheet.max_row + 1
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
    summary_last_row = sheet.max_row

    sheet.append([])
    sheet.append(["Все события (прочие компьютеры)"])
    sheet.append(["Дата/время (локально)", "Домен", "Пользователь", "Компьютер", "IP-адрес источника"])
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)

    for evt in sorted(other_events, key=lambda e: e.received_at_utc):
        local_dt = evt.received_at_utc.astimezone(tz)
        sheet.append([local_dt.strftime("%Y-%m-%d %H:%M:%S"), evt.domain, evt.user, evt.host, evt.source_ip])

    # This sheet holds two separate tables (summary block, then a raw-events block).
    # openpyxl (like Excel itself) only supports one AutoFilter range per sheet, so it
    # goes on the summary block — the one with per-user totals, which is what "filter by
    # user" is mainly useful for here; the raw-events block below it can still be
    # filtered manually in Excel (select the range, Data > Filter) if needed.
    if summary_last_row > summary_header_row:
        sheet.auto_filter.ref = f"A{summary_header_row}:{get_column_letter(sheet.max_column)}{summary_last_row}"

    _autosize(sheet)

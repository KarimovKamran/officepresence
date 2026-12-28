"""
The weekly attendance report (the "Посещаемость офиса в Москве / Дубае / Гонконге" table):
one block per office, one row per employee, a Mon–Fri grid with a status AND the hours
worked next to every day, plus "% посещения" for the week and for the month so far and, next to each of the two, the
worked hours of that period (Mon-Fri; only for those who may see hours).

Where each cell comes from
--------------------------
0. A holiday of the employee's office (marked in the calendar) is printed as "Holiday" and is
   left out of the % columns — except where the assistant explicitly marked that person
   Office or Remote that day (they worked), which is then counted like any other day.
0a. A weekday the office has moved to a day off is printed as "Day off" and, like a weekend, never counts in the %; a Saturday or
   Sunday moved to a working day gets its own column and counts like any weekday (server/workdays.py).
1. A manual mark from the assistant's calendar (Office / Remote / Vacation / Sick / Business
   trip / New) wins over the heartbeats.
2. Otherwise the heartbeats decide: "Office" when at least `office_day_min_hours` hours were
   worked from an office network that day, else "Remote" when there were remote packets (or a
   short office visit with no remote packets — still "Office").
3. Otherwise, for people flagged "no PC" (drivers…), "Office" on a past working day.
4. Otherwise the cell stays empty (no information).
Hours are always real worked hours from heartbeats (office + remote together), whatever the
status says; they are blank when there were none. Reports for OFFICE-LIMITED assistants are built
without the hours (show_hours=False): the columns are not written at all; only the admin and an
assistant without an office limit ("All") get them.

% посещения
-----------
Share of elapsed working days (Mon–Fri with the office's moved days, minus its holidays, up to the employee's "today") whose status is
Office / Vacation / Sick / Business trip / New. Remote and days with no information count as
not attended — exactly the rule that reproduces the existing PDF report. Today is left out of
the count while it still has no information, and days before the employee's start date are
left out entirely. No elapsed days at all -> "—".

A day boundary is the calendar day in the employee's own office timezone.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.formatting.rule import DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties

from server import report
from server.attendance_db import ATTENDED_KINDS, REPORT_LABELS, AttendanceStore, Employee, transliterate
from server.workdays import DayMoves

HOURS_FREE_SUFFIX = "nh"   # file-name marker of the version without the hours column


def scope_slug(offices: Optional[list[str]], all_offices: list[str], show_hours: bool = True) -> str:
    """"" for a report covering every office, otherwise an ASCII suffix naming the offices
    (e.g. "moskva", "dubay-gonkong"), so an office-limited assistant's file can never be
    mistaken for (or fetched as) the all-offices one."""
    if offices is None or set(offices) >= set(all_offices):
        slug = ""
    else:
        slug = "-".join(re.sub(r"[^a-z0-9]+", "", transliterate(o)) or "office" for o in offices)
    if not show_hours:                       # a file without the hours can never be mistaken for the full one
        slug = f"{slug}-{HOURS_FREE_SUFFIX}" if slug else HOURS_FREE_SUFFIX
    return slug


def report_filename(monday: date, slug: str = "") -> str:
    return f"attendance_{monday:%Y-%m-%d}{('_' + slug) if slug else ''}.xlsx"


_DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_MONTH_ABBR_RU = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]


@dataclass
class DayCell:
    status: Optional[str]  # one of attendance_db.KINDS, "holiday", "off", or None = no information
    hours: float
    manual: bool


@dataclass
class PersonRow:
    employee: Employee
    cells: list[DayCell]
    week_pct: Optional[float]  # 0..1, None = nothing to count
    month_pct: Optional[float]
    week_hours: float = 0.0    # worked hours Mon-Fri of the week / Mon-Fri since the 1st of the month (to the printed Friday)
    month_hours: float = 0.0


@dataclass
class OfficeBlock:
    office: str
    rows: list[PersonRow] = field(default_factory=list)


@dataclass
class AttendanceData:
    monday: date
    last_day: date         # the last printed day: Friday, or a Saturday / Sunday moved to a working day
    month_start: date
    month_end: date        # the last day of the month-to-date columns
    days: list[date]       # the printed days
    blocks: list[OfficeBlock]
    holidays: dict = field(default_factory=dict)  # (office, day) -> name, for the printed week only
    moves: DayMoves = field(default_factory=DayMoves)


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _pct(attended: int, counted: int) -> Optional[float]:
    return None if counted == 0 else attended / counted


class DayClassifier:
    """The status and the worked hours of one employee on one day, for a window of days first_day..last_day — the ONE rule
    shared by the weekly report and the monthly one (attendance_month.py), so the two can never disagree.
    Loads the calendar marks, the office holidays and the heartbeats of the window once (one query each)."""

    def __init__(
        self,
        store: AttendanceStore,
        repository,
        employees: list[Employee],
        first_day: date,
        last_day: date,
        *,
        interval_minutes: int,
        pause_threshold_minutes: int,
        office_day_min_hours: float,
    ) -> None:
        self.repository = repository
        self.interval_minutes = interval_minutes
        self.pause_threshold_minutes = pause_threshold_minutes
        self.office_day_min_hours = office_day_min_hours
        self.absences = store.get_absences(first_day, last_day)
        self.holidays = store.get_holidays(first_day, last_day)
        self.moves = store.get_day_moves(first_day, last_day)
        self._tz_cache: dict[str, ZoneInfo] = {}
        login_to_emp = store.login_map()

        # --- heartbeats for the whole window (office + known remote), one query each
        window_from = datetime.combine(first_day - timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        window_to = datetime.combine(last_day + timedelta(days=2), datetime.min.time(), tzinfo=timezone.utc)
        office_events = repository.get_events(window_from, window_to)
        remote_events = repository.get_remote_events(window_from, window_to)

        emp_by_id = {e.id: e for e in employees}
        self.all_ts: dict[tuple[int, date], list[datetime]] = {}
        self.office_ts: dict[tuple[int, date], list[datetime]] = {}
        self.remote_ts: dict[tuple[int, date], list[datetime]] = {}

        def bucket(events, *targets) -> None:
            for evt in events:
                emp_id = login_to_emp.get(((evt.domain or "").strip().lower(), (evt.user or "").strip().lower()))
                if emp_id is None or emp_id not in emp_by_id:
                    continue
                local = evt.received_at_utc.astimezone(self.tz_for(emp_by_id[emp_id]))
                day = local.date()
                if day < first_day or day > last_day:
                    continue
                for target in targets:
                    target.setdefault((emp_id, day), []).append(local)

        bucket(office_events, self.all_ts, self.office_ts)
        bucket(remote_events, self.all_ts, self.remote_ts)
        self._total_cache: dict[tuple[int, date], float] = {}

    def tz_for(self, emp: Employee) -> ZoneInfo:
        if emp.office not in self._tz_cache:
            self._tz_cache[emp.office] = ZoneInfo(self.repository.office_timezone(emp.office))
        return self._tz_cache[emp.office]

    def hours_of(self, timestamps: Optional[list[datetime]]) -> float:
        if not timestamps:
            return 0.0
        sessions, _ = report.build_sessions(sorted(timestamps), self.interval_minutes, self.pause_threshold_minutes)
        return sum((s.duration for s in sessions), timedelta()).total_seconds() / 3600

    def total_hours(self, key: tuple[int, date]) -> float:
        if key not in self._total_cache:
            self._total_cache[key] = self.hours_of(self.all_ts.get(key))
        return self._total_cache[key]

    def hours_sum(self, emp: Employee, start: date, end: date) -> float:
        """Real worked hours (office + remote, whatever the status says) of the weekdays and the moved working days of
        start..end: the same numbers as in the "Часы" cells of the days, so the week column is exactly their sum."""
        total, day = 0.0, start
        while day <= end:
            if day.weekday() < 5 or self.moves.workday(emp.office, day):
                total += self.total_hours((emp.id, day))
            day += timedelta(days=1)
        return total

    def cell(self, emp: Employee, day: date, today: date) -> DayCell:
        key = (emp.id, day)
        total = self.total_hours(key)
        manual = self.absences.get(key)
        if manual in ("office", "remote"):  # explicitly "he/she worked that day": beats a holiday
            return DayCell(manual, total, True)
        if (emp.office, day) in self.holidays:
            return DayCell("holiday", total, False)
        if not self.moves.workday(emp.office, day) and day.weekday() < 5:
            return DayCell("off", total, False)
        if manual:
            return DayCell(manual, total, True)
        if day > today or (emp.start_date and day < emp.start_date):
            return DayCell(None, total, False)
        office_h = self.hours_of(self.office_ts.get(key))
        remote_h = self.hours_of(self.remote_ts.get(key))
        if office_h >= self.office_day_min_hours:
            return DayCell("office", total, False)
        if remote_h > 0:
            return DayCell("remote", total, False)
        if office_h > 0:
            return DayCell("office", total, False)
        if emp.default_status == "office" and self.moves.workday(emp.office, day):
            return DayCell("office", total, False)
        return DayCell(None, total, False)


def compute_attendance(
    store: AttendanceStore,
    repository,
    *,
    interval_minutes: int,
    pause_threshold_minutes: int,
    office_day_min_hours: float,
    week_day: date,
    office_order: list[str],
    now_utc: Optional[datetime] = None,
    offices: Optional[list[str]] = None,
) -> AttendanceData:
    now_utc = now_utc or datetime.now(timezone.utc)
    monday = monday_of(week_day)
    week_days = [monday + timedelta(days=i) for i in range(5)]
    friday, sunday = week_days[-1], monday + timedelta(days=6)
    month_start = date(friday.year, friday.month, 1)
    first_day = min(monday, month_start)

    employees = store.list_employees()
    employees = [e for e in employees if not getattr(e, "no_attendance", False)]  # «только в календарях»
    if offices is not None:  # an office-limited assistant: only their offices' people
        employees = [e for e in employees if e.office in offices]
    days = DayClassifier(
        store, repository, employees, first_day, sunday,
        interval_minutes=interval_minutes, pause_threshold_minutes=pause_threshold_minutes,
        office_day_min_hours=office_day_min_hours,
    )
    holidays = days.holidays
    tz_for, cell_for, hours_sum = days.tz_for, days.cell, days.hours_sum
    # a Saturday / Sunday gets a column when one of the offices works on it (moved working day)
    shown_offices = {e.office for e in employees}
    week_days += [d for d in (friday + timedelta(days=1), sunday) if any(days.moves.workday(o, d) for o in shown_offices)]
    last_day = week_days[-1]
    month_end = last_day if last_day.month == friday.month else friday   # the month-to-date columns stay in one month

    def printed(emp: Employee, day: date, today: date) -> DayCell:
        if day.weekday() >= 5 and not days.moves.workday(emp.office, day):
            return DayCell(None, 0.0, False)      # an ordinary weekend of this office next to another one's working Saturday
        return cell_for(emp, day, today)

    def count(emp: Employee, start: date, end: date, today: date) -> Optional[float]:
        attended = counted = 0
        day = start
        while day <= end:
            if days.moves.workday(emp.office, day) and day <= today and not (emp.start_date and day < emp.start_date):
                status = cell_for(emp, day, today).status
                if status == "holiday":
                    day += timedelta(days=1)
                    continue
                if not (status is None and day == today):
                    counted += 1
                    if status in ATTENDED_KINDS:
                        attended += 1
            day += timedelta(days=1)
        return _pct(attended, counted)

    order_index = {name: i for i, name in enumerate(office_order)}
    blocks: dict[str, OfficeBlock] = {}
    for emp in sorted(employees, key=lambda e: (order_index.get(e.office, len(order_index)), e.sort_order, e.id)):
        today = now_utc.astimezone(tz_for(emp)).date()
        row = PersonRow(
            employee=emp,
            cells=[printed(emp, d, today) for d in week_days],
            week_pct=count(emp, monday, last_day, today),
            month_pct=count(emp, month_start, month_end, today),
            week_hours=hours_sum(emp, monday, last_day),
            month_hours=hours_sum(emp, month_start, month_end),
        )
        blocks.setdefault(emp.office, OfficeBlock(office=emp.office)).rows.append(row)

    ordered = sorted(blocks.values(), key=lambda b: order_index.get(b.office, len(order_index)))
    week_holidays = {k: v for k, v in holidays.items() if k[1] in week_days}
    return AttendanceData(
        monday=monday, last_day=last_day, month_start=month_start, month_end=month_end, days=week_days, blocks=ordered,
        holidays=week_holidays, moves=days.moves,
    )


# ---------------------------------------------------------------------------- .xlsx
_BLUE = "2F5597"
_TEAL = "3B8B8F"
_PURPLE = "7030A0"
_SUBHEAD = "D9E1F2"
_STATUS_FILL = {
    "office": None,
    "remote": "FCE4D6",
    "vacation": "E2EFDA",
    "sick": "FFD9D9",
    "trip": "DDEBF7",
    "new": "EDEDED",
    "holiday": "FFF2CC",
    "off": "E7E6E6",
}
_THIN = Side(style="thin", color="808080")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_WHITE_BOLD = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)

# column layout
_COL_DEP, _COL_N, _COL_JOB, _COL_NAME, _COL_GAP1, _COL_WEEK = 1, 2, 3, 4, 5, 6
# With the hours: week % | week hours | 5 days x (status, hours) | gap | month % | month hours. Without them (office-limited
# assistants): week % | 5 days x status | gap | month % — the hour columns are not in the file at all.


def _range_label(start: date, end: date) -> str:
    if start.month == end.month:
        return f"{start:%d} - {end:%d} {_MONTH_ABBR_RU[end.month - 1]}"
    return f"{start:%d} {_MONTH_ABBR_RU[start.month - 1]} - {end:%d} {_MONTH_ABBR_RU[end.month - 1]}"


def _style_range(ws, row1: int, col1: int, row2: int, col2: int, **kwargs) -> None:
    for r in range(row1, row2 + 1):
        for c in range(col1, col2 + 1):
            cell = ws.cell(row=r, column=c)
            for k, v in kwargs.items():
                setattr(cell, k, v)


def build_workbook(data: AttendanceData, generated_on: date, office_labels: Optional[dict[str, str]] = None,
                   show_hours: bool = True) -> Workbook:
    """show_hours=False (office-limited assistants): the "Часы" columns are not written at all — not hidden, absent
    from the file — so worked hours cannot be recovered from it. Statuses and % посещения are the same."""
    office_labels = office_labels or {}
    n_days = len(data.days)
    dcols = 2 if show_hours else 1                 # columns per day: status [+ hours]
    _COL_WEEKH = _COL_WEEK + 1 if show_hours else None      # the week's hours, right after the week's %
    _COL_DAY0 = _COL_WEEK + (2 if show_hours else 1)
    _COL_GAP2 = _COL_DAY0 + n_days * dcols
    _COL_MONTH = _COL_GAP2 + 1
    _COL_MONTHH = _COL_MONTH + 1 if show_hours else None    # the month's hours, right after the month's %
    _COL_LAST = _COL_MONTHH or _COL_MONTH
    wb = Workbook()
    ws = wb.active
    ws.title = "Посещаемость"
    ws.sheet_view.showGridLines = False

    widths = {_COL_DEP: 6, _COL_N: 5, _COL_JOB: 30, _COL_NAME: 28, _COL_GAP1: 2, _COL_WEEK: 14, _COL_GAP2: 2, _COL_MONTH: 14}
    if show_hours:
        widths[_COL_WEEKH] = 14
        widths[_COL_MONTHH] = 14
    for i in range(n_days):
        widths[_COL_DAY0 + dcols * i] = 14
        if show_hours:
            widths[_COL_DAY0 + dcols * i + 1] = 7
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = w

    week_days = data.days
    ws.cell(row=1, column=1, value=f"Неделя {data.monday:%d.%m} – {data.last_day:%d.%m.%Y}").font = Font(name="Calibri", size=12, bold=True)
    gen = ws.cell(row=1, column=_COL_LAST, value=generated_on.strftime("%d/%m/%Y"))
    gen.alignment = Alignment(horizontal="right")
    row = 3

    for block in data.blocks:
        caption = office_labels.get(block.office) or f"Посещаемость офиса: {block.office}"
        ws.cell(row=row, column=_COL_DEP, value=caption).font = Font(name="Calibri", size=11, bold=True)
        ws.merge_cells(start_row=row, start_column=_COL_DEP, end_row=row, end_column=_COL_NAME)
        c = ws.cell(row=row, column=_COL_DAY0, value="Текущая неделя")
        c.font = Font(name="Calibri", size=11, bold=True)
        c.alignment = _CENTER
        ws.merge_cells(start_row=row, start_column=_COL_DAY0, end_row=row, end_column=_COL_DAY0 + n_days * dcols - 1)
        c = ws.cell(row=row, column=_COL_MONTH, value="С нач. месяца")
        c.font = Font(name="Calibri", size=11, bold=True)
        c.alignment = _CENTER
        if show_hours:
            ws.merge_cells(start_row=row, start_column=_COL_MONTH, end_row=row, end_column=_COL_MONTHH)

        h1, h2 = row + 1, row + 2
        for col, text in ((_COL_DEP, "Dep"), (_COL_N, "N"), (_COL_JOB, "Job Title"), (_COL_NAME, "Employee")):
            ws.cell(row=h1, column=col, value=text)
            ws.merge_cells(start_row=h1, start_column=col, end_row=h2, end_column=col)
            _style_range(ws, h1, col, h2, col, fill=PatternFill("solid", fgColor=_BLUE), font=_WHITE_BOLD, alignment=_CENTER, border=_BORDER)
        ws.cell(row=h1, column=_COL_WEEK, value=f"{_range_label(data.monday, data.last_day)}\n% посещения")
        ws.merge_cells(start_row=h1, start_column=_COL_WEEK, end_row=h2, end_column=_COL_WEEK)
        _style_range(ws, h1, _COL_WEEK, h2, _COL_WEEK, fill=PatternFill("solid", fgColor=_TEAL), font=_WHITE_BOLD, alignment=_CENTER, border=_BORDER)
        ws.cell(row=h1, column=_COL_MONTH, value=f"{_range_label(data.month_start, data.month_end)}\n% посещения")
        ws.merge_cells(start_row=h1, start_column=_COL_MONTH, end_row=h2, end_column=_COL_MONTH)
        _style_range(ws, h1, _COL_MONTH, h2, _COL_MONTH, fill=PatternFill("solid", fgColor=_PURPLE), font=_WHITE_BOLD, alignment=_CENTER, border=_BORDER)
        if show_hours:                                                         # the hours of the week / of the month: same colours as their %
            for col, fill, (a, b) in ((_COL_WEEKH, _TEAL, (data.monday, data.last_day)), (_COL_MONTHH, _PURPLE, (data.month_start, data.month_end))):
                ws.cell(row=h1, column=col, value=f"{_range_label(a, b)}\nотработано, ч")
                ws.merge_cells(start_row=h1, start_column=col, end_row=h2, end_column=col)
                _style_range(ws, h1, col, h2, col, fill=PatternFill("solid", fgColor=fill), font=_WHITE_BOLD, alignment=_CENTER, border=_BORDER)
        for i, d in enumerate(week_days):
            col = _COL_DAY0 + dcols * i
            ws.cell(row=h1, column=col, value=f"{d:%d/%m/%Y}\n{_DAY_NAMES[d.weekday()]}")
            if show_hours:
                ws.merge_cells(start_row=h1, start_column=col, end_row=h1, end_column=col + 1)
            _style_range(ws, h1, col, h1, col + dcols - 1, fill=PatternFill("solid", fgColor=_BLUE), font=_WHITE_BOLD, alignment=_CENTER, border=_BORDER)
            for off, label in enumerate(("Статус", "Часы")[:dcols]):
                ws.cell(row=h2, column=col + off, value=label)
            _style_range(
                ws, h2, col, h2, col + dcols - 1,
                fill=PatternFill("solid", fgColor=_SUBHEAD), font=Font(name="Calibri", size=9, bold=True, color="1F3864"),
                alignment=_CENTER, border=_BORDER,
            )
        ws.row_dimensions[h1].height = 32
        ws.row_dimensions[h2].height = 15

        first_data = h2 + 1
        r = first_data
        for n, person in enumerate(block.rows, start=1):
            emp = person.employee
            for col, value, align in (
                (_COL_N, n, "center"),
                (_COL_JOB, emp.job_title, "center"),
                (_COL_NAME, emp.full_name, "center"),
            ):
                cell = ws.cell(row=r, column=col, value=value)
                cell.alignment = Alignment(horizontal=align, vertical="center")
                cell.border = _BORDER
            for col, pct in ((_COL_WEEK, person.week_pct), (_COL_MONTH, person.month_pct)):
                cell = ws.cell(row=r, column=col, value=pct if pct is not None else "—")
                cell.number_format = "0%"
                cell.font = Font(name="Calibri", size=11, bold=True)
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = _BORDER
            if show_hours:
                for col, hrs in ((_COL_WEEKH, person.week_hours), (_COL_MONTHH, person.month_hours)):
                    cell = ws.cell(row=r, column=col, value=round(hrs, 1))
                    cell.number_format = "0.0"
                    cell.font = Font(name="Calibri", size=11, bold=True)
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.border = _BORDER
            for i, day_cell in enumerate(person.cells):
                col = _COL_DAY0 + dcols * i
                status_cell = ws.cell(row=r, column=col, value=REPORT_LABELS.get(day_cell.status, "") if day_cell.status else "")
                status_cell.alignment = Alignment(horizontal="center", vertical="center")
                status_cell.border = _BORDER
                fill = _STATUS_FILL.get(day_cell.status or "")
                if fill:
                    status_cell.fill = PatternFill("solid", fgColor=fill)
                if show_hours:
                    hours_cell = ws.cell(row=r, column=col + 1, value=round(day_cell.hours, 1) if day_cell.hours >= 0.05 else None)
                    hours_cell.number_format = "0.0"
                    hours_cell.alignment = Alignment(horizontal="center", vertical="center")
                    hours_cell.border = _BORDER
                    if fill:
                        hours_cell.fill = PatternFill("solid", fgColor=fill)
            r += 1
        last_data = r - 1
        holiday_days = sorted((d, name) for (office, d), name in data.holidays.items() if office == block.office)

        # Dep: one merged, rotated cell per run of equal departments
        run_start = first_data
        for idx in range(len(block.rows) + 1):
            dep_now = block.rows[idx].employee.dep if idx < len(block.rows) else None
            dep_start = block.rows[run_start - first_data].employee.dep
            if idx == len(block.rows) or dep_now != dep_start:
                run_end = first_data + idx - 1
                ws.cell(row=run_start, column=_COL_DEP, value=dep_start)
                if run_end > run_start:
                    ws.merge_cells(start_row=run_start, start_column=_COL_DEP, end_row=run_end, end_column=_COL_DEP)
                _style_range(
                    ws, run_start, _COL_DEP, run_end, _COL_DEP,
                    font=Font(name="Calibri", size=11, bold=True), border=_BORDER,
                    alignment=Alignment(horizontal="center", vertical="center", text_rotation=90),
                )
                run_start = run_end + 1

        if block.rows:
            for col in (_COL_WEEK, _COL_MONTH):
                letter = get_column_letter(col)
                ws.conditional_formatting.add(
                    f"{letter}{first_data}:{letter}{last_data}",
                    DataBarRule(start_type="num", start_value=0, end_type="num", end_value=1, color="9DC3E6", showValue=True),
                )
        row = last_data + 2
        lines = [
            "Праздничные дни: " + "; ".join(f"{d:%d.%m} {name}".rstrip() for d, name in holiday_days) if holiday_days else "",
            data.moves.describe(block.office, data.monday, data.last_day),
        ]
        for text in filter(None, lines):
            c = ws.cell(row=row - 1, column=_COL_DEP, value=text)
            c.font = Font(name="Calibri", size=9, italic=True, color="7F6000")
            ws.merge_cells(start_row=row - 1, start_column=_COL_DEP, end_row=row - 1, end_column=_COL_LAST)
            row += 1

    notes = [
        "Статус: ручная отметка ассистента (отпуск, больничный, командировка, удалёнка, офис) важнее данных агента. "
        "Без отметки: Office — если за день набралось не меньше порога часов из офисной сети, Remote — если были пакеты с удалёнки.",
        *(["Часы — фактически отработанное время по данным агента (офис + удалёнка вместе), считается по местному времени офиса сотрудника. "
           "Колонки «отработано, ч» — сумма часов пн–пт и перенесённых рабочих дней за неделю и с начала месяца (по последний день печатаемой недели); "
           "часы в выходные в них не входят, как и в проценты."]
          if show_hours else []),
        "% посещения = доля прошедших рабочих дней (пн–пт с учётом переноса), когда сотрудник не на удалёнке (Office, Vacation, Sick, Business trip, New). "
        "Пустая ячейка — нет данных; в прошедшие дни она считается как отсутствие в офисе. "
        "Holiday — праздник офиса, Day off — выходной по переносу: в расчёт процентов не входят.",
    ]
    for text in notes:
        c = ws.cell(row=row, column=_COL_DEP, value=text)
        c.font = Font(name="Calibri", size=9, italic=True, color="595959")
        c.alignment = Alignment(wrap_text=True, vertical="top")
        ws.merge_cells(start_row=row, start_column=_COL_DEP, end_row=row, end_column=_COL_LAST)
        ws.row_dimensions[row].height = 26
        row += 1

    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    return wb


def generate_attendance_report(
    store: AttendanceStore,
    repository,
    *,
    interval_minutes: int,
    pause_threshold_minutes: int,
    office_day_min_hours: float,
    week_day: date,
    office_order: list[str],
    output_folder: str,
    generated_on: date,
    now_utc: Optional[datetime] = None,
    offices: Optional[list[str]] = None,
    show_hours: bool = True,
) -> Path:
    data = compute_attendance(
        store,
        repository,
        interval_minutes=interval_minutes,
        pause_threshold_minutes=pause_threshold_minutes,
        office_day_min_hours=office_day_min_hours,
        week_day=week_day,
        office_order=office_order,
        now_utc=now_utc,
        offices=offices,
    )
    labels = {
        "Москва": "Посещаемость офиса в Москве",
        "Дубай": "Посещаемость офиса в Дубае",
        "Гонконг": "Посещаемость офиса в Гонконге",
    }
    wb = build_workbook(data, generated_on, labels, show_hours=show_hours)
    folder = Path(output_folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / report_filename(data.monday, scope_slug(offices, office_order, show_hours))
    wb.save(path)
    return path

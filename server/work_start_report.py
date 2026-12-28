"""
"Начало работы": when each employee started the working day, for one month (tab «Отчёты», admin).

An .xlsx matrix — one block per office, one row per employee, one column per day of the month:

* the cell is the time of the person's FIRST (CONFIRMED, see server/arrival.py: a lone stray packet does not count) heartbeat from an office network that day, as the local
  clock of the office where that computer sits (its own timezone, decided by the packet's source IP);
  a day with no office packet stays empty (remote work, vacation, a day off, a computer that was off);
* an arrival later than `late_after` (11:00) on a working day (Mon–Fri with the office's moved days, not a holiday of the
  person's own office) is a late arrival: the cell is highlighted. The comparison is on whole minutes, so 11:00:40 is
  not late and 11:01 is; weekend / holiday visits are shown but never counted;
* the "Опозданий" column counts them; MORE than `systematic_over` (10) late arrivals in the month put the
  mark «Систематические опоздания» in the last column.

Heartbeats are linked to people through the logins on the «Сотрудники» page; employees "only for HR" and
inactive ones are not listed.
"""
from __future__ import annotations

import calendar
import io
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from server.arrival import DEFAULT_MIN_PACKETS, DEFAULT_WINDOW_MINUTES, confirmed_start
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

MARK = "Систематические опоздания"
MONTHS_RU = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
             "Ноябрь", "Декабрь")
DOW_RU = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")

DEFAULTS = {"late_after": time(11, 0), "systematic_over": 10,
            "min_packets": DEFAULT_MIN_PACKETS, "confirm_minutes": DEFAULT_WINDOW_MINUTES}


@dataclass
class PersonRow:
    emp_id: int
    name: str
    job_title: str
    arrivals: dict[date, time] = field(default_factory=dict)   # day -> first office packet (local, to the minute)
    late_days: set[date] = field(default_factory=set)

    @property
    def late_count(self) -> int:
        return len(self.late_days)


@dataclass
class OfficeBlock:
    office: str
    rows: list[PersonRow]
    holidays: set[date]
    days_off: set[date] = field(default_factory=set)   # weekends of the office, its moved days included


@dataclass
class WorkStartData:
    month_start: date
    days: list[date]
    blocks: list[OfficeBlock]
    late_after: time
    systematic_over: int
    min_packets: int = DEFAULT_MIN_PACKETS
    confirm_minutes: int = DEFAULT_WINDOW_MINUTES


def month_bounds(first: date) -> tuple[date, date]:
    first = first.replace(day=1)
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def is_systematic(late_count: int, systematic_over: int) -> bool:
    return late_count > systematic_over


def compute_work_start(
    store,
    repository,
    month: date,
    *,
    offices: Optional[list[str]] = None,
    late_after: time = DEFAULTS["late_after"],
    systematic_over: int = DEFAULTS["systematic_over"],
    min_packets: int = DEFAULTS["min_packets"],
    confirm_minutes: int = DEFAULTS["confirm_minutes"],
) -> WorkStartData:
    first, last = month_bounds(month)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    order = repository.office_group_order() or []
    rank = {o: i for i, o in enumerate(order)}

    employees = [e for e in store.list_employees() if offices is None or e.office in offices]
    employees = [e for e in employees if not getattr(e, "no_attendance", False)]  # «только в календарях»
    employees.sort(key=lambda e: (rank.get(e.office, len(rank)), e.sort_order, e.id))
    by_id = {e.id: e for e in employees}
    rows = {e.id: PersonRow(e.id, e.full_name, e.job_title) for e in employees}
    holidays_all = store.get_holidays(first, last)
    moves = store.get_day_moves(first, last)
    login_to_emp = store.login_map()

    # one query for the month (± a day: the local date of an office can differ from the UTC one)
    lo = datetime.combine(first - timedelta(days=1), time(0), tzinfo=timezone.utc)
    hi = datetime.combine(last + timedelta(days=2), time(0), tzinfo=timezone.utc)
    tz_cache: dict[str, ZoneInfo] = {}
    stamps: dict[tuple[int, date], list[datetime]] = {}
    for evt in repository.get_events(lo, hi):
        emp_id = login_to_emp.get(((evt.domain or "").strip().lower(), (evt.user or "").strip().lower()))
        if emp_id not in by_id:
            continue
        tzname = repository.office_timezone(repository.office_group_for_ip(evt.source_ip))
        tz = tz_cache.setdefault(tzname, ZoneInfo(tzname))
        local = evt.received_at_utc.astimezone(tz)
        if not (first <= local.date() <= last):
            continue
        stamps.setdefault((emp_id, local.date()), []).append(local)

    for (emp_id, day), times in stamps.items():
        times.sort()
        # a lone stray packet (a cleaner touched the mouse) is not an arrival: see server/arrival.py
        start = confirmed_start(times, min_packets, confirm_minutes)
        if start is None:
            continue
        t = start.time().replace(second=0, microsecond=0)
        row = rows[emp_id]
        row.arrivals[day] = t
        emp = by_id[emp_id]
        if moves.workday(emp.office, day) and (emp.office, day) not in holidays_all and t > late_after:
            row.late_days.add(day)

    blocks: list[OfficeBlock] = []
    for office in dict.fromkeys(e.office for e in employees):
        blocks.append(OfficeBlock(
            office,
            [rows[e.id] for e in employees if e.office == office],
            {d for (o, d) in holidays_all if o == office},
            {d for d in days if not moves.workday(office, d)},
        ))
    return WorkStartData(first, days, blocks, late_after, systematic_over, min_packets, confirm_minutes)


# ------------------------------------------------------------------ .xlsx
_FILL_LATE = PatternFill("solid", fgColor="F8CBAD")
_FILL_WEEKEND = PatternFill("solid", fgColor="E7E6E6")
_FILL_HOLIDAY = PatternFill("solid", fgColor="FBE5D6")
_FILL_HEAD = PatternFill("solid", fgColor="1F3864")
_FILL_OFFICE = PatternFill("solid", fgColor="D9E1F2")
_FILL_MARK = PatternFill("solid", fgColor="FF9999")
_THIN = Side(style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def build_workbook(data: WorkStartData, office_titles: Optional[dict[str, str]] = None) -> Workbook:
    wb = Workbook()
    ws = wb.active
    ws.title = "Начало работы"
    n = len(data.days)
    c_name, c_first = 1, 2
    c_count, c_mark = c_first + n, c_first + n + 1

    title = f"Начало работы — {MONTHS_RU[data.month_start.month - 1]} {data.month_start.year}"
    ws.cell(row=1, column=1, value=title).font = Font(bold=True, size=14)
    ws.cell(row=2, column=1, value=(
        f"Время первого пакета из офисной сети за день (местное время офиса). Красным — приход позже "
        f"{data.late_after:%H:%M} в рабочий день. Более {data.systematic_over} опозданий за месяц — «{MARK}». "
        + (f"Одиночные случайные пакеты не считаются: приход подтверждён, если в течение {data.confirm_minutes} мин "
           f"после него пришло не менее {data.min_packets} пакетов." if data.min_packets > 1 else ""))
    ).font = Font(italic=True, color="595959")

    head = 4
    ws.cell(row=head, column=c_name, value="Сотрудник")
    for i, d in enumerate(data.days):
        ws.cell(row=head, column=c_first + i, value=f"{d.day}\n{DOW_RU[d.weekday()]}")
    ws.cell(row=head, column=c_count, value="Опозданий")
    ws.cell(row=head, column=c_mark, value="Отметка")
    for col in range(1, c_mark + 1):
        c = ws.cell(row=head, column=col)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = _FILL_HEAD
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = _BORDER
    ws.row_dimensions[head].height = 32

    r = head + 1
    for block in data.blocks:
        label = (office_titles or {}).get(block.office, block.office)
        for col in range(1, c_mark + 1):
            cell = ws.cell(row=r, column=col)
            cell.fill = _FILL_OFFICE
            cell.border = _BORDER
        ws.cell(row=r, column=1, value=label).font = Font(bold=True)
        r += 1
        for row in block.rows:
            ws.cell(row=r, column=c_name, value=row.name).border = _BORDER
            for i, d in enumerate(data.days):
                cell = ws.cell(row=r, column=c_first + i)
                cell.border = _BORDER
                cell.alignment = Alignment(horizontal="center")
                if d in block.days_off:
                    cell.fill = _FILL_WEEKEND
                elif d in block.holidays:
                    cell.fill = _FILL_HOLIDAY
                t = row.arrivals.get(d)
                if t is not None:
                    cell.value = t
                    cell.number_format = "hh:mm"
                    if d in row.late_days:
                        cell.fill = _FILL_LATE
                        cell.font = Font(bold=True, color="9C0006")
            cnt = ws.cell(row=r, column=c_count, value=row.late_count)
            cnt.alignment = Alignment(horizontal="center")
            cnt.border = _BORDER
            mark = ws.cell(row=r, column=c_mark, value=MARK if is_systematic(row.late_count, data.systematic_over) else None)
            mark.border = _BORDER
            if mark.value:
                mark.fill = _FILL_MARK
                mark.font = Font(bold=True, color="9C0006")
                cnt.font = Font(bold=True, color="9C0006")
                ws.cell(row=r, column=c_name).font = Font(bold=True, color="9C0006")
            r += 1

    ws.column_dimensions["A"].width = 30
    for i in range(n):
        ws.column_dimensions[get_column_letter(c_first + i)].width = 6.5
    ws.column_dimensions[get_column_letter(c_count)].width = 11
    ws.column_dimensions[get_column_letter(c_mark)].width = 28
    ws.freeze_panes = ws.cell(row=head + 1, column=c_first)
    ws.sheet_view.zoomScale = 90
    return wb


def workbook_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

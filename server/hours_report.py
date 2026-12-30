"""
"Отработанные часы, %" — the hours report of the attendance page: per employee, the worked hours as a share of the
norm (5-day week, 8-hour days) by DAYS, WEEKS and MONTHS of a chosen period, drawn with data bars like the % columns
of the weekly attendance report. 100% is the norm, more than 100% is overtime (and is normal).

Hours are the real worked hours from the agent's heartbeats (office + remote together, sessions as in every other
report), by the calendar day of the employee's OFFICE time zone.

The norm
--------
NORM_HOURS (8) hours for every working day (Mon–Fri) EXCEPT: an office holiday, a day marked vacation / sick /
business trip in the calendar, and the days before the employee's start date. Those are printed as their status instead
of a percentage. A holiday or a weekend on which somebody did work is not "exempt" from being counted: the hours are
added to the week's and the month's total, so they show as overtime. A day explicitly marked Office or Remote by an
assistant is a normal working day even on a holiday.
Today and the future are not counted (the day is not over): they are left out of both the hours and the norm of
the week/month totals; the day sheet still shows today's hours so far.

Week % = hours of the week (Mon–Sun, within the period) / (NORM_HOURS × counted working days of it).
Month % — the same for the calendar month (within the period).
"""
from __future__ import annotations

import io
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.formatting.rule import DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties

from server import report
from server.attendance_db import REPORT_LABELS, AttendanceStore, Employee

NORM_HOURS = 8.0
MAX_DAYS = 366            # the longest period
MAX_DAY_COLUMNS = 62      # the day sheet is not built for a longer period (it would be unreadable)
EXEMPT = ("vacation", "sick", "trip")   # calendar marks that take the day out of the norm

_MONTHS_RU = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
_DOW = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


@dataclass
class DayInfo:
    hours: float
    status: Optional[str]     # None = a normal working day; else "holiday" / "vacation" / "sick" / "trip" / "before" / "weekend" / "off" (a weekday moved to a day off)
    counted: bool             # the day is over (before the employee's today) and inside the period
    norm: bool                # it adds NORM_HOURS to the norm (a normal working day that is over)
    future: bool = False      # after the employee's today
    from_office: bool = False   # there are packets from the office network / from outside it (remote) on this day
    from_remote: bool = False
    remote: bool = False      # a Remote day: marked Remote in the calendar, or (no mark) mostly from outside the office network


@dataclass
class PersonHours:
    employee: Employee
    days: dict = field(default_factory=dict)      # date -> DayInfo


@dataclass
class HoursData:
    start: date
    end: date
    people: list                                  # list[PersonHours] in office order
    offices: list                                 # office names in order
    weekend_worked: set = field(default_factory=set)   # weekend days to show: somebody worked, or a moved working day


def compute_hours(
    store: AttendanceStore, repository, *, interval_minutes: int, pause_threshold_minutes: int,
    start: date, end: date, office_order: list, offices: Optional[list] = None, now_utc: Optional[datetime] = None,
    office_day_min_hours: float = 1.0, employee: Optional[Employee] = None,
) -> HoursData:
    """`employee` = only this person (also a hidden one): the same rules, but only their own packets are read."""
    now_utc = now_utc or datetime.now(timezone.utc)
    if end < start:
        start, end = end, start
    if (end - start).days + 1 > MAX_DAYS:
        raise ValueError("Период не может быть длиннее года.")
    employees = [employee] if employee else [e for e in store.list_employees() if offices is None or e.office in offices]
    employees = [e for e in employees if not getattr(e, "no_attendance", False)]  # «только в календарях»
    absences = store.get_absences(start, end)
    holidays = store.get_holidays(start, end)
    moves = store.get_day_moves(start, end)
    login_to_emp = store.login_map()
    emp_by_id = {e.id: e for e in employees}

    window_from = datetime.combine(start - timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    window_to = datetime.combine(end + timedelta(days=2), datetime.min.time(), tzinfo=timezone.utc)
    tz_cache: dict[str, ZoneInfo] = {}

    def tz_for(emp: Employee) -> ZoneInfo:
        if emp.office not in tz_cache:
            tz_cache[emp.office] = ZoneInfo(repository.office_timezone(emp.office))
        return tz_cache[emp.office]

    stamps: dict[tuple[int, date], list[datetime]] = {}
    office_stamps: dict[tuple[int, date], list[datetime]] = {}
    remote_stamps: dict[tuple[int, date], list[datetime]] = {}
    if employee:
        own_events = repository.get_login_events(store.logins_by_employee().get(employee.id, []), window_from, window_to)
        office_events = [evt for evt, kind in own_events if kind == "office"]
        remote_events = [evt for evt, kind in own_events if kind == "remote"]
    else:
        office_events, remote_events = repository.get_events(window_from, window_to), repository.get_remote_events(window_from, window_to)
    for events, own in ((office_events, office_stamps), (remote_events, remote_stamps)):
        for evt in events:
            emp_id = login_to_emp.get(((evt.domain or "").strip().lower(), (evt.user or "").strip().lower()))
            if emp_id is None or emp_id not in emp_by_id:
                continue
            local = evt.received_at_utc.astimezone(tz_for(emp_by_id[emp_id]))
            if start <= local.date() <= end:
                stamps.setdefault((emp_id, local.date()), []).append(local)
                own.setdefault((emp_id, local.date()), []).append(local)

    def hours_of(ts) -> float:
        if not ts:
            return 0.0
        sessions, _ = report.build_sessions(sorted(ts), interval_minutes, pause_threshold_minutes)
        return sum((s.duration for s in sessions), timedelta()).total_seconds() / 3600

    order_index = {n: i for i, n in enumerate(office_order)}
    out = HoursData(start=start, end=end, people=[], offices=[])
    for emp in sorted(employees, key=lambda e: (order_index.get(e.office, len(order_index)), e.sort_order, e.id)):
        today = now_utc.astimezone(tz_for(emp)).date()
        p = PersonHours(emp)
        day = start
        while day <= end:
            h = hours_of(stamps.get((emp.id, day)))
            manual = absences.get((emp.id, day))
            workday = moves.workday(emp.office, day)
            day_off = "off" if day.weekday() < 5 else "weekend"      # what the day is when the office does not work
            over = day < today
            status: Optional[str] = None
            if emp.start_date and day < emp.start_date:
                status = "before"
            elif manual in ("office", "remote"):
                status = None if workday else day_off
            elif (emp.office, day) in holidays:
                status = "holiday"
            elif manual in EXEMPT:
                status = manual
            if status is None and not workday:
                status = day_off
            # Remote — by the same rule as the weekly attendance report: an explicit mark wins; otherwise a day with
            # remote packets whose office-network hours are under the "office day" threshold. Not on vacation / sick /
            # business trip / holiday / before the start date.
            remote = False
            if status in (None, "weekend", "off") and not (emp.start_date and day < emp.start_date):
                if manual == "remote":
                    remote = workday or h >= 0.05
                elif manual is None and day <= today:
                    remote = hours_of(remote_stamps.get((emp.id, day))) > 0 and hours_of(office_stamps.get((emp.id, day))) < office_day_min_hours
            if day.weekday() >= 5 and (workday or (h > 0 and day != today)):
                out.weekend_worked.add(day)
            p.days[day] = DayInfo(hours=h, status=status, counted=over, norm=over and status is None, future=day > today, remote=remote,
                                  from_office=(emp.id, day) in office_stamps, from_remote=(emp.id, day) in remote_stamps)
            day += timedelta(days=1)
        out.people.append(p)
        if emp.office not in out.offices:
            out.offices.append(emp.office)
    return out


# ---------------------------------------------------------------------------- aggregation
def _periods(start: date, end: date, kind: str) -> list[tuple[date, date, str]]:
    """(first, last, label) of the weeks (Mon–Sun) or calendar months touching start..end, clipped to it."""
    out = []
    if kind == "week":
        d = start - timedelta(days=start.weekday())
        while d <= end:
            a, b = max(d, start), min(d + timedelta(days=6), end)
            out.append((a, b, f"{a:%d.%m} – {b:%d.%m}"))
            d += timedelta(days=7)
    else:
        d = date(start.year, start.month, 1)
        while d <= end:
            nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
            a, b = max(d, start), min(nxt - timedelta(days=1), end)
            out.append((a, b, f"{_MONTHS_RU[d.month - 1]} {d.year}"))
            d = nxt
    return out


def aggregate(p: PersonHours, first: date, last: date) -> tuple[float, float]:
    """(hours, norm hours) of first..last: only the days that are over count."""
    hours = norm = 0.0
    d = first
    while d <= last:
        info = p.days.get(d)
        if info and info.counted:
            hours += info.hours
            if info.norm:
                norm += NORM_HOURS
        d += timedelta(days=1)
    return hours, norm


def remote_days(p: PersonHours, first: date, last: date) -> int:
    """How many Remote days (marked in the calendar or detected from the heartbeats, today and planned ones included) first..last has."""
    n, d = 0, first
    while d <= last:
        info = p.days.get(d)
        if info and info.remote:
            n += 1
        d += timedelta(days=1)
    return n


def share(hours: float, norm: float) -> Optional[float]:
    return hours / norm if norm > 0 else None


# ---------------------------------------------------------------------------- .xlsx
_BLUE, _TEAL, _PURPLE, _SUBHEAD = "2F5597", "3B8B8F", "7030A0", "D9E1F2"
_THIN = Side(style="thin", color="808080")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_WHITE_BOLD = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
_CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
_STATUS_FILL = {"vacation": "E2EFDA", "sick": "FFD9D9", "trip": "DDEBF7", "holiday": "FFF2CC", "before": "EDEDED", "off": "E7E6E6", "remote": "FCE4D6"}
_C_OFFICE, _C_DEP, _C_N, _C_JOB, _C_NAME, _C_FIRST = 1, 2, 3, 4, 5, 6
_FONT_V, _FONT_S, _FONT_R = "548235", "C00000", "C55A11"      # percent colours on a vacation / sick day that has hours


def _bar_scale(values: list) -> float:
    """The full width of a data bar: 150% at least, more when somebody worked more (rounded up to 25%)."""
    top = max((v for v in values if v is not None), default=1.0)
    return max(1.5, math.ceil(top * 4) / 4)


def _sheet(wb: Workbook, title: str, data: HoursData, columns: list, office_labels: dict, note: str, first: bool):
    """columns: list of (header, header2, fn(PersonHours) -> (value | text, status | None) [, bars=True]); a value is a
    0..n share or a str (a status label / text). Data bars are drawn on the columns that have bars."""
    ws = wb.active if first else wb.create_sheet()
    ws.title = title
    ws.sheet_view.showGridLines = False
    for col, w in ((_C_OFFICE, 12), (_C_DEP, 8), (_C_N, 5), (_C_JOB, 28), (_C_NAME, 28)):
        ws.column_dimensions[get_column_letter(col)].width = w
    ws.cell(row=1, column=1, value=f"{title}: {data.start:%d.%m.%Y} – {data.end:%d.%m.%Y}. 100% = {NORM_HOURS:g} ч в рабочий день (5-дневная неделя)").font = Font(name="Calibri", size=12, bold=True)
    computed = {id(p): [col[2](p) for col in columns] for p in data.people}
    scale = _bar_scale([v for vals in computed.values() for v, _s in vals if isinstance(v, float)])
    # ONE table per sheet (so that Excel's filter works on all of it): a single header row, the offices follow one
    # another and are told apart by the "Office" column (the filter on it picks an office) and a heavier line.
    hr_ = 3
    heads = [(_C_OFFICE, "Office"), (_C_DEP, "Dep"), (_C_N, "N"), (_C_JOB, "Job Title"), (_C_NAME, "Employee")]
    for col, text in heads:
        c = ws.cell(row=hr_, column=col, value=text)
        c.fill, c.font, c.alignment, c.border = PatternFill("solid", fgColor=_BLUE), _WHITE_BOLD, _CENTER, _BORDER
    for i, spec in enumerate(columns):
        col = _C_FIRST + i
        ws.column_dimensions[get_column_letter(col)].width = 11 if len(columns) > 14 else 15
        c = ws.cell(row=hr_, column=col, value=f"{spec[0]}\n{spec[1]}")
        c.fill, c.font, c.alignment, c.border = PatternFill("solid", fgColor=_BLUE), _WHITE_BOLD, _CENTER, _BORDER
    ws.row_dimensions[hr_].height = 34
    first_data = hr_ + 1
    r = first_data
    heavy = Side(style="medium", color="1F3864")
    for office in data.offices:
        people = [p for p in data.people if p.employee.office == office]
        for n, p in enumerate(people, start=1):
            e = p.employee
            for col, value in ((_C_OFFICE, office), (_C_DEP, e.dep), (_C_N, n), (_C_JOB, e.job_title), (_C_NAME, e.full_name)):
                c = ws.cell(row=r, column=col, value=value)
                c.alignment = Alignment(horizontal="center", vertical="center", text_rotation=0)
                c.border = _BORDER
            for i, (value, status) in enumerate(computed[id(p)]):
                c = ws.cell(row=r, column=_C_FIRST + i)
                if isinstance(value, float) and status == "remote":
                    # a Remote day: "R 100%" in orange on the same peach fill as the weekly attendance report
                    c.value, c.number_format = value, '"R "0%'
                    c.font = Font(name="Calibri", size=11, bold=True, color=_FONT_R)
                elif isinstance(value, float) and status in ("vacation", "sick"):
                    # a vacation / sick day on which the person did work: "V 125%" in green / "S 40%" in red
                    c.value = value
                    c.number_format = '"V "0%' if status == "vacation" else '"S "0%'
                    c.font = Font(name="Calibri", size=11, bold=True, color=_FONT_V if status == "vacation" else _FONT_S)
                elif isinstance(value, float):
                    c.value, c.number_format = value, "0%"
                    c.font = Font(name="Calibri", size=11, bold=True)
                elif isinstance(value, int) and not isinstance(value, bool):
                    c.value = value
                    c.font = Font(name="Calibri", size=11)
                elif isinstance(value, str):
                    c.value = value
                    c.font = Font(name="Calibri", size=9, color="595959")
                else:
                    c.value = "—"
                    c.font = Font(name="Calibri", size=11, color="808080")
                c.alignment = Alignment(horizontal="center", vertical="center")
                c.border = _BORDER
                fill = _STATUS_FILL.get(status or "")
                if fill:
                    c.fill = PatternFill("solid", fgColor=fill)
            if n == 1 and r > first_data:      # a heavier line between the offices
                for col in range(_C_OFFICE, _C_FIRST + len(columns)):
                    c = ws.cell(row=r, column=col)
                    b0 = c.border
                    c.border = Border(left=b0.left, right=b0.right, bottom=b0.bottom, top=heavy)
            r += 1
    last_data = r - 1
    if last_data >= first_data:
        last_col = get_column_letter(_C_FIRST + len(columns) - 1)
        ws.auto_filter.ref = f"A{hr_}:{last_col}{last_data}"
        for i, spec in enumerate(columns):
            letter = get_column_letter(_C_FIRST + i)
            if len(spec) < 4 or spec[3]:
                ws.conditional_formatting.add(
                    f"{letter}{first_data}:{letter}{last_data}",
                    DataBarRule(start_type="num", start_value=0, end_type="num", end_value=scale, color="9DC3E6", showValue=True),
                )
    row = max(last_data, hr_) + 2
    c = ws.cell(row=row, column=_C_OFFICE, value=note)
    c.font = Font(name="Calibri", size=9, italic=True, color="595959")
    c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells(start_row=row, start_column=_C_OFFICE, end_row=row, end_column=min(_C_FIRST + len(columns) - 1, _C_FIRST + 12))
    ws.row_dimensions[row].height = 78
    ws.freeze_panes = ws.cell(row=hr_ + 1, column=_C_FIRST)
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    return ws


def build_workbook(data: HoursData, office_labels: Optional[dict] = None) -> Workbook:
    office_labels = office_labels or {}
    wb = Workbook()
    note_base = (
        "Процент = отработанные часы (по данным агента: офис + удалёнка вместе, по местному времени офиса) / норма. "
        f"Норма — {NORM_HOURS:g} ч за каждый рабочий день (пн–пт с учётом переноса рабочих дней), кроме праздников офиса, дней с отметкой отпуска, больничного или командировки "
        "и дней до даты начала работы (они показаны статусом). Больше 100% — переработка (в т. ч. работа в выходные и праздники), это нормально; "
        "шкала в ячейке — от 0 до максимума листа. Если в день отпуска или больничного человек всё же работал, в ячейке «V 125%» (зелёным) или «S 40%» (красным); эти часы входят в итоги как переработка. Удалённый день — «R 100%» (оранжевым, фон как у Remote в недельном отчёте): отметка «Удалёнка» в календаре или, без отметки, день с пакетами не из офисной сети, где из офиса меньше порога часов; колонка «Удалёнка» — число таких дней за период. Фильтры по колонкам включены (офис — колонка Office). Сегодняшний и будущие дни в итоги не входят (день ещё не закончен)."
    )
    sheets_made = 0
    n_days = (data.end - data.start).days + 1
    if n_days <= MAX_DAY_COLUMNS:
        days = [d for d in (data.start + timedelta(days=i) for i in range(n_days)) if d.weekday() < 5 or d in data.weekend_worked]
        cols = []
        for d in days:
            def fn(p, d=d):
                info = p.days[d]
                if info.status in ("vacation", "sick") and info.hours >= 0.05:
                    return info.hours / NORM_HOURS, info.status          # "V 125%" green / "S 40%" red
                if info.remote:
                    if info.future:
                        return "Remote", "remote"                                   # planned (marked in the calendar), no hours yet
                    return info.hours / NORM_HOURS, "remote"                       # "R 100%"
                if info.status == "off" and info.hours >= 0.05:
                    return info.hours / NORM_HOURS, "off"                          # worked on a moved day off: overtime
                if info.status in _STATUS_FILL:
                    return REPORT_LABELS.get(info.status, info.status.title()) if info.status != "before" else "", info.status
                if info.status == "weekend":
                    return (info.hours / NORM_HOURS, None) if info.hours >= 0.05 else (None, None)
                if info.future:
                    return None, None
                return info.hours / NORM_HOURS, None
            cols.append((f"{d:%d.%m}", _DOW[d.weekday()], fn))

        def total(p):
            h, nrm = aggregate(p, data.start, data.end)
            return share(h, nrm), None
        cols.append(("Итого", "за период", total))
        cols.append(("Удалёнка", "дней за период", lambda p: (remote_days(p, data.start, data.end), None), False))
        _sheet(wb, "По дням", data, cols, office_labels, note_base + " Сегодняшний день на этом листе показан по часам на текущий момент.", first=True)
        sheets_made += 1
    for kind, title, top in (("week", "По неделям", "неделя"), ("month", "По месяцам", "месяц")):
        periods = _periods(data.start, data.end, kind)
        cols = []
        for a, b, label in periods:
            def fn(p, a=a, b=b):
                h, nrm = aggregate(p, a, b)
                return share(h, nrm), None
            cols.append((label, top, fn))

        def tot(p):
            h, nrm = aggregate(p, data.start, data.end)
            return share(h, nrm), None

        def hrs(p):
            h, nrm = aggregate(p, data.start, data.end)
            return f"{h:.0f} / {nrm:.0f} ч", None
        cols.append(("Итого", "за период", tot))
        cols.append(("Часы", "отработано / норма", hrs, False))
        cols.append(("Удалёнка", "дней за период", lambda p: (remote_days(p, data.start, data.end), None), False))
        extra = " Неделя — пн–вс в пределах периода (крайние недели могут быть неполными)." if kind == "week" else " Месяц — календарный месяц в пределах периода."
        _sheet(wb, title, data, cols, office_labels, note_base + extra, first=(sheets_made == 0))
        sheets_made += 1
    return wb


def workbook_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

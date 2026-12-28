"""
The monthly attendance report ("Attendance <Month> <Year>.xlsx"): one block per office — "Посещаемость офиса в Москве /
Дубае / Гонконге" — one row per employee with the NUMBER OF DAYS of the month by status (Office, Remote, Vacation,
B. trip, Sick, New) and "% посещения" for the month, in the layout of the file HR keeps by hand.

Where each day comes from
-------------------------
Exactly the weekly report's rule (attendance_report.DayClassifier): a manual mark from the calendar wins, otherwise the
heartbeats (Office when at least `office_day_min_hours` hours from an office network, else Remote when there were remote
packets), otherwise "Office" for people without a PC. Only working days (Mon–Fri with the office's moved days) that are NOT a
holiday of the employee's office are counted. On top of that, for the month:
  * the working days before the employee's start date are "New" (as HR fills it in by hand);
  * a day with no information at all goes to no column — so the row adds up to less than the working days and the
    person's % is lower, the same "no information = not in the office" rule as in the weekly report.

% посещения = (all the days − Remote) / working days of the office in the month, written as an Excel FORMULA that refers to
the "Рабочие дни" sheet (as in HR's file), so HR can correct the number of working days and the % follows.

A month that is not over yet is counted up to YESTERDAY (today is not over); the title then says "по <date>".
"""
from __future__ import annotations

import calendar as pycalendar
import io
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Optional

from openpyxl import Workbook
from openpyxl.formatting.rule import DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties

from server.attendance_db import AttendanceStore, Employee, transliterate
from server.attendance_report import DayClassifier

MONTHS_RU = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
MONTHS_EN = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]

# The day-count columns, in the order of HR's file.
COLUMNS = (("office", "Office"), ("remote", "Remote"), ("vacation", "Vacation"), ("trip", "B. trip"), ("sick", "Sick"), ("new", "New"))

OFFICE_LABELS = {
    "Москва": "Посещаемость офиса в Москве",
    "Дубай": "Посещаемость офиса в Дубае",
    "Гонконг": "Посещаемость офиса в Гонконге",
}
OFFICE_CODES = {"Москва": "MSK", "Дубай": "UAE", "Гонконг": "HK"}


@dataclass
class MonthRow:
    employee: Employee
    counts: dict[str, int]          # status -> number of working days
    no_info: int = 0                # working days with no information (in no column)


@dataclass
class MonthBlock:
    office: str
    working_days: int
    holidays: list[tuple[date, str]] = field(default_factory=list)
    rows: list[MonthRow] = field(default_factory=list)
    moves_note: str = ""            # the moved working days, "" when there are none


@dataclass
class MonthData:
    year: int
    month: int
    first: date
    last: date                      # the last counted day: the month's end, or yesterday for the running month
    complete: bool
    blocks: list[MonthBlock]


def month_bounds(year: int, month: int, today: date) -> Optional[tuple[date, date, bool]]:
    """(first day, last counted day, month complete?) or None when nothing of the month is over yet."""
    first = date(year, month, 1)
    month_end = date(year, month, pycalendar.monthrange(year, month)[1])
    if month_end < today:
        return first, month_end, True
    last = today - timedelta(days=1)
    return (first, last, False) if last >= first else None


def _working_days(office: str, first: date, last: date, holidays: dict, moves) -> int:
    n, day = 0, first
    while day <= last:
        if moves.workday(office, day) and (office, day) not in holidays:
            n += 1
        day += timedelta(days=1)
    return n


def _dep_grouped(people: list[Employee]) -> list[Employee]:
    """Inside an office: people of one department together (departments in the order they first appear, i.e. by the list
    order of the "Сотрудники" page), so the "Dep" cell can be merged like in HR's file. The order inside a department is kept."""
    pos: dict[str, int] = {}
    for e in people:
        pos.setdefault((e.dep or "").strip(), len(pos))
    return sorted(people, key=lambda e: pos[(e.dep or "").strip()])


def compute_month(
    store: AttendanceStore,
    repository,
    *,
    interval_minutes: int,
    pause_threshold_minutes: int,
    office_day_min_hours: float,
    year: int,
    month: int,
    today: date,
    office_order: list[str],
    offices: Optional[list[str]] = None,
) -> MonthData:
    bounds = month_bounds(year, month, today)
    if bounds is None:
        raise ValueError("month not started")
    first, last, complete = bounds

    employees = store.list_employees()
    employees = [e for e in employees if not getattr(e, "no_attendance", False)]  # «только в календарях»
    if offices is not None:                       # an office-limited assistant: only their offices' people
        employees = [e for e in employees if e.office in offices]
    employees = [e for e in employees if not (e.start_date and e.start_date > last)]   # not hired yet in that month
    days = DayClassifier(
        store, repository, employees, first, last,
        interval_minutes=interval_minutes, pause_threshold_minutes=pause_threshold_minutes,
        office_day_min_hours=office_day_min_hours,
    )
    # "today" for the classifier = the day after the last counted one: every counted day is over.
    after = last + timedelta(days=1)

    order_index = {name: i for i, name in enumerate(office_order)}
    by_office: dict[str, list[Employee]] = {}
    for e in sorted(employees, key=lambda e: (order_index.get(e.office, len(order_index)), e.sort_order, e.id)):
        by_office.setdefault(e.office, []).append(e)

    blocks = []
    for office, people in by_office.items():
        block = MonthBlock(
            office=office,
            working_days=_working_days(office, first, last, days.holidays, days.moves),
            moves_note=days.moves.describe(office, first, last),
            holidays=sorted((d, name) for (o, d), name in days.holidays.items() if o == office and d.weekday() < 5),
        )
        for emp in _dep_grouped(people):
            counts = {k: 0 for k, _ in COLUMNS}
            no_info = 0
            day = first
            while day <= last:
                if days.moves.workday(office, day) and (office, day) not in days.holidays:
                    manual = days.absences.get((emp.id, day))
                    if emp.start_date and day < emp.start_date and not manual:
                        status = "new"                       # not hired yet: "New", as in HR's file
                    else:
                        status = days.cell(emp, day, after).status
                    if status in counts:
                        counts[status] += 1
                    else:
                        no_info += 1
                day += timedelta(days=1)
            block.rows.append(MonthRow(employee=emp, counts=counts, no_info=no_info))
        blocks.append(block)
    blocks.sort(key=lambda b: order_index.get(b.office, len(order_index)))
    return MonthData(year=year, month=month, first=first, last=last, complete=complete, blocks=blocks)


# ---------------------------------------------------------------------------- .xlsx
_HEAD = "2F5597"          # dark blue of the header (HR's file: theme accent, darker 25%)
_TEAL = "3A8D96"          # the "% посещения" header
_BAR = "B4C7E7"
_FONT = "Arial"
_HAIR = Side(style="hair", color="808080")
_THIN = Side(style="thin", color="808080")
_MEDIUM = Side(style="medium", color="404040")
_CELL_BORDER = Border(left=_HAIR, right=_HAIR, top=_HAIR, bottom=_HAIR)
_DAYS_FORMAT = '0;\\-0;"-"'

# columns: A gap | B Dep | C N | D Job Title | E Employee | F gap | G % | H gap | I..N day counts
_C_DEP, _C_N, _C_JOB, _C_NAME, _C_PCT, _C_DAY0 = 2, 3, 4, 5, 7, 9
_DAYS_SHEET = "Рабочие дни"


def month_title(data: MonthData) -> str:
    return f"{MONTHS_RU[data.month - 1]} {data.year}"


def build_workbook(data: MonthData, generated_on: date) -> Workbook:
    wb = Workbook()
    ws = wb.active
    ws.title = "Посещаемость"
    ws.sheet_view.showGridLines = False
    days_ws = wb.create_sheet(_DAYS_SHEET)

    last_col = _C_DAY0 + len(COLUMNS) - 1
    widths = {1: 1.9, _C_DEP: 7.9, _C_N: 4.2, _C_JOB: 27, _C_NAME: 22, 6: 3.9, _C_PCT: 14.3, 8: 4.4}
    for i in range(len(COLUMNS)):
        widths[_C_DAY0 + i] = 11.3
    widths[last_col + 1] = 4.4
    for col, w in widths.items():
        ws.column_dimensions[get_column_letter(col)].width = w

    title = month_title(data)
    if not data.complete:
        title += f" (по {data.last:%d.%m.%Y})"
    c = ws.cell(row=2, column=_C_DEP, value=title)
    c.font = Font(name=_FONT, size=11, bold=True)
    c = ws.cell(row=2, column=last_col - 1, value=generated_on.strftime("%d/%m/%Y"))
    c.font = Font(name=_FONT, size=11)
    c.alignment = Alignment(horizontal="right")

    # "Рабочие дни": one row per office; the % formulas refer to it, so HR can correct a number and the % follow.
    days_ws.column_dimensions["B"].width = 12
    days_ws.column_dimensions["C"].width = 8
    days_ws.column_dimensions["D"].width = 14
    for col, text in ((2, "Офис"), (3, "Код"), (4, "Рабочих дней")):
        h = days_ws.cell(row=2, column=col, value=text)
        h.font = Font(name=_FONT, size=10, bold=True)
    days_ref: dict[str, str] = {}
    for i, block in enumerate(data.blocks):
        r = 3 + i
        days_ws.cell(row=r, column=2, value=block.office).font = Font(name=_FONT, size=10)
        days_ws.cell(row=r, column=3, value=OFFICE_CODES.get(block.office, "")).font = Font(name=_FONT, size=10)
        days_ws.cell(row=r, column=4, value=block.working_days).font = Font(name=_FONT, size=10)
        days_ref[block.office] = f"'{_DAYS_SHEET}'!$D${r}"
    days_ws.cell(row=4 + len(data.blocks), column=2,
                 value=f"Пн–пт {data.first:%d.%m}–{data.last:%d.%m.%Y} без праздников офиса, с учётом переноса рабочих дней.").font = Font(name=_FONT, size=9, italic=True, color="595959")

    head_fill = PatternFill("solid", fgColor=_HEAD)
    head_font = Font(name=_FONT, size=10, bold=True, color="FFFFFF")
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)

    row = 4
    for block in data.blocks:
        c = ws.cell(row=row, column=_C_DEP, value=OFFICE_LABELS.get(block.office) or f"Посещаемость офиса: {block.office}")
        c.font = Font(name=_FONT, size=11, bold=True)
        c = ws.cell(row=row, column=_C_DAY0, value="Кол-во дней")
        c.font = Font(name=_FONT, size=10, bold=True)
        for col in range(_C_DAY0, last_col + 1):
            ws.cell(row=row, column=col).alignment = Alignment(horizontal="centerContinuous", vertical="center")

        h1, h2 = row + 1, row + 2
        headers = [(_C_DEP, "Dep"), (_C_N, "N"), (_C_JOB, "Job Title"), (_C_NAME, "Employee"),
                   (_C_PCT, f"{month_title(data)}\n% посещения")]
        headers += [(_C_DAY0 + i, label) for i, (_, label) in enumerate(COLUMNS)]
        for col, text in headers:
            ws.cell(row=h1, column=col, value=text)
            ws.merge_cells(start_row=h1, start_column=col, end_row=h2, end_column=col)
            fill = PatternFill("solid", fgColor=_TEAL) if col == _C_PCT else head_fill
            for r in (h1, h2):
                cell = ws.cell(row=r, column=col)
                cell.fill, cell.font, cell.alignment, cell.border = fill, head_font, center, _CELL_BORDER
        ws.row_dimensions[h1].height = 15
        ws.row_dimensions[h2].height = 15

        first_data = h2 + 1
        r = first_data
        ref = days_ref[block.office]
        for n, person in enumerate(block.rows, start=1):
            emp = person.employee
            for col, value in ((_C_N, n), (_C_JOB, emp.job_title), (_C_NAME, emp.full_name)):
                cell = ws.cell(row=r, column=col, value=value)
                cell.font = Font(name=_FONT, size=10)
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = _CELL_BORDER
            first_l, last_l = get_column_letter(_C_DAY0), get_column_letter(last_col)
            remote_l = get_column_letter(_C_DAY0 + 1)
            cell = ws.cell(row=r, column=_C_PCT, value=f"=IFERROR((SUM({first_l}{r}:{last_l}{r})-{remote_l}{r})/{ref},\"—\")")
            cell.number_format = "0%"
            cell.font = Font(name=_FONT, size=10, bold=True)
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = _CELL_BORDER
            for i, (kind, _) in enumerate(COLUMNS):
                cell = ws.cell(row=r, column=_C_DAY0 + i, value=person.counts[kind])
                cell.number_format = _DAYS_FORMAT
                cell.font = Font(name=_FONT, size=10)
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = _CELL_BORDER
            ws.row_dimensions[r].height = 15
            r += 1
        last_data = r - 1

        # Dep: one merged, rotated cell per run of equal departments
        run_start = first_data
        for idx in range(len(block.rows) + 1):
            dep_now = (block.rows[idx].employee.dep or "").strip() if idx < len(block.rows) else None
            dep_start = (block.rows[run_start - first_data].employee.dep or "").strip() if block.rows else ""
            if idx == len(block.rows) or dep_now != dep_start:
                run_end = first_data + idx - 1
                if run_end < run_start:
                    break
                ws.cell(row=run_start, column=_C_DEP, value=dep_start or None)
                if run_end > run_start:
                    ws.merge_cells(start_row=run_start, start_column=_C_DEP, end_row=run_end, end_column=_C_DEP)
                for rr in range(run_start, run_end + 1):
                    cell = ws.cell(row=rr, column=_C_DEP)
                    cell.font = Font(name=_FONT, size=10, bold=True)
                    cell.alignment = Alignment(horizontal="center", vertical="center", text_rotation=90)
                    cell.border = Border(left=_HAIR, right=_HAIR,
                                         top=_MEDIUM if rr == run_start else None, bottom=_MEDIUM if rr == run_end else None)
                run_start = run_end + 1

        if block.rows:
            letter = get_column_letter(_C_PCT)
            ws.conditional_formatting.add(
                f"{letter}{first_data}:{letter}{last_data}",
                DataBarRule(start_type="num", start_value=0, end_type="num", end_value=1, color=_BAR, showValue=True),
            )
        row = last_data + 1
        notes = []
        if block.holidays:
            notes.append("Праздничные дни (не входят в рабочие): " + "; ".join(f"{d:%d.%m} {name}".rstrip() for d, name in block.holidays))
        if block.moves_note:
            notes.append(block.moves_note)
        missing = [p for p in block.rows if p.no_info]
        if missing:
            notes.append("Нет данных (дни не попали ни в одну колонку): "
                         + "; ".join(f"{p.employee.full_name.strip()} — {p.no_info}" for p in missing))
        for text in notes:
            c = ws.cell(row=row, column=_C_DEP, value=text)
            c.font = Font(name=_FONT, size=8, italic=True, color="7F6000")
            c.alignment = Alignment(wrap_text=True, vertical="top")
            ws.merge_cells(start_row=row, start_column=_C_DEP, end_row=row, end_column=last_col)
            ws.row_dimensions[row].height = 12 * max(1, len(text) // 150 + 1)
            row += 1
        row += 2

    ws.page_setup.orientation = "portrait"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    return wb


def workbook_bytes(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def filename(year: int, month: int, offices: Optional[list[str]], all_offices: list[str]) -> str:
    """Attendance_September_2026.xlsx (all offices), Attendance_September_2026_moskva.xlsx (an office-limited assistant)."""
    slug = ""
    if offices is not None and not set(offices) >= set(all_offices):
        slug = "-".join(re.sub(r"[^a-z0-9]+", "", transliterate(o)) or "office" for o in offices)
    return f"Attendance_{MONTHS_EN[month - 1]}_{year}{('_' + slug) if slug else ''}.xlsx"

"""
«Часы сотрудника по дням» — блок страницы «Посещаемость»: один сотрудник, выбранный период, по строке на каждый день.

Часы, норма и статусы дней берутся из hours_report.compute_hours, то есть считаются так же, как в отчёте «Отработанные часы, %»:
офис и удалёнка вместе, по местному времени офиса сотрудника, без перерывов. Здесь они только раскладываются по строкам.
Минуты округляются в каждом дне, а итог — сумма показанных строк. Сегодняшний день показан на текущий момент, но в итог и норму
не входит (день не закончен), как и в остальных отчётах.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional

from server import hours_report
from server.attendance_db import UI_LABELS
from server.i18n import t
from server.workdays import MOVE_LABELS

_DOW = {"ru": ("пн", "вт", "ср", "чт", "пт", "сб", "вс"), "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")}


def dow_names(lang: str) -> tuple:
    return _DOW["en" if lang == "en" else "ru"]


@dataclass
class Row:
    day: date
    minutes: Optional[int]    # None — показывать нечего: нерабочий, отсутствие или будущий день без часов
    norm_minutes: int         # 0 — день в норму не входит
    counted: bool             # день закончен и входит в итог
    day_off: bool             # выходной с учётом переноса рабочих дней
    holiday: bool
    where: str                # «Офис», «Удалёнка», «Офис, Удалёнка» или ""
    note: str


@dataclass
class EmployeeHours:
    employee: object
    start: date
    end: date
    has_logins: bool
    rows: list = field(default_factory=list)

    @property
    def total_minutes(self) -> int:
        return sum(r.minutes or 0 for r in self.rows if r.counted)

    @property
    def norm_minutes(self) -> int:
        return sum(r.norm_minutes for r in self.rows)

    @property
    def days_worked(self) -> int:
        return sum(1 for r in self.rows if r.counted and r.minutes)


def hm(minutes: int) -> str:
    return f"{minutes // 60}:{minutes % 60:02d}"


def compute(store, repository, employee, start: date, end: date, *, interval_minutes: int, pause_threshold_minutes: int,
            office_day_min_hours: float, now_utc: Optional[datetime] = None) -> EmployeeHours:
    hours = hours_report.compute_hours(
        store, repository, interval_minutes=interval_minutes, pause_threshold_minutes=pause_threshold_minutes,
        start=start, end=end, office_order=[], now_utc=now_utc, office_day_min_hours=office_day_min_hours, employee=employee,
    )
    marks = store.get_absences(start, end)
    holidays = store.get_holidays(start, end)
    moves = store.get_day_moves(start, end)
    out = EmployeeHours(employee, start, end, bool(store.logins_by_employee().get(employee.id)))
    days = hours.people[0].days if hours.people else {}
    for d in sorted(days):
        info = days[d]
        key = (employee.office, d)
        minutes: Optional[int] = round(info.hours * 60)
        if not minutes and (info.status is not None or info.future):
            minutes = None
        note = []
        if key in holidays:
            note.append(t("Праздник") + (f": {holidays[key]}" if holidays[key] else ""))
        if key in moves:
            note.append(t(MOVE_LABELS[moves[key]]))
        mark = marks.get((employee.id, d))
        if mark:
            note.append(t(UI_LABELS.get(mark, mark)))
        if minutes == 0 and info.counted:
            note.append(t("Нет пакетов из офиса и с удалёнки"))
        if info.status == "before":
            note.append(t("До даты начала работы"))
        if not info.counted and not info.future:
            note.append(t("День ещё не закончен, в итог не входит"))
        where = [t(label) for label, seen in (("Офис", info.from_office), ("Удалёнка", info.from_remote)) if seen]
        out.rows.append(Row(
            day=d, minutes=minutes, norm_minutes=round(hours_report.NORM_HOURS * 60) if info.norm else 0, counted=info.counted,
            day_off=not moves.workday(employee.office, d), holiday=key in holidays, where=", ".join(where), note="; ".join(note),
        ))
    return out


def build_workbook(data: EmployeeHours, lang: str = "ru") -> bytes:
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.properties import PageSetupProperties

    def put(row: int, col: int, value, **style):
        cell = ws.cell(row=row, column=col)
        if isinstance(value, str):
            cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
            cell.data_type = "s"      # имя или праздник, начинающиеся с «=», — текст, а не формула
        else:
            cell.value = value
        for name, v in style.items():
            setattr(cell, name, v)
        return cell

    wb = Workbook()
    ws = wb.active
    ws.title = t("Часы по дням")
    emp = data.employee
    put(1, 1, f"{t('Отработанные часы')}: {emp.full_name}", font=Font(bold=True, size=13))
    put(2, 1, " · ".join(x for x in (emp.office, emp.job_title, f"{data.start:%d.%m.%Y} – {data.end:%d.%m.%Y}") if x))
    put(3, 1, t("Офис и удалёнка вместе, без перерывов, по местному времени офиса. Норма — 8 ч в рабочий день, кроме праздников, отпуска, больничного и командировки. Сегодняшний день в итог не входит."),
        font=Font(italic=True, size=9, color="595959"), alignment=Alignment(wrap_text=True, vertical="top"))
    ws.merge_cells("A3:G3")
    ws.row_dimensions[3].height = 28
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    head_row = 5
    heads = [t("Дата"), t("День"), t("Отработано, ч:мин"), t("Отработано, часов"), t("Норма, часов"), t("Откуда"), t("Примечание")]
    for c, h in enumerate(heads, 1):
        put(head_row, c, h, font=Font(bold=True, color="FFFFFF"), fill=PatternFill("solid", fgColor="1F3864"), alignment=center, border=border)
    ws.row_dimensions[head_row].height = 32
    grey, pink = PatternFill("solid", fgColor="E7E6E6"), PatternFill("solid", fgColor="FBE5D6")
    formats = {1: "dd.mm.yyyy", 3: "[h]:mm", 4: "0.00", 5: "0"}
    dow = dow_names(lang)

    def line(row: int, values: list, fill=None, bold: bool = False):
        for c, v in enumerate(values, 1):
            cell = put(row, c, v, border=border, font=Font(bold=bold))
            if c in formats:
                cell.number_format = formats[c]
            if c <= 5:
                cell.alignment = Alignment(horizontal="center")
            if fill:
                cell.fill = fill

    r = head_row
    for x in data.rows:
        r += 1
        worked = x.minutes is not None
        line(r, [x.day, dow[x.day.weekday()], x.minutes / 1440 if worked else None, round(x.minutes / 60, 2) if worked else None,
                 x.norm_minutes / 60 if x.norm_minutes else None, x.where or None, x.note or None],
             fill=pink if x.holiday else (grey if x.day_off else None))
    ws.auto_filter.ref = f"A{head_row}:{get_column_letter(len(heads))}{max(r, head_row + 1)}"
    line(r + 1, [t("Итого"), None, data.total_minutes / 1440, round(data.total_minutes / 60, 2), data.norm_minutes / 60, None, None],
         fill=PatternFill("solid", fgColor="D9E1F2"), bold=True)
    for c, w in enumerate([13, 7, 17, 17, 11, 20, 48], 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.freeze_panes = ws.cell(row=head_row + 1, column=1)
    ws.print_title_rows = f"{head_row}:{head_row}"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

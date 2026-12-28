"""
Страница администратора «Первый и последний пакет» (/packets, v5.46).

Выбираются сотрудник и период; по каждому дню показываются:
  * первый пакет по правилу одного часа — как «Приход» в отчёте «Начало работы» (server/arrival.py): первый пакет,
    после которого (включая его) в течение confirm_minutes (60) пришло не меньше min_packets (3) пакетов. Одиночный
    «случайный» пакет (уборщица задела мышь) за начало дня не считается. Настройки те же, что у отчёта
    (config.json, "work_start_report");
  * последний пакет за день;
  * откуда пришли эти пакеты (офис / удалёнка / прочее), компьютер, время между первым и последним, число пакетов;
  * самый первый «сырой» пакет — если он раньше первого по правилу часа (для справки).
Учитываются все пакеты всех логинов сотрудника: из офиса, с удалёнки и прочие. Время местное: офисный пакет — по часовому
поясу офиса, откуда он пришёл; удалёнка — по офису ноутбука; прочие — по офису сотрудника. Периоды «компьютер передан
коллеге» (карточка сотрудника) не учитываются, как и во всех отчётах.
Выгрузка: /packets/export.xlsx с теми же параметрами. Только для роли admin. База не меняется.
"""
from __future__ import annotations

import io
from urllib.parse import quote
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from flask import make_response, redirect, render_template, request, session, url_for

from server.arrival import DEFAULT_MIN_PACKETS, DEFAULT_WINDOW_MINUTES, confirmed_start
from server.i18n import current_lang, t

MAX_DAYS = 400          # самый длинный период за один раз
_DOW_RU = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_DOW_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_KIND = {"office": "Офис", "remote": "Удалёнка", "other": "Прочее"}


@dataclass
class Pkt:
    local: datetime
    kind: str        # office / remote / other
    office: str
    host: str
    ip: str
    login: str


@dataclass
class DayRow:
    day: date
    weekend: bool                   # нерабочий день недели офиса, с учётом переноса
    holiday: Optional[str]          # название праздника ("" — без названия), None — не праздник
    count: int = 0
    first: Optional[Pkt] = None     # по правилу одного часа
    last: Optional[Pkt] = None
    raw_first: Optional[Pkt] = None  # самый первый пакет, если он раньше `first` (или `first` не подтверждён)

    @property
    def span_minutes(self) -> Optional[int]:
        if not (self.first and self.last):
            return None
        return max(0, int((self.last.local - self.first.local).total_seconds() // 60))


@dataclass
class PacketsData:
    employee: object
    logins: list
    d_from: date
    d_to: date
    days: list = field(default_factory=list)
    min_packets: int = DEFAULT_MIN_PACKETS
    window: int = DEFAULT_WINDOW_MINUTES

    @property
    def days_with_packets(self) -> int:
        return sum(1 for d in self.days if d.count)

    @property
    def days_confirmed(self) -> int:
        return sum(1 for d in self.days if d.first)


def compute(store, repository, settings, employee, d_from: date, d_to: date) -> PacketsData:
    wsr = settings.work_start_report or {}
    min_packets = int(wsr.get("min_packets", DEFAULT_MIN_PACKETS))
    window = int(wsr.get("confirm_minutes", DEFAULT_WINDOW_MINUTES))
    logins = store.logins_by_employee().get(employee.id, [])
    data = PacketsData(employee, logins, d_from, d_to, min_packets=min_packets, window=window)

    holidays = store.get_holidays(d_from, d_to)
    moves = store.get_day_moves(d_from, d_to)
    by_day: dict[date, list[Pkt]] = {}
    if logins:
        tzc: dict[str, ZoneInfo] = {}
        own_tz = repository.office_timezone(employee.office)
        lo = datetime.combine(d_from - timedelta(days=1), time(0), tzinfo=timezone.utc)
        hi = datetime.combine(d_to + timedelta(days=2), time(0), tzinfo=timezone.utc)
        for evt, kind in repository.get_login_events(logins, lo, hi):
            if kind == "office":
                office = repository.office_group_for_ip(evt.source_ip) or ""
                tzname = repository.office_timezone(office or None)
            elif kind == "remote":
                office = repository.remote_home_office_for_host(evt.host) or ""
                tzname = repository.office_timezone(office or None)
            else:
                office, tzname = "", own_tz
            local = evt.received_at_utc.astimezone(tzc.setdefault(tzname, ZoneInfo(tzname)))
            if not (d_from <= local.date() <= d_to):
                continue
            login = f"{evt.domain}\\{evt.user}" if evt.domain else evt.user
            by_day.setdefault(local.date(), []).append(Pkt(local, kind, office, evt.host, evt.source_ip, login))

    d = d_from
    while d <= d_to:
        row = DayRow(d, not moves.workday(employee.office, d), holidays.get((employee.office, d)))
        pk = sorted(by_day.get(d, []), key=lambda p: p.local)
        if pk:
            row.count = len(pk)
            row.last = pk[-1]
            start = confirmed_start([p.local for p in pk], min_packets, window)
            if start is not None:
                row.first = next(p for p in pk if p.local == start)
            if row.first is None or pk[0].local < row.first.local:
                row.raw_first = pk[0]
        data.days.append(row)
        d += timedelta(days=1)
    return data


def _hm(minutes: Optional[int]) -> str:
    return "" if minutes is None else f"{minutes // 60}:{minutes % 60:02d}"


def build_workbook(data: PacketsData, lang: str = "ru"):
    from openpyxl import Workbook
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    def clean(v):
        return ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v

    dow = _DOW_EN if lang == "en" else _DOW_RU
    wb = Workbook()
    ws = wb.active
    ws.title = t("Первый и последний пакет")[:31]
    emp = data.employee
    ws.cell(row=1, column=1, value=clean(f"{t('Первый и последний пакет')}: {emp.full_name} — "
                                         f"{data.d_from:%d.%m.%Y} – {data.d_to:%d.%m.%Y}")).font = Font(bold=True, size=13)
    logins = ", ".join(f"{d}\\{u}" if d else u for d, u in data.logins) or "—"
    ws.cell(row=2, column=1, value=clean(t(
        "Офис: {office}. Логины: {logins}. Первый пакет — по правилу одного часа: первый пакет, после которого в течение {w} мин "
        "пришло не меньше {n} пакетов (как «Приход» в отчёте «Начало работы»). Время местное.",
        office=emp.office or "—", logins=logins, w=data.window, n=data.min_packets))).font = Font(italic=True, color="595959")
    ws.cell(row=3, column=1, value=t("Дней с пакетами: {a}, из них с подтверждённым первым пакетом: {b}.",
                                     a=data.days_with_packets, b=data.days_confirmed)).font = Font(italic=True, color="595959")
    heads = [t("Дата"), t("День"), t("Первый пакет (правило часа)"), t("Откуда"), t("Компьютер"),
             t("Последний пакет"), t("Откуда"), t("Компьютер"), t("Между первым и последним"), t("Пакетов за день"),
             t("Самый первый пакет"), t("Примечание")]
    thin = Side(style="thin", color="BFBFBF")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hr = 5
    for c, h in enumerate(heads, 1):
        cell = ws.cell(row=hr, column=c, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F3864")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    weekend = PatternFill("solid", fgColor="E7E6E6")
    holiday = PatternFill("solid", fgColor="FBE5D6")
    unconfirmed = PatternFill("solid", fgColor="FFF2CC")

    def where(p: Optional[Pkt]) -> str:
        if not p:
            return ""
        return t(_KIND[p.kind]) + (f" · {p.office}" if p.office else "")

    for i, d in enumerate(data.days):
        r = hr + 1 + i
        note = []
        if d.holiday is not None:
            note.append(t("Праздник") + (f": {d.holiday}" if d.holiday else ""))
        if d.count and not d.first:
            note.append(t("Только случайные пакеты — правило часа не выполнено"))
        if not d.count:
            note.append(t("Нет пакетов"))
        vals = [d.day, dow[d.day.weekday()],
                d.first.local.time().replace(microsecond=0) if d.first else None, where(d.first), d.first.host if d.first else None,
                d.last.local.time().replace(microsecond=0) if d.last else None, where(d.last), d.last.host if d.last else None,
                _hm(d.span_minutes) or None, d.count or None,
                d.raw_first.local.time().replace(microsecond=0) if d.raw_first else None, "; ".join(note) or None]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(row=r, column=c, value=clean(v))
            cell.border = border
            if c == 1:
                cell.number_format = "dd.mm.yyyy"
            elif c in (3, 6, 11):
                cell.number_format = "hh:mm:ss"
                cell.alignment = Alignment(horizontal="center")
            elif c in (2, 9, 10):
                cell.alignment = Alignment(horizontal="center")
            if d.holiday is not None:
                cell.fill = holiday
            elif d.weekend:
                cell.fill = weekend
            elif d.count and not d.first:
                cell.fill = unconfirmed
    for c, w in enumerate([12, 6, 14, 20, 18, 14, 20, 18, 12, 10, 14, 40], 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.row_dimensions[hr].height = 32
    ws.freeze_panes = ws.cell(row=hr + 1, column=3)
    ws.auto_filter.ref = f"A{hr}:{get_column_letter(len(heads))}{hr + max(1, len(data.days))}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def register_packets_routes(app, *, settings, repository, store, admin_required) -> None:
    tz = ZoneInfo(settings.timezone)

    def _params():
        """(employees, employee or None, d_from, d_to, error or None) из ?emp=&from=&to=."""
        employees = store.list_employees(include_inactive=True)
        employees.sort(key=lambda e: (not e.active, e.full_name.lower()))
        today = datetime.now(tz).date()
        error = None
        try:
            d_from = date.fromisoformat(request.args.get("from") or today.replace(day=1).isoformat())
            d_to = date.fromisoformat(request.args.get("to") or today.isoformat())
        except ValueError:
            d_from, d_to, error = today.replace(day=1), today, t("Неверная дата.")
        if d_to < d_from:
            d_from, d_to = d_to, d_from
        if (d_to - d_from).days + 1 > MAX_DAYS:
            d_from = d_to - timedelta(days=MAX_DAYS - 1)
            error = t("Период сокращён до {n} дней.", n=MAX_DAYS)
        emp = None
        try:
            emp_id = int(request.args.get("emp") or 0)
        except ValueError:
            emp_id = 0
        if emp_id:
            emp = next((e for e in employees if e.id == emp_id), None)
        return employees, emp, d_from, d_to, error

    @app.get("/packets")
    @admin_required
    def packets_page():
        employees, emp, d_from, d_to, error = _params()
        data = compute(store, repository, settings, emp, d_from, d_to) if emp else None
        today = datetime.now(tz).date()
        month_start = today.replace(day=1)
        prev_end = month_start - timedelta(days=1)
        presets = [
            (t("Этот месяц"), month_start, today),
            (t("Прошлый месяц"), prev_end.replace(day=1), prev_end),
            (t("Последние 30 дней"), today - timedelta(days=29), today),
            (t("С начала года"), today.replace(month=1, day=1), today),
        ]
        return render_template("packets.html", employees=employees, emp=emp, data=data, error=error,
                               d_from=d_from.isoformat(), d_to=d_to.isoformat(), presets=presets,
                               kinds=_KIND, hm=_hm, dow=_DOW_EN if current_lang() == "en" else _DOW_RU)

    @app.get("/packets/export.xlsx")
    @admin_required
    def packets_export():
        employees, emp, d_from, d_to, _ = _params()
        if not emp:
            return redirect(url_for("packets_page"))
        data = compute(store, repository, settings, emp, d_from, d_to)
        body = build_workbook(data, current_lang())
        store.audit(session.get("username", "?"), "packets-export", f"{emp.full_name}: {d_from:%d.%m.%Y}–{d_to:%d.%m.%Y}")
        period = f"{d_from:%Y-%m-%d}_{d_to:%Y-%m-%d}"
        nice = "_".join(emp.full_name.split()[:2]) or str(emp.id)
        fname = f"Packets_{emp.id}_{period}.xlsx"
        resp = make_response(body)
        resp.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        resp.headers["Content-Disposition"] = (f'attachment; filename="{fname}"; '
                                                   f"filename*=UTF-8''{quote(f'Пакеты_{nice}_{period}.xlsx')}")
        resp.headers["Cache-Control"] = "no-store"
        return resp

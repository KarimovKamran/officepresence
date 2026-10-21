"""
The HR calendar (/hr): a year view that does what the HR "Vacation Calendar" Excel sheet does —
one row per person, one column per day of the year, a code in each cell (V, PV, SL, UL, S, RW, BT,
B), "Days taken" / "Days till year end" next to the name and a total after every month — but
stored in the same database as the assistants' calendar.

Who: the "hr" role (this page only) and admin. Everyone else gets 403.

Statuses
--------
V (vacation), S (sick), RW (remote) and BT (business trip) are the SAME marks the assistants' calendar
uses: what HR enters shows up there and in the reports, and the other way round. PV (planned
vacation), PV awaiting approval, SL (study leave) and UL (unpaid leave) exist only here; everybody else
sees them as plain "vacation" (AttendanceStore.get_absences) — the assistants' calendar, the reports,
the public calendar and the status API gain no new statuses.
B (bank holiday) is the office holiday of the person's office (att_holidays), the same table the
assistants edit.

Counting (as in the sheet): "Days taken" is the number of V marks of the year, calendar days (weekends inside
a vacation are counted, as in the sheet). A cell shows its mark; a holiday without a mark shows B. When HR
marks vacation (V, PV) over a range, the office holidays inside it are skipped, like a person typing V around
the B cells. "Days till year end" is typed in by HR (the sheet had it as a plain number).
"""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from flask import abort, jsonify, redirect, render_template, request, send_file, session, url_for

from server.attendance_db import HR_CODES, HR_PALETTE, HR_UI_LABELS, AttendanceStore
from server.i18n import current_lang, t

# Fills copied from the Excel legend (theme colours resolved to RGB).
HR_FILLS = {
    "vacation": "E2F0D9",
    "pv": "E2F0D9",
    "pvw": "E2F0D9",
    "sl": "AEAAAA",
    "ul": "FFFF00",
    "sick": "F4B183",
    "remote": "BDD7EE",
    "trip": "8497B0",
    "holiday": "FBE5D6",
    "weekend": "D9D9D9",
}
HR_SKIP_HOLIDAY_KINDS = ("vacation", "pv", "pvw")  # a vacation range does not cover the office's holidays
MONTHS_EN = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


def _int_or_none(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def counted_days(marks: dict[date, str], year: int) -> dict[str, int]:
    """V and planned (PV + PV-awaiting) marks of `year`."""
    v = pv = 0
    for d, kind in marks.items():
        if d.year != year:
            continue
        if kind == "vacation":
            v += 1
        elif kind in ("pv", "pvw"):
            pv += 1
    return {"v": v, "pv": pv}


def register_hr_routes(app, *, settings, repository, store: AttendanceStore) -> None:
    tz = ZoneInfo(settings.timezone)

    def hr_required(view):
        import functools

        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("logged_in"):
                return redirect(url_for("login", next=request.path))
            if session.get("role") not in ("admin", "hr"):
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    def today_local() -> date:
        return datetime.now(tz).date()

    def office_names() -> list[str]:
        return repository.office_group_order() or []

    def current_user() -> str:
        return session.get("username", "?")

    def hr_employees():
        order = {n: i for i, n in enumerate(office_names())}
        return sorted(
            store.list_employees(include_hr_only=True),
            key=lambda e: (order.get(e.office, len(order)), e.sort_order, e.id),
        )

    def labels() -> dict:
        return {k: t(v) for k, v in HR_UI_LABELS.items()}

    def year_arg() -> int:
        y = _int_or_none(request.args.get("year"))
        return y if y and 2000 <= y <= 2100 else today_local().year

    # ------------------------------------------------------------------ page
    @app.get("/hr")
    @hr_required
    def hr_page():
        today = today_local()
        year = year_arg()
        first, last = date(year, 1, 1), date(year, 12, 31)
        emps = hr_employees()
        ids = {e.id for e in emps}
        marks: dict[str, dict[str, str]] = {}
        for (emp_id, d), kind in store.get_absences(first, last, raw=True).items():
            if emp_id in ids and kind in HR_PALETTE:
                marks.setdefault(str(emp_id), {})[d.isoformat()] = kind
        holidays: dict[str, dict[str, str]] = {}
        for (office, d), name in store.get_holidays(first, last).items():
            holidays.setdefault(office, {})[d.isoformat()] = name
        data = {
            "year": year,
            "today": today.isoformat(),
            "employees": [
                {"id": e.id, "name": e.full_name, "office": e.office, "dep": e.dep, "job": e.job_title, "hr": e.hr_only}
                for e in emps
            ],
            "marks": marks,
            "holidays": holidays,
            "balances": {str(k): v for k, v in store.hr_get_balances(year).items()},
            "asof": store.hr_get_meta(f"asof:{year}"),
            "palette": list(HR_PALETTE),
            "codes": HR_CODES,
            "labels": labels(),
            "urls": {
                "set": url_for("hr_api_set"),
                "holiday": url_for("hr_api_holiday"),
                "balance": url_for("hr_api_balance"),
                "asof": url_for("hr_api_asof"),
            },
        }
        return render_template(
            "hr_calendar.html",
            data=data,
            year=year,
            today=today,
            palette=HR_PALETTE,
            kind_labels=labels(),
            codes=HR_CODES,
            offices=[o for o in office_names() if any(e.office == o for e in emps)],
        )

    # ------------------------------------------------------------------ API
    def _emp_or_404(employee_id):
        emp = store.get_employee(employee_id, include_hr_only=True) if employee_id is not None else None
        return emp

    @app.post("/hr/api/set")
    @hr_required
    def hr_api_set():
        payload = request.get_json(silent=True) or {}
        start, end = _parse_date(payload.get("start")), _parse_date(payload.get("end"))
        kind = payload.get("kind")
        employee_id = _int_or_none(payload.get("employee_id"))
        if start is None or end is None or employee_id is None or not (kind == "clear" or kind in HR_PALETTE):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if _emp_or_404(employee_id) is None:
            return jsonify({"ok": False, "error": t("Сотрудник не найден.")}), 404
        skip = None
        if kind in HR_SKIP_HOLIDAY_KINDS:
            emp = _emp_or_404(employee_id)
            lo, hi = min(start, end), max(start, end)
            skip = {d for (o, d) in store.get_holidays(lo, hi) if o == emp.office}
        try:
            days = store.set_range(
                employee_id, start, end, None if kind == "clear" else kind, current_user(), hr=True, skip_days=skip
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True, "days": days})

    @app.post("/hr/api/holiday")
    @hr_required
    def hr_api_holiday():
        payload = request.get_json(silent=True) or {}
        start, end = _parse_date(payload.get("start")), _parse_date(payload.get("end"))
        kind = payload.get("kind")
        office = payload.get("office", "")
        if start is None or end is None or kind not in ("holiday", "clear"):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if office not in office_names():
            return jsonify({"ok": False, "error": t("Нет доступа к этому офису.")}), 403
        try:
            n = store.set_holidays([office], start, end, payload.get("name") or "", clear=(kind == "clear"), username=current_user())
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True, "days": n})

    @app.post("/hr/api/balance")
    @hr_required
    def hr_api_balance():
        payload = request.get_json(silent=True) or {}
        employee_id, year = _int_or_none(payload.get("employee_id")), _int_or_none(payload.get("year"))
        raw = payload.get("value")
        value = None if raw in (None, "") else _int_or_none(raw)
        if employee_id is None or year is None or not (2000 <= year <= 2100) or (raw not in (None, "") and value is None):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if _emp_or_404(employee_id) is None:
            return jsonify({"ok": False, "error": t("Сотрудник не найден.")}), 404
        try:
            store.hr_set_balance(employee_id, year, value, current_user())
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True})

    @app.post("/hr/api/asof")
    @hr_required
    def hr_api_asof():
        payload = request.get_json(silent=True) or {}
        year = _int_or_none(payload.get("year"))
        raw = str(payload.get("value") or "").strip()
        day = _parse_date(raw) if raw else None
        if year is None or not (2000 <= year <= 2100) or (raw and day is None):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        store.hr_set_meta(f"asof:{year}", day.isoformat() if day else "")
        return jsonify({"ok": True})

    # ------------------------------------------------------------------ Excel export
    @app.get("/hr/export")
    @hr_required
    def hr_export():
        year = year_arg()
        data = build_workbook(store, hr_employees(), year, today_local())
        store.audit(current_user(), "attendance-report", f"HR Vacation Calendar {year}")
        return send_file(
            io.BytesIO(data),
            as_attachment=True,
            download_name=f"Vacation_Calendar_{year}_{today_local().strftime('%d.%m.%Y')}.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # ------------------------------------------------------------------ "сводка" letter (.docx)
    @app.get("/hr/summary")
    @hr_required
    def hr_summary():
        from server import hr_summary as hs

        def day_arg(name: str):
            try:
                return date.fromisoformat((request.args.get(name) or "").strip())
            except ValueError:
                return None

        start, end = day_arg("from"), day_arg("to")
        if start is None or end is None or end < start:
            abort(400, t("Укажите период: дата «с» не позже даты «по»."))
        if (end - start).days > 366:
            abort(400, t("Период не может быть длиннее года."))
        groups = [k for k in ("vac", "rw", "bt") if request.args.get(k) == "1"]
        if not groups:
            abort(400, t("Выберите, что включить в сводку."))
        office = (request.args.get("office") or "").strip()
        people = [e for e in hr_employees() if not office or e.office == office]
        ids = {e.id for e in people}
        # a period may begin long before / end long after the requested window and is shown whole
        margin = timedelta(days=400)
        marks = {k: v for k, v in store.get_absences(start - margin, end + margin, raw=True).items() if k[0] in ids}
        holidays = store.get_holidays(start - margin, end + margin)
        paras = hs.build_summary(people, marks, holidays, start, end, groups)
        store.audit(current_user(), "hr-summary", f"{start.isoformat()} – {end.isoformat()}" + (f" ({office})" if office else ""))
        return send_file(
            io.BytesIO(hs.make_docx(paras)),
            as_attachment=True,
            download_name=f"Vacation_summary_{start.isoformat()}_{end.isoformat()}.docx",
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )


def build_workbook(store: AttendanceStore, employees, year: int, today: date) -> bytes:
    """The calendar as an .xlsx laid out like the HR sheet (legend on top, months as merged headers,
    a Total column after each month). Names/offices are written as stored (the sheet is English)."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter as L

    first, last = date(year, 1, 1), date(year, 12, 31)
    marks: dict[tuple[int, date], str] = {k: v for k, v in store.get_absences(first, last, raw=True).items() if v in HR_PALETTE}
    hol: dict[str, set[date]] = {}
    for (office, d), _name in store.get_holidays(first, last).items():
        hol.setdefault(office, set()).add(d)
    balances = store.hr_get_balances(year)
    asof = store.hr_get_meta(f"asof:{year}")

    wb = Workbook()
    ws = wb.active
    ws.title = "Jan-Dec"
    fill = lambda hexv: PatternFill("solid", fgColor=hexv)  # noqa: E731
    bold = Font(bold=True)
    center = Alignment(horizontal="center", vertical="center")

    ws["B1"] = f"As of {today.strftime('%d/%m/%Y')}"
    ws["A2"], ws["B2"] = "Type", "Code"
    legend = [
        ("Bank Holiday", "B", "holiday"), ("Plan Vacation", "PV", "pv"),
        ("Vacation slot, awaiting approval", "PV", "pvw"), ("Vacation", "V", "vacation"),
        ("Study Leave", "SL", "sl"), ("Unpaid Leave", "UL", "ul"), ("Sickness", "S", "sick"),
        ("Remote Work", "RW", "remote"), ("Business Trip", "BT", "trip"),
    ]
    for i, (label, code, kind) in enumerate(legend):
        r = 3 + i
        ws.cell(r, 1, label)
        c = ws.cell(r, 2, code)
        c.fill = fill(HR_FILLS[kind])
        c.alignment = center
    for cell in (ws["A2"], ws["B2"]):
        cell.font = bold

    head_row, day_row, first_data = 13, 14, 15
    for col, title in enumerate(
        ["Employee", "Location", "Position", f"Days taken in {year}",
         "Days till year end" + (f"\n(As of {date.fromisoformat(asof).strftime('%d/%m/%Y')})" if asof else "")], start=1
    ):
        c = ws.cell(day_row, col, title)
        c.font = bold
        c.alignment = Alignment(wrap_text=True, vertical="center")
    # column layout: F.. = days, a Total column after each month
    col = 6
    month_cols: list[tuple[int, int, int]] = []  # month, first col, total col
    day_col: dict[date, int] = {}
    for m in range(1, 13):
        n = (date(year + (m == 12), m % 12 + 1, 1) - date(year, m, 1)).days
        start_col = col
        for d in range(1, n + 1):
            day_col[date(year, m, d)] = col
            c = ws.cell(day_row, col, d)
            c.alignment = center
            ws.column_dimensions[L(col)].width = 4.2
            col += 1
        ws.cell(day_row, col, "Total").font = bold
        ws.column_dimensions[L(col)].width = 7
        ws.merge_cells(start_row=head_row, start_column=start_col, end_row=head_row, end_column=col)
        h = ws.cell(head_row, start_col, MONTHS_EN[m - 1])
        h.font = bold
        month_cols.append((m, start_col, col))
        col += 1
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 20
    ws.column_dimensions["C"].width = 36
    ws.column_dimensions["D"].width = 16
    ws.column_dimensions["E"].width = 20

    weekend_fill = fill(HR_FILLS["weekend"])
    for i, e in enumerate(employees):
        r = first_data + i
        by_day = {d: k for (eid, d), k in marks.items() if eid == e.id}
        off_hol = hol.get(e.office, set())
        ws.cell(r, 1, e.full_name)
        ws.cell(r, 2, f"{e.office} - {e.dep}" if e.dep else e.office)
        ws.cell(r, 3, e.job_title)
        total = counted_days(by_day, year)
        ws.cell(r, 4, total["v"])
        if balances.get(e.id) is not None:
            ws.cell(r, 5, balances[e.id])
        for d, c_idx in day_col.items():
            kind = by_day.get(d)
            cell = ws.cell(r, c_idx)
            if kind:
                cell.fill = fill(HR_FILLS[kind])
                cell.value = HR_CODES[kind]
            elif d in off_hol:
                cell.value, cell.fill = "B", fill(HR_FILLS["holiday"])
            elif d.weekday() >= 5:
                cell.fill = weekend_fill
            cell.alignment = center
        for m, c1, c2 in month_cols:
            v = sum(1 for d, k in by_day.items() if d.month == m and d.year == year and k == "vacation")
            p = sum(1 for d, k in by_day.items() if d.month == m and d.year == year and k in ("pv", "pvw"))
            # like the sheet: taken days in the past months, planned ones in the coming months (their sum is that)
            cell = ws.cell(r, c2, (v + p) or None)
            cell.fill = fill("A6A6A6")
            cell.alignment = center
    ws.freeze_panes = ws.cell(first_data, 3)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

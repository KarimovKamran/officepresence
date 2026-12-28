"""
The HR calendar (/hr): a year view that does what the HR "Vacation Calendar" Excel sheet does —
one row per person, one column per day of the year, a code in each cell (V, PV, TD, SL, UL, S, SK, RW, BT,
B), the vacation counters next to the name and a total after every month — but stored in the same database as the
assistants' calendar.

Who: the "hr" role (this page, the employees section /hr/employees and nothing else) and admin. Everyone else gets 403.

Statuses
--------
V (vacation), S (sick leave with a sick note), RW (remote) and BT (business trip) are the SAME marks the
assistants' calendar uses: what HR enters shows up there and in the reports, and the other way round. PV (vacation
planned by the employee), TD (vacation under the partners' review), SL (study leave), UL (unpaid leave) and SK (sick
without a sick note) exist only here; everybody else sees them as "vacation" (SK: as "sick") — in the assistants'
and the public calendar PV and TD show as one separate "planned / under review" mark; the reports and the status
API gain no new statuses (AttendanceStore.get_absences).
B (bank holiday) is the office holiday of the person's office (att_holidays), the same table the
assistants edit.

WO ("Списание отпуска", kind "writeoff") is not a mark but a separate layer (att_hr_writeoff): it takes a day off the vacation
balance and shows here and in the HR Excel only. No other calendar, report, letter or API reads it.

WD / DO: the moved working days of an office (server/workdays.py): a weekend day it works, a weekday it does not. Set here only;
the other calendars show them, the counters and the reports count with them.

/hr/requests: the history of everything employees requested or cancelled on the self-service page.

Counting (server/vacation.py): vacation year from the hire date, entitled / used / planned / remaining, SK and
study-leave counters. A cell shows its mark; a holiday without a mark shows B. When HR marks vacation (V, PV, TD) over
a range, the office holidays inside it are skipped, like a person typing V around the B cells. Notes on days
(vacation, remote...) are kept in att_hr_notes; a note may stand on an empty day.
"""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from flask import abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for

from server.attendance_db import (
    HR_CODES, HR_PALETTE, HR_UI_LABELS, VACATION_MARKS, WRITEOFF, WRITEOFF_CODE, WRITEOFF_LABEL, AttendanceStore,
)
from server.i18n import current_lang, t
from server.vacation import Rules, compute_counters, load_rules
from server.workdays import MOVE_CODES, MOVE_KINDS, MOVE_LABELS, OFF, WORK

# Fills copied from the Excel legend (theme colours resolved to RGB).
HR_FILLS = {
    "vacation": "E2F0D9",
    "pv": "E2F0D9",
    "pvw": "FFE699",
    "sl": "AEAAAA",
    "ul": "FFFF00",
    "sick": "F4B183",
    "sk": "FFC7CE",
    "remote": "BDD7EE",
    "trip": "8497B0",
    "holiday": "FBE5D6",
    WRITEOFF: "D9C3E8",
    "weekend": "D9D9D9",
    WORK: "FFFFFF",
    OFF: "D9D9D9",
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
        return {**{k: t(v) for k, v in HR_UI_LABELS.items()}, WRITEOFF: t(WRITEOFF_LABEL), **{k: t(v) for k, v in MOVE_LABELS.items()}}

    def year_arg() -> int:
        y = _int_or_none(request.args.get("year"))
        return y if y and 2000 <= y <= 2100 else today_local().year

    rules: Rules = getattr(settings, "vacation", None) or load_rules(None)

    def counters_for(emps, year: int) -> dict[str, dict]:
        """Vacation / SK / study-leave counters of `emps` for the year on screen and its "as of" date
        (server/vacation.py). Marks are read a year around the year on screen: a vacation year starts on the
        hire anniversary and so crosses the calendar year."""
        raw = store.hr_get_meta(f"asof:{year}")
        asof = _parse_date(raw) if raw else None
        lo, hi = date(year - 1, 1, 1), date(year + 2, 12, 31)
        ids = {e.id for e in emps}
        marks = {k: v for k, v in store.get_absences(lo, hi, raw=True).items() if k[0] in ids}
        hol: dict[str, set] = {}
        for (office, d) in store.get_holidays(lo, hi):
            hol.setdefault(office, set()).add(d)
        res = compute_counters(emps, marks, hol, rules, today_local(), asof, year, store.hr_get_writeoffs(lo, hi),
                               store.get_day_moves(lo, hi))
        return {str(k): v for k, v in res.items()}

    # ------------------------------------------------------------------ page
    # the red badge on «HR-календарь» in the menu: requests from the self-service page nobody has looked at yet
    # the links to /hr/requests appear only when this code runs: new templates under a not yet restarted service must not fail
    app.jinja_env.globals["hr_requests_on"] = True
    app.jinja_env.globals["vac_unseen_count"] = lambda: store.vac_requests_unseen_count()

    def vac_requests_view() -> list[dict]:
        out = []
        for r in store.vac_requests_unseen():
            start = date.fromisoformat(r["start"])
            out.append(
                {
                    **r,
                    "start_d": start,
                    "end_d": date.fromisoformat(r["end"]),
                    "when": r["created_at"].astimezone(tz).strftime("%d.%m.%Y %H:%M"),
                    "url": url_for("hr_page", year=start.year, focus=r["employee_id"], day=r["start"], to=r["end"]),
                }
            )
        return out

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
        writeoffs: dict[str, dict[str, int]] = {}
        for emp_id, d in store.hr_get_writeoffs(first, last):
            if emp_id in ids:
                writeoffs.setdefault(str(emp_id), {})[d.isoformat()] = 1
        notes: dict[str, dict[str, str]] = {}
        for (emp_id, d), note in store.hr_get_notes(first, last).items():
            if emp_id in ids:
                notes.setdefault(str(emp_id), {})[d.isoformat()] = note
        holidays: dict[str, dict[str, str]] = {}
        for (office, d), name in store.get_holidays(first, last).items():
            holidays.setdefault(office, {})[d.isoformat()] = name
        data = {
            "year": year,
            "today": today.isoformat(),
            "employees": [
                {"id": e.id, "name": e.full_name, "office": e.office, "dep": e.dep, "job": e.job_title, "hr": e.hr_only,
                 "vfrom": e.vac_from.isoformat() if e.vac_from else None}
                for e in emps
            ],
            "marks": marks,
            "writeoffs": writeoffs,
            "notes": notes,
            "holidays": holidays,
            "moves": store.get_day_moves(first, last).by_office(),
            "counters": counters_for(emps, year),
            "asof": store.hr_get_meta(f"asof:{year}"),
            "palette": list(HR_PALETTE),
            "codes": {**HR_CODES, WRITEOFF: WRITEOFF_CODE, **MOVE_CODES},
            "labels": labels(),
            "urls": {
                "set": url_for("hr_api_set"),
                "holiday": url_for("hr_api_holiday"),
                "move": url_for("hr_api_day_move"),
                "note": url_for("hr_api_note"),
                "counters": url_for("hr_api_counters"),
                "asof": url_for("hr_api_asof"),
                "seen": url_for("hr_api_vac_seen"),
            },
            "sk_limit": rules.sk_days,
            "focus": {
                "emp": _int_or_none(request.args.get("focus")),
                "day": getattr(_parse_date(request.args.get("day")), "isoformat", lambda: "")(),
                "to": getattr(_parse_date(request.args.get("to")), "isoformat", lambda: "")(),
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
            can_employees=True,
            vac_requests=vac_requests_view(),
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
        if start is None or end is None or employee_id is None or not (kind in ("clear", WRITEOFF, "writeoff-clear") or kind in HR_PALETTE):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if _emp_or_404(employee_id) is None:
            return jsonify({"ok": False, "error": t("Сотрудник не найден.")}), 404
        if kind in (WRITEOFF, "writeoff-clear"):
            emp = _emp_or_404(employee_id)
            lo, hi = min(start, end), max(start, end)
            # the days that would not be deducted as vacation are not written off either
            skip = {d for (o, d) in store.get_holidays(lo, hi) if o == emp.office}
            if rules.for_office(emp.office).count == "working":
                moves = store.get_day_moves(lo, hi)
                skip |= {d for i in range(min((hi - lo).days, 400) + 1) if not moves.workday(emp.office, d := lo + timedelta(days=i))}
            try:
                changed, taken = store.hr_set_writeoff(employee_id, lo, hi, kind == WRITEOFF, current_user(), skip_days=skip)
            except ValueError as exc:
                return jsonify({"ok": False, "error": t(str(exc))}), 400
            return jsonify({"ok": True, "days": len(changed), "changed": [d.isoformat() for d in changed], "taken": taken})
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

    @app.post("/hr/api/day-move")
    @hr_required
    def hr_api_day_move():
        """Moved working days of one office: kind "work" | "off" | "clear". Answers with the state of the whole range, because
        a working day also takes a holiday away and only real exceptions from the Mon–Fri week are stored."""
        payload = request.get_json(silent=True) or {}
        start, end = _parse_date(payload.get("start")), _parse_date(payload.get("end"))
        kind = payload.get("kind")
        office = payload.get("office", "")
        if start is None or end is None or not (kind == "clear" or kind in MOVE_KINDS):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if office not in office_names():
            return jsonify({"ok": False, "error": t("Нет доступа к этому офису.")}), 403
        try:
            n = store.set_day_moves(office, start, end, None if kind == "clear" else kind, current_user())
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        lo, hi = min(start, end), max(start, end)
        return jsonify({
            "ok": True, "days": n,
            "moves": store.get_day_moves(lo, hi).by_office([office]).get(office, {}),
            "holidays": {d.isoformat(): name for (o, d), name in store.get_holidays(lo, hi).items() if o == office},
        })

    @app.post("/hr/api/note")
    @hr_required
    def hr_api_note():
        """A note (empty text = remove it) on every day of start..end of one person."""
        payload = request.get_json(silent=True) or {}
        start, end = _parse_date(payload.get("start")), _parse_date(payload.get("end"))
        employee_id = _int_or_none(payload.get("employee_id"))
        note = payload.get("note")
        if start is None or end is None or employee_id is None or not isinstance(note, str):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if _emp_or_404(employee_id) is None:
            return jsonify({"ok": False, "error": t("Сотрудник не найден.")}), 404
        try:
            n = store.hr_set_note(employee_id, start, end, note, current_user())
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True, "days": n})

    @app.post("/hr/api/vac-seen")
    @hr_required
    def hr_api_vac_seen():
        """HR has looked at requests from the self-service page: {"ids": [..]} or {"all": true}."""
        payload = request.get_json(silent=True) or {}
        if payload.get("all") is True:
            ids = None
        else:
            raw = payload.get("ids")
            if not isinstance(raw, list):
                return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
            ids = [i for i in (_int_or_none(x) for x in raw) if i is not None]
        n = store.vac_requests_mark_seen(ids, current_user())
        return jsonify({"ok": True, "marked": n, "left": store.vac_requests_unseen_count()})

    @app.get("/hr/api/counters")
    @hr_required
    def hr_api_counters():
        """Fresh counters (after a mark was changed or the "as of" date moved)."""
        year = year_arg()
        emps = hr_employees()
        only = _int_or_none(request.args.get("employee_id"))
        if only is not None:
            emps = [e for e in emps if e.id == only]
        return jsonify({"ok": True, "counters": counters_for(emps, year)})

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

    # ------------------------------------------------------------------ employees (HR section)
    def _num_or_none(value) -> float | None:
        text = str(value if value is not None else "").strip().replace(",", ".")
        if text == "":
            return 0.0
        try:
            x = float(text)
        except ValueError:
            return None
        return x if x == x and abs(x) < 1e6 else None

    @app.get("/hr/employees")
    @hr_required
    def hr_employees_page():
        year = today_local().year
        emps = hr_employees()
        counters = counters_for(emps, year)
        groups: dict[str, list] = {}
        for e in emps:
            groups.setdefault(e.office or "—", []).append({"emp": e, "c": counters[str(e.id)]})
        return render_template("hr_employees.html", groups=groups, rules=rules)

    @app.route("/hr/employees/<int:employee_id>", methods=["GET", "POST"])
    @hr_required
    def hr_employee_edit(employee_id: int):
        emp = _emp_or_404(employee_id)
        if emp is None:
            abort(404)
        if request.method == "POST":
            raw_date = (request.form.get("start_date") or "").strip()
            start = _parse_date(raw_date)
            extra, carry = _num_or_none(request.form.get("vac_extra")), _num_or_none(request.form.get("vac_carry"))
            raw_norm = (request.form.get("vac_norm") or "").strip()
            raw_from = (request.form.get("vac_from") or "").strip()
            vfrom = _parse_date(raw_from) if raw_from else None
            norm = _num_or_none(raw_norm) if raw_norm else None
            if (raw_date and start is None) or extra is None or carry is None or (raw_norm and norm is None) or (raw_from and vfrom is None):
                flash(t("Некорректные данные."))
                return redirect(url_for("hr_employee_edit", employee_id=employee_id))
            try:
                store.set_hr_fields(employee_id, start_date=start, vac_extra=extra, vac_carry=carry, username=current_user(), vac_norm=norm, vac_from=vfrom)
            except ValueError as exc:
                flash(t(str(exc)))
                return redirect(url_for("hr_employee_edit", employee_id=employee_id))
            flash(t("Сохранено."))
            return redirect(url_for("hr_employees_page"))
        counters = counters_for([emp], today_local().year)[str(emp.id)]
        return render_template("hr_employee_edit.html", emp=emp, c=counters, rule=rules.for_office(emp.office), rules=rules)

    # ------------------------------------------------------------------ history of the employees' vacation requests
    @app.get("/hr/requests")
    @hr_required
    def hr_requests_page():
        history = store.vac_requests_history()
        marks, holidays, moves = {}, {}, {}
        if history:
            lo, hi = min(r["start"] for r in history), max(r["end"] for r in history)
            marks = store.get_absences(lo, hi, raw=True)
            for (office, d), name in store.get_holidays(lo.replace(day=1), hi + timedelta(days=31)).items():
                holidays.setdefault(office, {})[d.isoformat()] = name
            moves = store.get_day_moves(lo.replace(day=1), hi + timedelta(days=31)).by_office()
        rows = []
        for i, r in enumerate(history):
            emp = r["employee"]
            days = r["day_list"] or [r["start"] + timedelta(days=k) for k in range((r["end"] - r["start"]).days + 1)]
            now: dict[str, int] = {}          # what the calendar holds on these days today
            for d in days if emp else ():
                kind = marks.get((emp.id, d))
                if kind in VACATION_MARKS:
                    now[kind] = now.get(kind, 0) + 1
            rows.append({
                **r,
                "i": i,
                "office": emp.office if emp else "",
                "dep": emp.dep if emp else "",
                "now": [(k, HR_CODES[k], now[k]) for k in VACATION_MARKS if k in now],
                "when": r["created_at"].astimezone(tz).strftime("%d.%m.%Y %H:%M"),
                "seen": r["seen_at"].astimezone(tz).strftime("%d.%m.%Y %H:%M") if r["seen_at"] else "",
                "iso_days": [d.isoformat() for d in days],
                "exact": r["day_list"] is not None or len(days) == r["days"],
                "url": url_for("hr_page", year=r["start"].year, focus=emp.id, day=r["start"].isoformat(), to=r["end"].isoformat())
                if emp and emp.active else "",
            })
        offices = {r["office"] for r in rows if r["office"]}
        return render_template(
            "hr_requests.html",
            rows=rows,
            offices=[o for o in office_names() if o in offices] + sorted(offices - set(office_names())),
            years=sorted({y for r in rows for y in range(r["start"].year, r["end"].year + 1)}, reverse=True),
            kind_labels=labels(),
            data={"days": {r["i"]: r["iso_days"] for r in rows}, "holidays": holidays, "moves": moves, "today": today_local().isoformat()},
        )

    # ------------------------------------------------------------------ Excel export
    @app.get("/hr/export")
    @hr_required
    def hr_export():
        year = year_arg()
        emps = hr_employees()
        data = build_workbook(store, emps, year, today_local(), counters_for(emps, year))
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
        paras = hs.build_summary(people, marks, holidays, start, end, groups, store.get_day_moves(start - margin, end + margin))
        store.audit(current_user(), "hr-summary", f"{start.isoformat()} – {end.isoformat()}" + (f" ({office})" if office else ""))
        return send_file(
            io.BytesIO(hs.make_docx(paras)),
            as_attachment=True,
            download_name=f"Vacation_summary_{start.isoformat()}_{end.isoformat()}.docx",
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )


def build_workbook(store: AttendanceStore, employees, year: int, today: date, counters: dict | None = None) -> bytes:
    """The calendar as an .xlsx laid out like the HR sheet (legend on top, months as merged headers,
    a Total column after each month, the notes as cell comments). Names/offices are written as stored (the sheet is
    English). `counters`: {str(employee_id): counters of server/vacation.py}."""
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter as L

    first, last = date(year, 1, 1), date(year, 12, 31)
    marks: dict[tuple[int, date], str] = {k: v for k, v in store.get_absences(first, last, raw=True).items() if v in HR_PALETTE}
    hol: dict[str, set[date]] = {}
    for (office, d), _name in store.get_holidays(first, last).items():
        hol.setdefault(office, set()).add(d)
    moves = store.get_day_moves(first, last)
    counters = counters or {}
    notes = store.hr_get_notes(first, last)
    writeoffs = store.hr_get_writeoffs(first, last)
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
        ("Bank Holiday", "B", "holiday"), ("Vacation planned by the employee", "PV", "pv"),
        ("Vacation under the partners' review", "TD", "pvw"), ("Vacation", "V", "vacation"),
        ("Study Leave", "SL", "sl"), ("Unpaid Leave", "UL", "ul"), ("Sickness (with a sick note)", "S", "sick"),
        ("Sickness without a sick note", "SK", "sk"),
        ("Remote Work", "RW", "remote"), ("Business Trip", "BT", "trip"),
        ("Vacation write-off (balance only)", WRITEOFF_CODE, WRITEOFF),
        ("Weekend day moved to a working day", MOVE_CODES[WORK], WORK), ("Weekday moved to a day off", MOVE_CODES[OFF], OFF),
    ]
    for i, (label, code, kind) in enumerate(legend):
        r = 3 + i
        ws.cell(r, 1, label)
        c = ws.cell(r, 2, code)
        c.fill = fill(HR_FILLS[kind])
        c.alignment = center
    for cell in (ws["A2"], ws["B2"]):
        cell.font = bold

    head_row, day_row, first_data = 16, 17, 18
    as_of = f"\n(As of {date.fromisoformat(asof).strftime('%d/%m/%Y')})" if asof else "\n(all planned days counted)"
    bal_date = date.fromisoformat(asof) if asof else today
    headers = ["Employee", "Location", "Position", "Vacation days entitled (carry + year)", "Taken (V)", "Written off (WO)", "Planned (PV)",
               "Under review (TD)", "Days left" + as_of, f"Balance as of {bal_date.strftime('%d/%m/%Y')}\n(carry + earned - taken - written off)",
               "SK used (of year limit)", "Study leave left"]
    for col, title in enumerate(headers, start=1):
        c = ws.cell(day_row, col, title)
        c.font = bold
        c.alignment = Alignment(wrap_text=True, vertical="center")
    # column layout: the counters first, then the days with a Total column after each month
    col = len(headers) + 1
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
    for letter in "DEFGHIJKL":
        ws.column_dimensions[letter].width = 15
    ws.row_dimensions[day_row].height = 45

    weekend_fill = fill(HR_FILLS["weekend"])
    for i, e in enumerate(employees):
        r = first_data + i
        by_day = {d: k for (eid, d), k in marks.items() if eid == e.id}
        off_hol = hol.get(e.office, set())
        ws.cell(r, 1, e.full_name)
        ws.cell(r, 2, f"{e.office} - {e.dep}" if e.dep else e.office)
        ws.cell(r, 3, e.job_title)
        c = counters.get(str(e.id))
        if c:
            for k, key in enumerate(("ent", "v", "wo", "pv", "td", "rest"), start=4):
                ws.cell(r, k, c[key])
            ws.cell(r, 10, c.get("bal"))
            ws.cell(r, 11, f"{c['sk']:g} / {c['sk_limit']:g}")
            ws.cell(r, 12, c["sl_left"])
        for d, c_idx in day_col.items():
            kind = by_day.get(d)
            cell = ws.cell(r, c_idx)
            wo = (e.id, d) in writeoffs
            cell.alignment = center
            if kind or wo:
                cell.fill = fill(HR_FILLS[kind or WRITEOFF])
                cell.value = HR_CODES[kind] + (f"+{WRITEOFF_CODE}" if wo else "") if kind else WRITEOFF_CODE
                if kind and wo:
                    cell.alignment = Alignment(horizontal="center", vertical="center", shrink_to_fit=True)
            elif d in off_hol:
                cell.value, cell.fill = "B", fill(HR_FILLS["holiday"])
            else:
                if not moves.workday(e.office, d):
                    cell.fill = weekend_fill
                if (e.office, d) in moves:
                    cell.value = MOVE_CODES[moves[(e.office, d)]]
            if (e.id, d) in notes:
                cell.comment = Comment(notes[(e.id, d)], "HR")
        for m, c1, c2 in month_cols:
            v = sum(1 for d, k in by_day.items() if d.month == m and d.year == year and k == "vacation")
            p = sum(1 for d, k in by_day.items() if d.month == m and d.year == year and k in ("pv", "pvw"))
            # like the sheet: taken days in the past months, planned ones in the coming months (their sum is that)
            cell = ws.cell(r, c2, (v + p) or None)
            cell.fill = fill("A6A6A6")
            cell.alignment = center
    ws.freeze_panes = ws.cell(first_data, 2)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

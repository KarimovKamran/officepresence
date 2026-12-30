"""
Web pages for the attendance report — the ONLY pages an "assistant" account can open:

  /attendance   pick a week, download the attendance report (.xlsx)
  /employees    the people list; new Windows logins that nobody has named yet
  /calendar     vacation / sick leave / business trip / remote / "new" marks and office
                holidays, any month ahead

Both roles can use all of it. An admin, and an assistant without an office limit, work with
every office; an assistant limited to some offices (config "offices") only ever sees and
changes those offices' people, calendar rows, holidays and report block — the limit is
enforced here on the server for every route, not just by hiding links. Nothing else in the
app is available to an assistant (see webapp.py: admin_required).
"""
from __future__ import annotations

import calendar as pycalendar
import io
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

from server import allin, attendance_report, daily_summary
from server.hr_summary import make_docx
from server.i18n import current_lang, t
from server.departments import is_legal, legal_first, sort_by_department
from server.attendance_db import (
    AUDIT_LABELS,
    KINDS,
    UI_LABELS,
    AttendanceStore,
    suggest_employee,
    transliterate,
)

# attendance_2026-10-05.xlsx (all offices) or attendance_2026-10-05_moskva.xlsx (limited)
_SAFE_ATTENDANCE_FILENAME = re.compile(r"^attendance_\d{4}-\d{2}-\d{2}(_[a-z0-9-]+)?\.xlsx$")
_DEFAULT_DEPS = ("Legal", "Admin", "Corp")
_UNMAPPED_LOOKBACK_DAYS = 14
_MONTHS_RU = [
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
]
_KIND_SHORT = {"office": "О", "remote": "У", "vacation": "Отп", "vplan": "Отп*", "sick": "Б", "trip": "К", "new": "Н"}
_KIND_SHORT_EN = {"office": "Of", "remote": "R", "vacation": "Vac", "vplan": "Vac*", "sick": "S", "trip": "T", "new": "N"}


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


_MONTHS_RU_CAP = [
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]

def _shift_months(d: date, months: int) -> date:
    """d moved by whole months (the day is clamped to the target month's length)."""
    index = d.year * 12 + (d.month - 1) + months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(d.day, pycalendar.monthrange(year, month + 1)[1]))


def _int_or_none(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def register_attendance_routes(app, *, settings, repository, store: AttendanceStore, login_required) -> None:
    tz = ZoneInfo(settings.timezone)

    def ui_labels() -> dict:
        return {k: t(v) for k, v in UI_LABELS.items()}

    def today_local() -> date:
        return datetime.now(tz).date()

    def office_names() -> list[str]:
        return repository.office_group_order() or []

    # ------------------------------------------------------------------ who may see what
    def scope() -> list[str] | None:
        """None = every office (admin, or an assistant without an office limit)."""
        if session.get("role") == "admin":
            return None
        offices = session.get("offices")
        return list(offices) if offices else None

    def allowed_offices() -> list[str]:
        sc = scope()
        names = office_names()
        return names if sc is None else [o for o in names if o in sc]

    def office_ok(office: str) -> bool:
        sc = scope()
        return office in office_names() if sc is None else office in sc

    def emp_ok(emp) -> bool:
        sc = scope()
        return emp is not None and (sc is None or emp.office in sc)

    def is_admin() -> bool:
        return session.get("role") == "admin"

    def require_employee(employee_id: int):
        # "HR only" people exist for the HR calendar; only the admin may open their card here.
        emp = store.get_employee(employee_id, include_hr_only=is_admin())
        if not emp_ok(emp):
            abort(404)  # same answer as "no such person" — nothing leaks about other offices
        return emp

    def login_office(u) -> str | None:
        """Best guess of the office of an unnamed login from where its newest packet came from."""
        return repository.office_group_for_ip(u.source_ip) or repository.remote_home_office_for_host(u.host)

    def visible_unmapped():
        lookback = datetime.now(timezone.utc) - timedelta(days=_UNMAPPED_LOOKBACK_DAYS)
        sc = scope()
        out = []
        for u in store.unmapped_logins(lookback):
            office = login_office(u)
            if sc is None or office in sc:
                out.append((u, office))
        return out

    def dep_choices() -> list[str]:
        deps = list(_DEFAULT_DEPS)
        for e in store.list_employees(include_inactive=True):
            if e.dep and e.dep not in deps:
                deps.append(e.dep)
        return deps

    def current_user() -> str:
        return session.get("username", "?")

    def sorted_employees(include_inactive: bool = False, include_hr_only: bool = False):
        order = {n: i for i, n in enumerate(office_names())}
        sc = scope()
        return sorted(
            (e for e in store.list_employees(include_inactive=include_inactive, include_hr_only=include_hr_only) if sc is None or e.office in sc),
            key=lambda e: (order.get(e.office, len(order)), e.sort_order, e.id),
        )

    by_department = sort_by_department

    # ---- № in the list of the "Сотрудники" page: per office, two groups — Legal first, then Non-Legal (everyone else) ----
    def office_list(office: str) -> list:
        """The whole list of one office as it is numbered: Legal, then Non-Legal, each by sort_order (hidden and HR-only included)."""
        people = sorted((e for e in store.list_employees(include_inactive=True, include_hr_only=True) if e.office == office),
                        key=lambda e: (e.sort_order, e.id))
        return legal_first(people)

    def seen_here(e) -> bool:
        """The people the current user sees in the list (HR-only people are the admin's only); № counts only them."""
        return is_admin() or not e.hr_only

    def list_position(emp) -> tuple[int, int]:
        """(№ of the person inside their group, size of the group) as the current user sees it."""
        group = [e for e in office_list(emp.office) if is_legal(e.dep) == is_legal(emp.dep) and seen_here(e)]
        ids = [e.id for e in group]
        return (ids.index(emp.id) + 1 if emp.id in ids else len(ids) + 1), len(ids)

    def move_in_list(employee_id: int, *, position: int | None = None, delta: int = 0) -> bool:
        """Put the person to № `position` (or `delta` places up/down) inside their group (Legal / Non-Legal) of their office
        and renumber the office 1, 2, 3 … (Legal first). People the current user does not see keep their places.
        True if the order changed."""
        emp = store.get_employee(employee_id, include_hr_only=True)
        if emp is None:
            return False
        full = office_list(emp.office)
        legal = is_legal(emp.dep)
        group = [e for e in full if is_legal(e.dep) == legal]
        vis = [e for e in group if seen_here(e) or e.id == emp.id]
        old = next(n for n, e in enumerate(vis) if e.id == emp.id)
        new = (position - 1) if position is not None else old + delta
        new = max(0, min(len(vis) - 1, new))
        sequential = [e.sort_order for e in full] == list(range(1, len(full) + 1))
        if new == old and sequential:
            return False
        moved = vis.pop(old)
        vis.insert(new, moved)
        it = iter(vis)
        group = [next(it) if (seen_here(e) or e.id == emp.id) else e for e in group]
        others = [e for e in full if is_legal(e.dep) != legal]
        store.set_order([e.id for e in (group + others if legal else others + group)])
        return new != old

    def employee_groups(employees):
        """[(office, dep, [Employee…])…] — для выпадающего списка: город, внутри него отдел.
        Порядок городов — как в config.json, отделы — по первому появлению, люди — как в календаре."""
        groups, index = [], {}
        for e in employees:
            key = (e.office, (e.dep or "").strip())
            if key not in index:
                index[key] = (key[0], key[1], [])
                groups.append(index[key])
            index[key][2].append(e)
        return groups

    def hours_hidden() -> bool:
        """An office-limited assistant gets attendance reports WITHOUT the worked hours; the admin and an
        assistant without an office limit ("All") get them."""
        return scope() is not None

    def scope_slug() -> str:
        return attendance_report.scope_slug(scope(), office_names(), show_hours=not hours_hidden())

    def report_file_ok(filename: str) -> bool:
        """Admins and unlimited assistants may fetch any attendance report; an office-limited
        assistant only the ones generated for exactly their own offices AND without hours (older files made
        before this rule, with hours, are not offered to them)."""
        if not _SAFE_ATTENDANCE_FILENAME.match(filename):
            return False
        slug = scope_slug()
        return True if scope() is None else bool(slug) and filename.endswith(f"_{slug}.xlsx")

    # ------------------------------------------------------------------ attendance report
    @app.get("/attendance")
    @login_required
    def attendance_page():
        week_day = _parse_date(request.args.get("week")) or today_local()
        monday = attendance_report.monday_of(week_day)
        employees = sorted_employees()
        linked = store.logins_by_employee()
        without_login = [e for e in employees if e.id not in linked and e.default_status != "office"]
        return render_template(
            "attendance.html",
            eh=None if hours_hidden() else employee_hours_view(),
            monday=monday,
            friday=monday + timedelta(days=4),
            prev_week=monday - timedelta(days=7),
            next_week=monday + timedelta(days=7),
            this_week=attendance_report.monday_of(today_local()),
            employee_count=len(employees),
            unmapped_count=len(visible_unmapped()),
            without_login_count=len(without_login),
            scope_offices=allowed_offices() if scope() is not None else None,
            show_hours=not hours_hidden(),
            can_hours_report=not hours_hidden(),
            hours_offices=office_names(),
            hours_from=date(today_local().year, today_local().month, 1).isoformat(),
            hours_to=today_local().isoformat(),
            month_default=_shift_months(date(today_local().year, today_local().month, 1), -1),
            month_years=list(range(today_local().year - 3, today_local().year + 1)),
            month_names=[t(m) for m in _MONTHS_RU_CAP],
            existing_reports=[r for r in _list_attendance_reports(settings.local_output_folder) if report_file_ok(r["name"])][:20],
        )

    @app.post("/attendance/generate")
    @login_required
    def attendance_generate():
        week_day = _parse_date(request.form.get("week"))
        if week_day is None:
            flash(t("Некорректная дата."))
            return redirect(url_for("attendance_page"))
        if not sorted_employees():
            flash(t("Список сотрудников пуст — сначала заполните его на странице «Сотрудники»."))
            return redirect(url_for("employees_page"))
        path = attendance_report.generate_attendance_report(
            store,
            repository,
            interval_minutes=settings.interval_minutes,
            pause_threshold_minutes=settings.pause_threshold_minutes,
            office_day_min_hours=settings.office_day_min_hours,
            week_day=week_day,
            office_order=office_names(),
            output_folder=settings.local_output_folder,
            generated_on=today_local(),
            offices=scope(),
            show_hours=not hours_hidden(),
        )
        store.audit(current_user(), "attendance-report", Path(path).name)
        return send_file(path, as_attachment=True, download_name=Path(path).name)

    @app.post("/attendance/month")
    @login_required
    def attendance_month_report():
        """The monthly report in HR's layout ("Attendance <Month> <Year>.xlsx"): days by status and % посещения for the month.
        No worked hours in it, so every user of this page may make it — an office-limited assistant gets only their offices."""
        from server import attendance_month as amon

        year, month = _int_or_none(request.form.get("year")), _int_or_none(request.form.get("month"))
        if year is None or month is None or not (1 <= month <= 12) or not (2000 <= year <= 2100):
            flash(t("Некорректный месяц."))
            return redirect(url_for("attendance_page"))
        if not sorted_employees():
            flash(t("Список сотрудников пуст — сначала заполните его на странице «Сотрудники»."))
            return redirect(url_for("employees_page"))
        try:
            data = amon.compute_month(
                store, repository,
                interval_minutes=settings.interval_minutes, pause_threshold_minutes=settings.pause_threshold_minutes,
                office_day_min_hours=settings.office_day_min_hours,
                year=year, month=month, today=today_local(), office_order=office_names(), offices=scope(),
            )
        except ValueError:
            flash(t("Этот месяц ещё не начался (или сегодня его первый день) — выберите прошедший месяц."))
            return redirect(url_for("attendance_page"))
        payload = amon.workbook_bytes(amon.build_workbook(data, today_local()))
        name = amon.filename(year, month, scope(), office_names())
        store.audit(current_user(), "attendance-month-report", name)
        return send_file(
            io.BytesIO(payload), as_attachment=True, download_name=name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.post("/attendance/hours")
    @login_required
    def attendance_hours_report():
        """"Отработанные часы, %": by days / weeks / months, only for the admin and an assistant of ALL offices
        (the same people who get the hours in the weekly report)."""
        from server import hours_report as hrep

        if hours_hidden():
            abort(403)
        start, end = _parse_date(request.form.get("date_from")), _parse_date(request.form.get("date_to"))
        if start is None or end is None or end < start:
            flash(t("Укажите период: дата «с» не позже даты «по»."))
            return redirect(url_for("attendance_page"))
        if (end - start).days + 1 > hrep.MAX_DAYS:
            flash(t("Период не может быть длиннее года."))
            return redirect(url_for("attendance_page"))
        office = (request.form.get("office") or "").strip()
        if office and office not in office_names():
            flash(t("Выберите офис."))
            return redirect(url_for("attendance_page"))
        data = hrep.compute_hours(
            store, repository,
            interval_minutes=settings.interval_minutes, pause_threshold_minutes=settings.pause_threshold_minutes,
            start=start, end=end, office_order=office_names(), offices=[office] if office else None,
            office_day_min_hours=settings.office_day_min_hours,
        )
        labels = {"Москва": "Отработанные часы: Москва", "Дубай": "Отработанные часы: Дубай", "Гонконг": "Отработанные часы: Гонконг"}
        payload = hrep.workbook_bytes(hrep.build_workbook(data, labels))
        slug = re.sub(r"[^a-z0-9]+", "", transliterate(office)) if office else ""
        name = f"hours_{start:%Y-%m-%d}_{end:%Y-%m-%d}{('_' + slug) if slug else ''}.xlsx"
        store.audit(current_user(), "hours-report", f"{start.isoformat()} – {end.isoformat()}" + (f" ({office})" if office else ""))
        return send_file(
            io.BytesIO(payload), as_attachment=True, download_name=name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # ---- «Часы сотрудника по дням»: one person, every day of the period (the same people as the hours report above)
    def employee_hours_params():
        """(people to choose from, chosen Employee | None, from, to, error | None) of ?emp=&from=&to=."""
        from server import hours_report as hrep

        people = sorted((e for e in store.list_employees(include_inactive=True) if not e.no_attendance),
                        key=lambda e: (not e.active, e.full_name.lower()))
        today = today_local()
        emp = next((e for e in people if e.id == _int_or_none(request.args.get("emp"))), None)
        raw_from, raw_to = request.args.get("from"), request.args.get("to")
        start = _parse_date(raw_from) if raw_from else today.replace(day=1)
        end = _parse_date(raw_to) if raw_to else today
        error = None
        if request.args.get("emp") and emp is None:
            error = t("Выберите сотрудника из списка.")
        if start is None or end is None or end < start or start.year < 2000 or end.year > 2100:
            start, end, emp = today.replace(day=1), today, None
            error = t("Укажите период: дата «с» не позже даты «по».")
        elif (end - start).days + 1 > hrep.MAX_DAYS:
            emp, error = None, t("Период не может быть длиннее года.")
        return people, emp, start, end, error

    def employee_hours_compute(emp, start: date, end: date):
        from server import employee_hours

        return employee_hours.compute(
            store, repository, emp, start, end,
            interval_minutes=settings.interval_minutes, pause_threshold_minutes=settings.pause_threshold_minutes,
            office_day_min_hours=settings.office_day_min_hours,
        )

    def employee_hours_view() -> dict:
        from server import employee_hours

        people, emp, start, end, error = employee_hours_params()
        today = today_local()
        month_start = today.replace(day=1)
        prev_end = month_start - timedelta(days=1)
        return {
            "people": people, "emp": emp, "start": start.isoformat(), "end": end.isoformat(), "error": error,
            "data": employee_hours_compute(emp, start, end) if emp else None,
            "hm": employee_hours.hm, "dow": employee_hours.dow_names(current_lang()),
            "presets": [
                (t("Этот месяц"), month_start, today),
                (t("Прошлый месяц"), prev_end.replace(day=1), prev_end),
                (t("Последние 30 дней"), today - timedelta(days=29), today),
                (t("С начала года"), today.replace(month=1, day=1), today),
            ],
        }

    @app.get("/attendance/employee-hours.xlsx")
    @login_required
    def attendance_employee_hours():
        from server import employee_hours

        if hours_hidden():
            abort(403)
        _people, emp, start, end, error = employee_hours_params()
        if emp is None:
            flash(error or t("Выберите сотрудника из списка."))
            return redirect(url_for("attendance_page"))
        payload = employee_hours.build_workbook(employee_hours_compute(emp, start, end), current_lang())
        store.audit(current_user(), "employee-hours-report", f"{emp.full_name}: {start:%d.%m.%Y}–{end:%d.%m.%Y}")
        who = re.sub(r"[^a-z0-9]+", "_", transliterate(emp.full_name).lower()).strip("_") or str(emp.id)
        return send_file(
            io.BytesIO(payload), as_attachment=True, download_name=f"hours_{who}_{start:%Y-%m-%d}_{end:%Y-%m-%d}.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.get("/attendance/download/<path:filename>")
    @login_required
    def attendance_download(filename: str):
        # Only attendance reports, by exact name (and, for an office-limited assistant, only
        # their own offices' files) — never a path taken from the request.
        if not report_file_ok(filename):
            abort(404)
        full_path = Path(settings.local_output_folder) / filename
        if not full_path.is_file():
            abort(404)
        return send_file(full_path, as_attachment=True, download_name=filename)

    # ------------------------------------------------------------------ employees
    @app.get("/employees")
    @login_required
    def employees_page():
        employees = sorted_employees(include_inactive=True, include_hr_only=is_admin())
        active = [e for e in employees if e.active and not e.hr_only]
        logins = store.logins_by_employee()
        unmapped = []
        for u, office in visible_unmapped():
            hint = suggest_employee(u.user, active)
            unmapped.append(
                {
                    "login": u,
                    "domain": u.domain,
                    "user": u.user,
                    "office": office or "—",
                    "last_seen": u.last_seen_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M" if current_lang() == "en" else "%d.%m.%Y %H:%M"),
                    "hint_id": hint[0].id if hint else None,
                    "hint_name": hint[0].full_name if hint else None,
                }
            )
        # every office: two tables, Legal and Non-Legal; № is the place inside the table (it is what «№» in the card changes)
        groups: dict[str, dict] = {}
        for e in employees:
            office = groups.setdefault(e.office or "—", {"legal": [], "other": []})
            office["legal" if is_legal(e.dep) else "other"].append(
                {"emp": e, "logins": [f"{d}\\{u}" if d else u for d, u in logins.get(e.id, [])]}
            )
        return render_template(
            "employees.html",
            groups=groups,
            unmapped=unmapped,
            offices=allowed_offices(),
            deps=dep_choices(),
            all_employees=active,
            is_empty=not employees,
            can_seed=scope() is None,
            can_hr_fields=is_admin(),
        )

    def _redirect_employees():
        return redirect(url_for("employees_page"))

    @app.post("/employees/<int:employee_id>/move")
    @login_required
    def employee_move(employee_id: int):
        """The ▲ ▼ buttons and the № box in the list: move the person inside their group (Legal / Non-Legal) of their office."""
        emp = require_employee(employee_id)
        direction = request.form.get("dir", "")
        if direction in ("up", "down"):
            changed = move_in_list(employee_id, delta=-1 if direction == "up" else 1)
        else:
            position = _int_or_none(request.form.get("pos"))
            if position is None or position < 1:
                flash(t("Укажите номер: 1, 2, 3 …"))
                return redirect(url_for("employees_page", _anchor=f"e{employee_id}"))
            changed = move_in_list(employee_id, position=position)
        if changed:
            pos, _n = list_position(store.get_employee(employee_id, include_hr_only=True))
            store.audit(current_user(), "employee-move", f"#{employee_id} {emp.full_name} -> {pos}")
        return redirect(url_for("employees_page", _anchor=f"e{employee_id}"))

    @app.post("/employees/seed")
    @login_required
    def employees_seed():
        if scope() is not None:
            abort(403)  # the starter list covers every office
        added = store.seed_if_empty()
        if added:
            store.audit(current_user(), "seed", f"{added} сотрудников из стартового списка")
            flash(t("Загружен стартовый список: {n} сотрудников. Теперь привяжите к ним логины ниже.", n=added))
        else:
            flash(t("Список сотрудников уже не пуст — стартовый список не загружался."))
        return _redirect_employees()

    @app.post("/employees/create")
    @login_required
    def employee_create():
        office = request.form.get("office", "")
        if not office_ok(office):
            flash(t("Выберите офис."))
            return _redirect_employees()
        try:
            emp_id = store.add_employee(
                request.form.get("full_name", ""),
                request.form.get("job_title", ""),
                request.form.get("dep", ""),
                office,
                request.form.get("default_status", "auto"),
                _parse_date(request.form.get("start_date")),
            )
            domain, user = request.form.get("domain"), request.form.get("user")
            if user:
                store.link_login(domain or "", user, emp_id)
        except ValueError as exc:
            flash(t(str(exc)))
            return _redirect_employees()
        store.audit(current_user(), "employee-add", f"{request.form.get('full_name', '').strip()} ({office})")
        flash(t("Сотрудник добавлен."))
        return _redirect_employees()

    @app.post("/employees/link")
    @login_required
    def employee_link():
        try:
            employee_id = int(request.form.get("employee_id", ""))
        except ValueError:
            flash(t("Выберите сотрудника из списка."))
            return _redirect_employees()
        require_employee(employee_id)
        try:
            store.link_login(request.form.get("domain", ""), request.form.get("user", ""), employee_id)
        except ValueError as exc:
            flash(t(str(exc)))
            return _redirect_employees()
        store.audit(current_user(), "login-link", f"{request.form.get('domain', '')}\\{request.form.get('user', '')} -> #{employee_id}")
        flash(t("Логин привязан."))
        return _redirect_employees()

    @app.post("/employees/ignore")
    @login_required
    def employee_ignore():
        domain, user = request.form.get("domain", ""), request.form.get("user", "")
        # An office-limited assistant may only dismiss logins they can actually see.
        if scope() is not None and not any(
            u.domain == domain and u.user == user for u, _office in visible_unmapped()
        ):
            abort(404)
        store.ignore_login(domain, user)
        store.audit(current_user(), "login-ignore", f"{domain}\\{user}")
        flash(t("Логин скрыт из списка новых (служебная учётка)."))
        return _redirect_employees()

    @app.route("/employees/<int:employee_id>", methods=["GET", "POST"])
    @login_required
    def employee_edit(employee_id: int):
        emp = require_employee(employee_id)
        if request.method == "POST":
            office = request.form.get("office", "")
            if not office_ok(office):
                flash(t("Выберите офис."))
                return redirect(url_for("employee_edit", employee_id=employee_id))
            try:
                store.update_employee(
                    employee_id,
                    full_name=request.form.get("full_name", ""),
                    job_title=request.form.get("job_title", ""),
                    dep=request.form.get("dep", ""),
                    office=office,
                    default_status=request.form.get("default_status", "auto"),
                    start_date=_parse_date(request.form.get("start_date")),
                    active=request.form.get("active") == "1",
                    sort_order=None,      # the place in the list is changed below, by № (not by a raw sort number)
                    hr_only=(request.form.get("hr_only") == "1") if is_admin() else None,
                    name_en=request.form.get("name_en", ""),
                    no_attendance=request.form.get("no_attendance") == "1",
                )
            except ValueError as exc:
                flash(t(str(exc)))
                return redirect(url_for("employee_edit", employee_id=employee_id))
            store.audit(current_user(), "employee-edit", f"#{employee_id} {request.form.get('full_name', '').strip()}")
            position, was = _int_or_none(request.form.get("position")), _int_or_none(request.form.get("position_was"))
            if position is not None and position >= 1 and position != was:
                if move_in_list(employee_id, position=position):
                    pos, _n = list_position(store.get_employee(employee_id, include_hr_only=True))
                    store.audit(current_user(), "employee-move", f"#{employee_id} {request.form.get('full_name', '').strip()} -> {pos}")
            flash(t("Сохранено."))
            return redirect(url_for("employees_page", _anchor=f"e{employee_id}"))
        logins = store.logins_by_employee().get(employee_id, [])
        can_delete = scope() is None  # admin and assistants without an office limit only
        return render_template(
            "employee_edit.html", emp=emp, logins=logins, position=list_position(emp), legal=is_legal(emp.dep), offices=allowed_offices(), deps=dep_choices(),
            can_delete=can_delete, data_counts=store.employee_data_counts(employee_id) if can_delete else None,
            can_hr_only=is_admin(), handovers=handover_rows(emp, logins), today=today_local(),
        )

    def handover_rows(emp, logins) -> list[dict]:
        """The periods of the card, each with the number of packets it ignores (raw count over the logins of the employee)."""
        etz = ZoneInfo(repository.office_timezone(emp.office))
        rows = store.list_handovers(emp.id)
        for h in rows:
            a = datetime.combine(h["start"], datetime.min.time(), tzinfo=etz).astimezone(timezone.utc)
            b = datetime.combine(h["end"] + timedelta(days=1), datetime.min.time(), tzinfo=etz).astimezone(timezone.utc)
            h["packets"] = sum(repository.count_packets(d, u, a, b, h["host"]) for d, u in logins)
            h["days"] = (h["end"] - h["start"]).days + 1
        return rows

    @app.post("/employees/<int:employee_id>/handover")
    @login_required
    def employee_handover_add(employee_id: int):
        emp = require_employee(employee_id)
        start, end = _parse_date(request.form.get("start")), _parse_date(request.form.get("end"))
        if start is None or end is None:
            flash(t("Укажите даты «с» и «по»."))
        elif not store.logins_by_employee().get(employee_id):
            flash(t("У сотрудника нет привязанного логина: передавать нечего."))
        else:
            try:
                store.add_handover(employee_id, start, end, request.form.get("host", ""), request.form.get("note", ""), current_user())
                store.audit(current_user(), "handover-add", f"#{employee_id} {emp.full_name}: {start.isoformat()}..{end.isoformat()}"
                            + (f", компьютер {request.form.get('host', '').strip()}" if request.form.get("host", "").strip() else ""))
                flash(t("Сохранено: время с {start} по {end} не считается рабочим.", start=start.strftime("%d.%m.%Y"), end=end.strftime("%d.%m.%Y")))
            except ValueError as exc:
                flash(t(str(exc)))
        return redirect(url_for("employee_edit", employee_id=employee_id))

    @app.post("/employees/<int:employee_id>/handover/<int:handover_id>/delete")
    @login_required
    def employee_handover_delete(employee_id: int, handover_id: int):
        emp = require_employee(employee_id)
        gone = store.delete_handover(employee_id, handover_id)
        if gone is None:
            abort(404)
        store.audit(current_user(), "handover-delete", f"#{employee_id} {emp.full_name}: {gone['start']}..{gone['end']}")
        flash(t("Передача компьютера отменена: время этих дней снова считается."))
        return redirect(url_for("employee_edit", employee_id=employee_id))

    @app.post("/employees/<int:employee_id>/delete")
    @login_required
    def employee_delete(employee_id: int):
        # Deleting is irreversible, so it is reserved for admin and assistants who see every office.
        if scope() is not None:
            abort(403)
        emp = require_employee(employee_id)
        if request.form.get("confirm") != "1":
            flash(t("Удаление не выполнено: подтвердите галочкой."))
            return redirect(url_for("employee_edit", employee_id=employee_id))
        counts = store.delete_employee(employee_id, ignore_logins=request.form.get("ignore_logins") == "1")
        if counts is None:
            abort(404)
        store.audit(
            current_user(),
            "employee-delete",
            f"#{employee_id} {emp.full_name} ({emp.office}): отметок {counts['marks']}, опозданий {counts['late']}, "
            f"обучений {counts['training']}, логинов {counts['logins']}",
        )
        flash(t("Сотрудник «{name}» удалён вместе с отметками ({n}).", name=emp.full_name, n=counts["marks"] + counts["late"] + counts["training"]))
        return _redirect_employees()

    @app.post("/employees/<int:employee_id>/login")
    @login_required
    def employee_add_login(employee_id: int):
        require_employee(employee_id)
        user = request.form.get("user", "").strip()
        if not user:
            flash(t("Укажите логин."))
        else:
            try:
                store.link_login(request.form.get("domain", ""), user, employee_id)
                store.audit(current_user(), "login-link", f"{request.form.get('domain', '')}\\{user} -> #{employee_id}")
                flash(t("Логин привязан."))
            except ValueError as exc:
                flash(t(str(exc)))
        return redirect(url_for("employee_edit", employee_id=employee_id))

    @app.post("/employees/<int:employee_id>/unlink")
    @login_required
    def employee_unlink(employee_id: int):
        require_employee(employee_id)
        domain, user = request.form.get("domain", ""), request.form.get("user", "")
        # Only a login that really belongs to this (permitted) employee can be detached.
        if (domain.strip().lower(), user.strip().lower()) in {
            (d.strip().lower(), u.strip().lower()) for d, u in store.logins_by_employee().get(employee_id, [])
        }:
            store.unlink_login(domain, user)
            store.audit(current_user(), "login-unlink", f"{domain}\\{user}")
            flash(t("Логин отвязан."))
        return redirect(url_for("employee_edit", employee_id=employee_id))

    # ------------------------------------------------------------------ logs
    @app.get("/logs")
    @login_required
    def logs_page():
        # Журнал содержит действия по всем офисам, поэтому — только admin и ассистентам без ограничения по офисам.
        if scope() is not None:
            abort(403)
        fmt_dt = "%Y-%m-%d %H:%M:%S" if current_lang() == "en" else "%d.%m.%Y %H:%M:%S"
        a = request.args
        day_from, day_to = _parse_date(a.get("from")), _parse_date(a.get("to"))
        since = datetime.combine(day_from, datetime.min.time(), tzinfo=tz) if day_from else None
        until = datetime.combine(day_to + timedelta(days=1), datetime.min.time(), tzinfo=tz) if day_to else None
        per_page = 50
        page = max(1, _int_or_none(a.get("page")) or 1)
        username, action, text = a.get("user", ""), a.get("action", ""), a.get("q", "")
        rows, total = store.audit_query(
            username=username, action=action, text=text, since_utc=since, until_utc=until,
            limit=per_page, offset=(page - 1) * per_page,
        )
        pages = max(1, -(-total // per_page))
        if page > pages:
            page = pages
            rows, total = store.audit_query(
                username=username, action=action, text=text, since_utc=since, until_utc=until,
                limit=per_page, offset=(page - 1) * per_page,
            )
        params = {k: v for k, v in (("user", username), ("action", action), ("q", text),
                                    ("from", day_from.isoformat() if day_from else ""),
                                    ("to", day_to.isoformat() if day_to else "")) if v}
        return render_template(
            "logs.html",
            rows=[{**r, "label": t(r["label"]) if r["action"] in AUDIT_LABELS else r["label"], "when": r["at_utc"].astimezone(tz).strftime(fmt_dt)} for r in rows],
            total=total, page=page, pages=pages, per_page=per_page, settings_tz=settings.timezone,
            users=store.audit_users(),
            actions=[(c, t(AUDIT_LABELS[c]) if c in AUDIT_LABELS else c) for c in store.audit_actions()],
            f_user=username, f_action=action, f_q=text,
            f_from=day_from.isoformat() if day_from else "", f_to=day_to.isoformat() if day_to else "",
            params=params,
        )

    # ------------------------------------------------------------------ calendar
    @app.get("/calendar")
    @login_required
    def calendar_page():
        today = today_local()
        # The grid is one long strip: 3 months back and 4 months forward of the anchor date
        # (today by default), scrolled so the anchor day sits right next to the name column.
        anchor = _parse_date(request.args.get("center")) or today
        year, month = _int_or_none(request.args.get("year")), _int_or_none(request.args.get("month"))
        if year and month and 1 <= month <= 12 and 2000 <= year <= 2100 and not request.args.get("center"):
            anchor = date(year, month, 1)  # old links (?year=&month=) still work
        if not (2000 <= anchor.year <= 2100):
            anchor = today
        first_day = _shift_months(anchor, -3)
        last_day = _shift_months(anchor, 4)
        days = [first_day + timedelta(days=i) for i in range((last_day - first_day).days + 1)]

        mine = allowed_offices()
        office_filter = request.args.get("office", "")
        if office_filter not in mine:
            office_filter = ""
        employees = by_department([e for e in sorted_employees() if not office_filter or e.office == office_filter])
        ids = {e.id for e in employees}
        marks: dict[str, dict[str, str]] = {}
        for (emp_id, d), kind in store.get_absences(first_day, last_day, plan=True).items():
            if emp_id in ids:
                marks.setdefault(str(emp_id), {})[d.isoformat()] = kind
        late: dict[str, dict[str, str]] = {}
        for (emp_id, d), reason in store.get_late(first_day, last_day).items():
            if emp_id in ids:
                late.setdefault(str(emp_id), {})[d.isoformat()] = reason
        training: dict[str, dict[str, list[str]]] = {}
        for (emp_id, d), (t_from, t_to) in store.get_training(first_day, last_day).items():
            if emp_id in ids:
                training.setdefault(str(emp_id), {})[d.isoformat()] = [t_from, t_to]
        holiday_offices = [office_filter] if office_filter else mine
        holidays: dict[str, dict[str, str]] = {}
        for (office, d), name in store.get_holidays(first_day, last_day).items():
            if office in holiday_offices:
                holidays.setdefault(office, {})[d.isoformat()] = name

        cal_data = {
            "first": first_day.isoformat(),
            "last": last_day.isoformat(),
            "anchor": anchor.isoformat(),
            "today": today.isoformat(),
            "employees": [{"id": e.id, "name": e.full_name, "office": e.office, "job": e.job_title, "dep": (e.dep or "").strip()} for e in employees],
            "holidayOffices": holiday_offices,
            "marks": marks,
            "late": late,
            "training": training,
            "holidays": holidays,
            "moves": store.get_day_moves(first_day, last_day).by_office(holiday_offices),
            "reasons": store.list_late_reasons(),
            "labels": ui_labels(),
            "short": _KIND_SHORT_EN if current_lang() == "en" else _KIND_SHORT,
            "kinds": list(KINDS),
            "urls": {
                "set": url_for("calendar_api_set"),
                "late": url_for("calendar_api_late"),
                "training": url_for("calendar_api_training"),
                "reasons": url_for("calendar_api_late_reasons"),
                "holiday": url_for("calendar_api_holiday"),
                "allin": url_for("calendar_api_allin"),
            },
        }
        return render_template(
            "calendar.html",
            cal_data=cal_data,
            today=today,
            anchor=anchor,
            employees=employees,
            kinds=KINDS,
            kind_labels=ui_labels(),
            offices=mine,
            office_filter=office_filter,
            reasons=cal_data["reasons"],
            all_employees=sorted_employees(),
            employee_groups=employee_groups(by_department(sorted_employees())),
            default_range_start=today.isoformat(),
        )

    @app.post("/calendar/api/set")
    @login_required
    def calendar_api_set():
        payload = request.get_json(silent=True) or {}
        start, end = _parse_date(payload.get("start")), _parse_date(payload.get("end"))
        kind = payload.get("kind")
        employee_id = _int_or_none(payload.get("employee_id"))
        if start is None or end is None or employee_id is None or not (kind == "clear" or kind in KINDS):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if not emp_ok(store.get_employee(employee_id)):
            return jsonify({"ok": False, "error": t("Сотрудник не найден.")}), 404
        try:
            days = store.set_range(employee_id, start, end, None if kind == "clear" else kind, current_user())
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True, "days": days})

    @app.post("/calendar/api/late")
    @login_required
    def calendar_api_late():
        payload = request.get_json(silent=True) or {}
        start, end = _parse_date(payload.get("start")), _parse_date(payload.get("end"))
        kind = payload.get("kind")
        employee_id = _int_or_none(payload.get("employee_id"))
        if start is None or end is None or employee_id is None or kind not in ("late", "clear"):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if not emp_ok(store.get_employee(employee_id)):
            return jsonify({"ok": False, "error": t("Сотрудник не найден.")}), 404
        try:
            days = store.set_late(
                employee_id, start, end, payload.get("reason") or "", clear=(kind == "clear"), username=current_user()
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True, "days": days})

    @app.post("/calendar/api/training")
    @login_required
    def calendar_api_training():
        payload = request.get_json(silent=True) or {}
        start, end = _parse_date(payload.get("start")), _parse_date(payload.get("end"))
        kind = payload.get("kind")
        employee_id = _int_or_none(payload.get("employee_id"))
        if start is None or end is None or employee_id is None or kind not in ("training", "clear"):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if not emp_ok(store.get_employee(employee_id)):
            return jsonify({"ok": False, "error": t("Сотрудник не найден.")}), 404
        try:
            days = store.set_training(
                employee_id, start, end, str(payload.get("time_from") or ""), str(payload.get("time_to") or ""),
                clear=(kind == "clear"), username=current_user(),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True, "days": days})

    # ------------------------------------------------------------------ "Сводка дня" (Word)
    def summary_today_of(office: str) -> date:
        tzname = (settings.office_groups.get(office) or {}).get("timezone") or settings.timezone
        return datetime.now(ZoneInfo(tzname)).date()

    @app.get("/calendar/summary.docx")
    @login_required
    def calendar_summary_docx():
        mine = allowed_offices()
        office = request.args.get("office") or ""
        if office in mine:
            offices = [office]
        else:  # a foreign office is ignored, never exposed
            # the page without an office filter also shows people whose office is not in config.json: list them too
            offices = mine + list(dict.fromkeys(e.office for e in sorted_employees() if e.office not in mine))
        if not offices:
            abort(404)
        lines = daily_summary.build_lines(store, offices, summary_today_of, settings.daily_summary)
        day = summary_today_of(offices[0])
        store.audit(current_user(), "daily-summary", f"{day.isoformat()}: {', '.join(offices)}")
        return send_file(
            io.BytesIO(make_docx(lines)),
            as_attachment=True,
            download_name=f"Office_schedule_{day.isoformat()}.docx",
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    # ------------------------------------------------------------------ "All IN"
    @app.get("/calendar/api/allin")
    @login_required
    def calendar_api_allin():
        start, end = _parse_date(request.args.get("from")), _parse_date(request.args.get("to"))
        if start is None or end is None or end < start:
            return jsonify({"ok": False, "error": t("Укажите период: дата «с» не позже даты «по».")}), 400
        if (end - start).days + 1 > allin.MAX_DAYS:
            return jsonify({"ok": False, "error": t("Период не может быть длиннее года.")}), 400
        max_absent = _int_or_none(request.args.get("max"))
        if max_absent is None:
            max_absent = 0
        if not (0 <= max_absent <= 1000):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        kinds = [k for k in (request.args.get("kinds") or "").split(",") if k in allin.ALL_KINDS]
        if not kinds:
            return jsonify({"ok": False, "error": t("Выберите, что считать отсутствием.")}), 400
        office = request.args.get("office") or ""
        if office and not office_ok(office):
            return jsonify({"ok": False, "error": t("Выберите офис.")}), 404
        people = [e for e in sorted_employees() if not office or e.office == office]
        ids = {e.id for e in people}
        marks = {k: v for k, v in store.get_absences(start, end).items() if k[0] in ids}
        late = {k: v for k, v in store.get_late(start, end).items() if k[0] in ids}
        training = {k: v for k, v in store.get_training(start, end).items() if k[0] in ids}
        holidays = [k for k in store.get_holidays(start, end) if k[0] in {e.office for e in people}]
        result = allin.compute_allin(people, marks, late, training, holidays, start, end, kinds, max_absent, store.get_day_moves(start, end))
        return jsonify({"ok": True, "people": len(people), **result})

    @app.post("/calendar/api/late-reasons")
    @login_required
    def calendar_api_late_reasons():
        """Add or remove an entry of the Late-arrival reason drop-down (shared by all assistants)."""
        payload = request.get_json(silent=True) or {}
        action = payload.get("action")
        try:
            if action == "add":
                store.add_late_reason(payload.get("text") or "", current_user())
            elif action == "delete":
                reason_id = _int_or_none(payload.get("id"))
                if reason_id is None or not store.delete_late_reason(reason_id, current_user()):
                    return jsonify({"ok": False, "error": t("Причина не найдена.")}), 404
            else:
                return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True, "reasons": store.list_late_reasons()})

    @app.post("/calendar/api/holiday")
    @login_required
    def calendar_api_holiday():
        payload = request.get_json(silent=True) or {}
        start, end = _parse_date(payload.get("start")), _parse_date(payload.get("end"))
        kind = payload.get("kind")
        office = payload.get("office", "")
        if start is None or end is None or kind not in ("holiday", "clear"):
            return jsonify({"ok": False, "error": t("Некорректные данные.")}), 400
        if not office_ok(office):
            return jsonify({"ok": False, "error": t("Нет доступа к этому офису.")}), 403
        try:
            n = store.set_holidays(
                [office], start, end, payload.get("name") or "", clear=(kind == "clear"), username=current_user()
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": t(str(exc))}), 400
        return jsonify({"ok": True, "days": n})

    @app.post("/calendar/range")
    @login_required
    def calendar_range():
        start, end = _parse_date(request.form.get("start")), _parse_date(request.form.get("end"))
        kind = request.form.get("kind", "")
        employee_id = _int_or_none(request.form.get("employee_id"))
        valid_kind = kind in ("clear", "late", "late-clear", "training", "training-clear") or kind in KINDS
        if start is None or end is None or employee_id is None or not valid_kind:
            flash(t("Заполните сотрудника, даты и тип отметки."))
            return redirect(url_for("calendar_page"))
        require_employee(employee_id)
        try:
            if kind in ("training", "training-clear"):
                days = store.set_training(
                    employee_id, start, end, request.form.get("time_from", ""), request.form.get("time_to", ""),
                    clear=(kind == "training-clear"), username=current_user(),
                )
            elif kind in ("late", "late-clear"):
                days = store.set_late(
                    employee_id, start, end, request.form.get("late_reason", ""),
                    clear=(kind == "late-clear"), username=current_user(),
                )
            else:
                days = store.set_range(employee_id, start, end, None if kind == "clear" else kind, current_user())
        except ValueError as exc:
            flash(t(str(exc)))
            return redirect(url_for("calendar_page"))
        what = {"clear": t("очищено"), "late": "Late arrival", "late-clear": t("Late arrival снят"),
                "training": t("Обучение"), "training-clear": t("Обучение снято")}.get(kind) or ui_labels()[kind]
        flash(t("Готово: {days} дн. ({what}).", days=days, what=what))
        lo = min(start, end)
        return redirect(url_for("calendar_page", center=lo.isoformat()))

    @app.post("/calendar/holiday")
    @login_required
    def calendar_holiday_form():
        start, end = _parse_date(request.form.get("start")), _parse_date(request.form.get("end"))
        chosen = [o for o in request.form.getlist("office") if o]
        clear = request.form.get("action") == "clear"
        if start is None or end is None or not chosen:
            flash(t("Укажите даты и хотя бы один офис."))
            return redirect(url_for("calendar_page"))
        if not all(office_ok(o) for o in chosen):
            abort(403)
        try:
            n = store.set_holidays(chosen, start, end, request.form.get("name", ""), clear=clear, username=current_user())
        except ValueError as exc:
            flash(t(str(exc)))
            return redirect(url_for("calendar_page"))
        flash(t("Праздники сняты: {n} дн.·офис.", n=n) if clear else t("Праздники отмечены: {n} дн.·офис.", n=n))
        lo = min(start, end)
        return redirect(url_for("calendar_page", center=lo.isoformat()))


def _list_attendance_reports(output_folder: str) -> list[dict]:
    folder = Path(output_folder)
    if not folder.is_dir():
        return []
    entries = [
        {"name": f.name, "mtime": f.stat().st_mtime}
        for f in folder.glob("attendance_*.xlsx")
        if _SAFE_ATTENDANCE_FILENAME.match(f.name)
    ]
    entries.sort(key=lambda e: e["mtime"], reverse=True)
    return entries[:200]

"""
/public/calendar — a read-only calendar that needs NO login (config "public_calendar").

It shows a YEAR AHEAD (v5.44): from the first day of the previous month to the last day of the month a year from now
(in December 2026: 1 November 2026 – 31 December 2027), for every employee (with the job title, v5.45), using the same marks
the assistants make on the editable calendar (office, remote, vacation, business trip, new
employee, office holidays) plus the informational ones (Обучение with its hours, Late arrival).

Because anybody who can reach the web port can open it, it is deliberately thin:
  * GET only — nothing on it can change data, there is no form and no API behind it;
  * no logins, no hours worked, no reports (the job title IS shown since v5.45 — the "Должность" column and the filter by it;
    the same titles are on the published team page anyway);
  * sick leave is health information, so by default it is shown as a neutral grey
    "Отсутствует" (config public_calendar.show_sick = true shows "Больничный");
  * the reason of a Late arrival is never sent;
  * "enabled": false switches the page off (404); "offices": [...] limits it to some offices.
The real values for hidden items never leave the server (they are masked before the page is built).

v5.45: a filter in the browser (nothing is sent to the server): by position, department and "my colleagues" (a star next to
the name; the list is kept in the browser's localStorage), plus the row "Нет на месте (из показанных)" — how many of the people
left by the filter are away that day (vacation, planned vacation, sick/absent, business trip) and who, to see overlaps at once.
"""
from __future__ import annotations

import calendar as pycalendar
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import abort, make_response, render_template, request

from server.attendance_db import UI_LABELS
from server.departments import sort_by_department
from server.i18n import current_lang, t

_SHORT = {"office": "О", "remote": "У", "vacation": "Отп", "vplan": "Отп*", "sick": "Б", "trip": "К", "new": "Н", "absent": "Отс"}
_SHORT_EN = {"office": "Of", "remote": "R", "vacation": "Vac", "vplan": "Vac*", "sick": "S", "trip": "T", "new": "N", "absent": "Abs"}


MONTHS_BACK = 1     # the page starts on the 1st of the previous month ...
MONTHS_AHEAD = 12   # ... and ends on the last day of the month a year from now (vacation planning)


def calendar_range(today: date) -> tuple[date, date]:
    """First and last day shown: the 1st of the month MONTHS_BACK before today's, the last day of the month MONTHS_AHEAD after."""
    m0 = today.year * 12 + today.month - 1
    a, b = m0 - MONTHS_BACK, m0 + MONTHS_AHEAD + 1
    return date(a // 12, a % 12 + 1, 1), date(b // 12, b % 12 + 1, 1) - timedelta(days=1)


def register_public_calendar(app, *, settings, repository, store) -> None:
    cfg = settings.public_calendar or {"enabled": True, "show_sick": False, "offices": None}
    if not cfg["enabled"]:
        return  # the route does not exist (404)
    tz = ZoneInfo(settings.timezone)
    def make_labels() -> dict:
        labels = {k: t(v) for k, v in UI_LABELS.items()}
        labels["absent"] = t("Отсутствует")
        if not cfg["show_sick"]:
            labels.pop("sick", None)
        return labels

    @app.get("/public/calendar")
    def public_calendar():
        labels = make_labels()
        today = datetime.now(tz).date()
        first, last = calendar_range(today)

        names = repository.office_group_order()
        offices = [o for o in names if cfg["offices"] is None or o in cfg["offices"]]
        office_filter = request.args.get("office", "")
        if office_filter not in offices:
            office_filter = ""
        shown = [office_filter] if office_filter else offices

        order = {n: i for i, n in enumerate(names)}
        people = sort_by_department(sorted(   # внутри офиса — по отделам: Legal, Corp, Admin, прочие, без отдела
            (e for e in store.list_employees() if e.office in shown),
            key=lambda e: (order.get(e.office, len(order)), e.sort_order, e.id),
        ))
        ids = {e.id for e in people}
        marks: dict[str, dict[str, str]] = {}
        for (emp_id, d), kind in store.get_absences(first, last, plan=True).items():
            if emp_id in ids:
                if kind == "sick" and not cfg["show_sick"]:
                    kind = "absent"
                marks.setdefault(str(emp_id), {})[d.isoformat()] = kind
        late: dict[str, dict[str, str]] = {}
        for (emp_id, d), _reason in store.get_late(first, last).items():
            if emp_id in ids:
                late.setdefault(str(emp_id), {})[d.isoformat()] = ""  # the reason is never sent
        training: dict[str, dict[str, list[str]]] = {}
        for (emp_id, d), (t_from, t_to) in store.get_training(first, last).items():
            if emp_id in ids:
                training.setdefault(str(emp_id), {})[d.isoformat()] = [t_from, t_to]
        holidays: dict[str, dict[str, str]] = {}
        for (office, d), name in store.get_holidays(first, last).items():
            if office in shown:
                holidays.setdefault(office, {})[d.isoformat()] = name

        data = {
            "first": first.isoformat(), "last": last.isoformat(), "today": today.isoformat(),
            "employees": [{"id": e.id, "name": e.full_name, "office": e.office, "dep": (e.dep or "").strip(),
                           "pos": " ".join((e.job_title or "").split())} for e in people],
            "holidayOffices": shown, "marks": marks, "late": late, "training": training, "holidays": holidays,
            "moves": store.get_day_moves(first, last).by_office(shown),
            "labels": labels, "short": _SHORT_EN if current_lang() == "en" else _SHORT,
        }
        resp = make_response(render_template(
            "public_calendar.html", data=data, offices=offices, office_filter=office_filter, today=today,
            q=" ".join(request.args.get("q", "").split())[:80],
            legend=[(k, labels[k]) for k in ("office", "remote", "vacation", "vplan", "sick", "absent", "trip", "new") if k in labels
                    and (k != "absent" or not cfg["show_sick"])],
        ))
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

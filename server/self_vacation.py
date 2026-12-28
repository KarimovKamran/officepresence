"""
The self-service vacation page: an employee marks his OWN planned vacation, it appears in the HR calendar as PV
("запланирован сотрудником"). It is a separate small program with its own port (officepresence-self.service, 8181 by
default), so that the main dashboard port is not the one handed out to everybody.

* No login. The employee is recognised by his COMPUTER: the page sees the IP of the browser, takes the Windows account whose
  agent sent a packet from that IP lately (config "self_vacation": identify_window_minutes, 60 by default) and looks it up
  in the employee list (the same "login -> employee" table as the rest of the project). There is NO field to choose a person:
  the identity is taken from the connection on every request, never from the form. If the address is unknown, shared by
  several accounts, or the account is not mapped to an employee, the page says so and does nothing.
* He can add a future period (from - to) and take back his own planned periods. Only PV is written, only on days that have no
  mark yet: nothing HR or an assistant put (V, TD, S, remote...) is ever overwritten, and only PV can be taken back.
* He sees the counters of his vacation year (entitled / taken / planned / under review / left), as HR does.
* Every change is written to the audit log ("Логи") under the name "self:DOMAIN\\user".

Do NOT put this program behind a reverse proxy that hides the client address (it uses the connection's own address, never
X-Forwarded-For: that header can be written by anybody).
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for  # noqa: E402

from server.attendance_db import HR_UI_LABELS, UI_LABELS, AttendanceStore, _norm  # noqa: E402
from server.db import PresenceRepository  # noqa: E402
from server.i18n import register_i18n, t  # noqa: E402
from server.settings import DEFAULT_CONFIG_PATH, Settings, load_settings  # noqa: E402
from server.vacation import accrual, compute_counters, load_rules  # noqa: E402

# kinds shown to the employee (his own upcoming periods) and how to call them
_SHOWN = ("pv", "pvw", "vacation", "sl", "ul")
_FAR_FUTURE_DAYS = 800


@dataclass
class Who:
    status: str                      # ok | no-ip | unknown-ip | ambiguous | unmapped | inactive
    employee: object = None
    domain: str = ""
    user: str = ""
    host: str = ""


def normalize_ip(addr: Optional[str]) -> str:
    """"::ffff:10.1.2.3" -> "10.1.2.3"; garbage -> ""."""
    try:
        ip = ipaddress.ip_address((addr or "").strip())
    except ValueError:
        return ""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


def identify(store: AttendanceStore, addr: Optional[str], window_minutes: int, now: Optional[datetime] = None) -> Who:
    ip = normalize_ip(addr)
    if not ip:
        return Who("no-ip")
    now = now or datetime.now(timezone.utc)
    rows = store.logins_from_ip(ip, now - timedelta(minutes=window_minutes))
    if not rows:
        return Who("unknown-ip")
    if len({(_norm(d), _norm(u)) for d, u, _h, _s in rows}) > 1:
        return Who("ambiguous")
    domain, user, host, _seen = rows[0]
    emp = store.employee_for_login(domain, user)
    if emp is None:
        return Who("unmapped", None, domain, user, host)
    if not emp.active:
        return Who("inactive", emp, domain, user, host)
    return Who("ok", emp, domain, user, host)


def _runs(days: list[date]) -> list[tuple[date, date]]:
    """Sorted days -> [(first, last)] of consecutive calendar days."""
    out: list[tuple[date, date]] = []
    for d in sorted(days):
        if out and d == out[-1][1] + timedelta(days=1):
            out[-1] = (out[-1][0], d)
        else:
            out.append((d, d))
    return out


def _parse(value: str) -> Optional[date]:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _problem(status: str) -> str:
    return {
        "no-ip": t("Не удалось определить адрес вашего компьютера."),
        "unknown-ip": t("Ваш компьютер не найден. Поработайте за компьютером несколько минут и нажмите «Обновить». Если не помогает — обратитесь в IT."),
        "ambiguous": t("С этого адреса недавно работали разные пользователи, поэтому определить, кто вы, нельзя. Обратитесь в IT или к HR."),
        "unmapped": t("Ваша учётная запись не сопоставлена с сотрудником. Обратитесь в IT или к HR."),
        "inactive": t("Ваша карточка сотрудника отключена. Обратитесь к HR."),
    }.get(status, "")


def create_self_app(settings: Settings | None = None) -> Flask:
    settings = settings or load_settings(DEFAULT_CONFIG_PATH)
    if not settings.web_secret_key:
        raise RuntimeError("web_secret_key is not set in config.json.")
    cfg = getattr(settings, "self_vacation", None) or {"enabled": True, "port": 8181, "identify_window_minutes": 60, "max_days": 60}

    app = Flask(__name__)
    # Its own cookie name and its own key: the cookie of another port of the same host (the dashboard) must neither be
    # overwritten by this page nor be accepted by it.
    app.config["SESSION_COOKIE_NAME"] = "op_self"
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.secret_key = hmac.new(settings.web_secret_key.encode("utf-8"), b"officepresence-self-vacation", hashlib.sha256).hexdigest()
    register_i18n(app)
    # The survey form (a page on the portal) posts its answers here: POST /survey/api/submit/<id>, see server/surveys.py.
    from server.surveys import register_survey_receiver  # noqa: E402

    register_survey_receiver(app, settings=settings)
    if not cfg["enabled"]:
        return app  # no vacation page: everything but the survey intake is 404

    store = AttendanceStore(settings.database_path)
    repository = PresenceRepository(settings.database_path, office_groups=settings.office_groups, default_timezone=settings.timezone)
    rules = getattr(settings, "vacation", None) or load_rules(None)

    def _csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_hex(16)
            session["csrf_token"] = token
        return token

    app.jinja_env.globals["csrf_token"] = _csrf_token

    @app.before_request
    def _check_csrf():
        if request.method != "POST" or request.endpoint == "survey_submit":   # the survey comes from another site: it has its own Origin check
            return None
        sent = request.form.get("csrf_token") or ""
        expected = session.get("csrf_token") or ""
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, description="CSRF token missing or invalid. Reload the page and try again.")
        return None

    @app.after_request
    def _headers(resp):
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
            resp.headers["X-Robots-Tag"] = "noindex, nofollow"
            resp.headers["X-Frame-Options"] = "DENY"
        return resp

    def who_am_i() -> Who:
        # the connection's own address; never a header the client can write
        return identify(store, request.remote_addr, cfg["identify_window_minutes"])

    def today_for(emp) -> date:
        return datetime.now(ZoneInfo(repository.office_timezone(emp.office))).date()

    def actor(who: Who) -> str:
        return f"self:{who.domain}\\{who.user}" if who.domain else f"self:{who.user}"

    def own_marks(emp, today: date) -> dict:
        lo, hi = date(today.year - 1, 1, 1), date(today.year + 3, 12, 31)
        return {d: k for (eid, d), k in store.get_absences(lo, hi, raw=True).items() if eid == emp.id}

    @app.get("/")
    def home():
        who = who_am_i()
        if who.status != "ok":
            return render_template("self_vacation.html", who=who, problem=_problem(who.status))
        emp = who.employee
        today = today_for(emp)
        marks = own_marks(emp, today)
        hol = {emp.office: {d for (o, d) in store.get_holidays(date(today.year - 1, 1, 1), date(today.year + 2, 12, 31)) if o == emp.office}}
        moves = store.get_day_moves(date(today.year - 1, 1, 1), date(today.year + 2, 12, 31))
        # days HR wrote off only lower the numbers; they are not listed on the page
        writeoffs = {(eid, d) for eid, d in store.hr_get_writeoffs(date(today.year - 1, 1, 1), date(today.year + 3, 12, 31)) if eid == emp.id}
        counters = compute_counters([emp], {(emp.id, d): k for d, k in marks.items()}, hol, rules, today, writeoffs=writeoffs, moves=moves)[emp.id]
        # what to plan for next year: next year's days (by the rules, without carry) + what is left of this year
        rule = rules.for_office(emp.office)
        nxt = today.year + 1
        next_days = accrual(rule, emp, nxt, date(nxt, 12, 31))["year"] if rule.accrual != "formula" else counters["ent"]
        working = rule.count == "working"
        planned_next = sum(1 for d, k in marks.items() if d.year == nxt and k in ("vacation", "pv", "pvw")
                           and (not working or (moves.workday(emp.office, d) and d not in hol[emp.office])))
        planned_next += sum(1 for _eid, d in writeoffs if d.year == nxt and marks.get(d) not in ("vacation", "pv", "pvw")
                            and (not working or (moves.workday(emp.office, d) and d not in hol[emp.office])))
        left_now = max(0.0, counters["rest"])
        plan = {"year": nxt, "next_days": round(next_days + 1e-9, 2), "carry": round(left_now + 1e-9, 2),
                "total": round(next_days + left_now + 1e-9, 2), "planned": planned_next,
                "to_plan": round(next_days + left_now - planned_next + 1e-9, 2)}
        periods = []                                   # his upcoming and running periods (a running one from its real start)
        for kind in _SHOWN:
            for first, last in _runs([d for d, k in marks.items() if k == kind]):
                if last >= today:
                    periods.append({"kind": kind, "first": first, "last": last, "days": (last - first).days + 1})
        periods.sort(key=lambda p: (p["first"], p["kind"]))
        for p in periods:
            p["cancel_from"] = max(p["first"], today) if p["kind"] == "pv" else None
        mark = store.mark_info(emp.id, today)             # (kind, who put it) of TODAY
        mine = bool(mark and mark[0] == "remote" and mark[1].startswith("self:"))
        mark_label = ""
        if mark and mark[0] != "remote":
            mark_label = {**UI_LABELS, **HR_UI_LABELS}.get(mark[0], mark[0])
        return render_template(
            "self_vacation.html", who=who, problem="", emp=emp, today=today, max_date=today + timedelta(days=_FAR_FUTURE_DAYS),
            counters=counters, plan=plan, periods=periods, max_days=cfg["max_days"], today_mark=mark[0] if mark else "", today_mine=mine,
            today_label=mark_label,
        )

    @app.post("/remote")
    def remote():
        """"I work from home today": the mark "Удалёнка" for TODAY (the day of the employee's own office), or taking it back."""
        who = who_am_i()
        if who.status != "ok":
            flash(_problem(who.status))
            return redirect(url_for("home"))
        emp = who.employee
        today = today_for(emp)
        if request.form.get("action") == "clear":
            flash(t("Отметка об удалённой работе снята.") if store.self_clear_remote(emp.id, today, actor(who))
                  else t("Снимать нечего: отметку об удалёнке поставили не вы."))
        else:
            res = store.self_set_remote(emp.id, today, actor(who))
            flash({"added": t("Готово: сегодня вы отмечены как работающий удалённо. Отметка появилась в календаре."),
                   "already": t("Сегодня вы уже отмечены как работающий удалённо."),
                   "blocked": t("На сегодня в календаре уже стоит другая отметка, её меняет HR или ассистент.")}[res])
        return redirect(url_for("home"))

    @app.post("/plan")
    def plan():
        who = who_am_i()
        if who.status != "ok":
            flash(_problem(who.status))
            return redirect(url_for("home"))
        emp = who.employee
        today = today_for(emp)
        start, end = _parse(request.form.get("start", "")), _parse(request.form.get("end", ""))
        if start is None or end is None:
            flash(t("Укажите даты «с» и «по»."))
        elif start < today:
            flash(t("Дата начала не может быть в прошлом: прошедшие дни отмечает HR."))
        elif end < start:
            flash(t("Дата окончания раньше даты начала."))
        elif (end - start).days + 1 > cfg["max_days"]:
            flash(t("Слишком длинный период: максимум {n} дней за один раз.", n=cfg["max_days"]))
        elif end > today + timedelta(days=_FAR_FUTURE_DAYS):
            flash(t("Слишком далёкая дата."))
        else:
            days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
            added, already, blocked = store.plan_vacation_days(emp.id, days, actor(who))
            parts = []
            if added:
                parts.append(t("Отпуск запланирован: {n} дн. Он появился в HR-календаре.", n=added))
            else:
                parts.append(t("Ничего не добавлено."))
            if already:
                parts.append(t("Уже было запланировано: {n} дн.", n=already))
            if blocked:
                parts.append(t("Пропущено дней, на которые HR уже поставил другую отметку: {n}.", n=blocked))
            flash(" ".join(parts))
        return redirect(url_for("home"))

    @app.post("/cancel")
    def cancel():
        who = who_am_i()
        if who.status != "ok":
            flash(_problem(who.status))
            return redirect(url_for("home"))
        emp = who.employee
        today = today_for(emp)
        start, end = _parse(request.form.get("start", "")), _parse(request.form.get("end", ""))
        if start is None or end is None or end < start or (end - start).days + 1 > _FAR_FUTURE_DAYS * 2:
            flash(t("Не удалось отменить: неверный период."))
        else:
            start = max(start, today)          # only the future: what is past is HR's business
            days = [start + timedelta(days=i) for i in range((end - start).days + 1)] if end >= start else []
            removed = store.cancel_planned_days(emp.id, days, actor(who)) if days else 0
            flash(t("Плановый отпуск отменён: {n} дн.", n=removed) if removed else t("Нечего отменять."))
        return redirect(url_for("home"))

    return app


def main() -> None:  # pragma: no cover - handy for a quick run; the service uses gunicorn server.self_wsgi:app
    settings = load_settings(DEFAULT_CONFIG_PATH)
    cfg = settings.self_vacation
    create_self_app(settings).run(host=settings.web_host, port=cfg["port"])


if __name__ == "__main__":  # pragma: no cover
    main()

"""
The web dashboard: a small Flask app behind a login. Two kinds of accounts (config "users"):

  admin      everything:
               /          "who's in the office right now" + today's hours so far
               /reports   generate any report for any period and download it immediately
               /packets   one employee, any period: first (one-hour rule) and last packet of each day, .xlsx export
               plus the assistant pages below
  hr         ONLY the HR calendar (/hr, see server/hr_web.py): a year view that mirrors the HR
             "Vacation Calendar" Excel sheet. Admin can open it too.
  assistant  ONLY the attendance pages (see server/attendance_web.py), optionally limited to
             one or more offices (config "offices"; none = all offices):
               /attendance  generate/download the weekly attendance report (nothing else)
               /employees   the people list, new logins -> names
               /calendar    vacation / sick leave / business trips / remote days, office holidays
             The dashboard, /reports and every other report are closed to this role.

There is no more automatic weekly export to an SMB share (earlier versions of this
project had that); this replaces it. Reports are still saved locally under
local_output_folder every time one is generated here (or via report_cli.py), so the
/reports page can also just re-offer a previously generated file instead of rebuilding
it.
"""
from __future__ import annotations

import functools
import io
import re
import secrets
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import (  # noqa: E402
    Flask,
    make_response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import check_password_hash  # noqa: E402

from server import report  # noqa: E402
from server.arrival import confirmed_start  # noqa: E402
from server.attendance_db import AttendanceStore  # noqa: E402
from server.db import PresenceRepository  # noqa: E402
from server.departments import group_by_department  # noqa: E402
from server.settings import DEFAULT_CONFIG_PATH, Settings, load_settings  # noqa: E402
from server.i18n import current_lang, register_i18n, t

_SAFE_REPORT_FILENAME = re.compile(r"^OfficePresence_\d{4}-\d{2}-\d{2}_\d{4}-\d{2}-\d{2}\.xlsx$")

# The dashboard's "today" is a business day starting at settings.workday_start (08:30 by default)
# in each office's local time, not midnight — a packet at 07:00 still belongs to the previous
# business day. Only affects the dashboard (hours-so-far, first-packet time); the .xlsx reports
# use plain calendar days for whatever period the admin picks on /reports.
def _business_day_start(now_local: datetime, start: time) -> datetime:
    day = now_local.date()
    if now_local.time() < start:
        day = day - timedelta(days=1)
    return datetime.combine(day, start, tzinfo=now_local.tzinfo)


_USERS_STALE_DAYS = 7   # страница «Пользователи»: кто не присылал пакеты дольше этого — в отдельной таблице


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or load_settings(DEFAULT_CONFIG_PATH)

    if not settings.web_secret_key:
        raise RuntimeError(
            "web_secret_key is not set in config.json. Generate one with: "
            "python -c \"import secrets; print(secrets.token_hex(32))\" and put it there."
        )
    if not any(u["role"] == "admin" for u in settings.users):
        raise RuntimeError(
            "No admin account configured. Set admin_password_hash in config.json "
            "(python -m server.hash_password) or add a user with role \"admin\" to \"users\"."
        )

    app = Flask(__name__)
    app.secret_key = settings.web_secret_key
    register_i18n(app)
    if hasattr(app, "json"):
        app.json.ensure_ascii = False  # Cyrillic stays readable (and ~3x smaller) in the calendar's embedded JSON

    repository = PresenceRepository(
        settings.database_path, office_groups=settings.office_groups, default_timezone=settings.timezone
    )
    tz = ZoneInfo(settings.timezone)  # fallback/reference tz: report period boundaries, /reports date pickers

    users_by_name = {u["username"].lower(): u for u in settings.users}
    # Verified against when the username is unknown, so a wrong username and a wrong
    # password take about the same time.
    _dummy_hash = next(iter(users_by_name.values()))["password_hash"]

    store = AttendanceStore(settings.database_path)
    # A computer handed over to a colleague (employee card): that login's packets in those days are not counted anywhere.
    repository.set_ignore_provider(lambda: store.handover_windows(lambda office: ZoneInfo(repository.office_timezone(office))))

    def _home_for(role: str) -> str:
        if role == "hr":
            return url_for("hr_page")
        return url_for("dashboard") if role == "admin" else url_for("attendance_page")

    def login_required(view):
        """Any logged-in account (admin or assistant)."""

        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("logged_in"):
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)

        return wrapped

    def admin_required(view):
        """Admin only. An assistant who opens an admin page is sent to their own home page
        (GET) or refused (anything else); they never see its content."""

        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("logged_in"):
                return redirect(url_for("login", next=request.path))
            if session.get("role") != "admin":
                if request.method == "GET" and request.endpoint == "dashboard":
                    return redirect(url_for("attendance_page"))
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    # --- CSRF: one random token per session, required on every POST except /login.
    def _csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_hex(16)
            session["csrf_token"] = token
        return token

    app.jinja_env.globals["csrf_token"] = _csrf_token

    @app.before_request
    def _check_csrf():
        if request.method != "POST" or request.endpoint == "login_submit":
            return None
        sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
        expected = session.get("csrf_token") or ""
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, description="CSRF token missing or invalid. Reload the page and try again.")
        return None

    # The "hr" role gets the HR calendar (/hr...) and nothing else: no attendance pages, no logs,
    # no reports, no dashboard. Anything else is turned back to /hr (GET) or refused.
    _HR_OPEN_ENDPOINTS = {"login", "login_submit", "logout", "set_language", "static"}

    @app.before_request
    def _hr_sandbox():
        if session.get("role") != "hr":
            return None
        endpoint = request.endpoint or ""
        # the HR role also edits "Наша команда" (team_*) and may open the published page (public_team*)
        if endpoint.startswith(("hr_", "team_", "public_team")) or endpoint in _HR_OPEN_ENDPOINTS:
            return None
        if request.method == "GET":
            return redirect(url_for("hr_page"))
        abort(403)

    @app.get("/login")
    def login():
        return render_template("login.html")

    @app.post("/login")
    def login_submit():
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = users_by_name.get(username.lower())
        password_ok = check_password_hash(user["password_hash"] if user else _dummy_hash, password)
        if user and password_ok:
            session.clear()
            session["logged_in"] = True
            session["username"] = user["username"]
            session["role"] = user["role"]
            # None = every office; otherwise the assistant only works with these offices.
            session["offices"] = list(user["offices"]) if user.get("offices") else None
            session["csrf_token"] = secrets.token_hex(16)
            next_url = request.args.get("next") or ""
            # Only same-site relative paths (no "//host", no schemes), and not an admin-only
            # page for an assistant.
            if not (next_url.startswith("/") and not next_url.startswith("//") and "\\" not in next_url):
                next_url = ""
            allowed_next = ("/hr", "/team") if user["role"] == "hr" else ("/attendance", "/employees", "/calendar", "/hr", "/team")
            if user["role"] != "admin" and next_url and not next_url.startswith(allowed_next):
                next_url = ""
            if user["role"] == "assistant" and next_url.startswith("/hr"):
                next_url = ""
            return redirect(next_url or _home_for(user["role"]))
        flash(t("Неверный логин или пароль."))
        return redirect(url_for("login"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    @admin_required
    def dashboard():
        now_utc = datetime.now(timezone.utc)
        online_cutoff = now_utc - timedelta(minutes=settings.online_threshold_minutes)
        lookback_cutoff = now_utc - timedelta(hours=24)

        # Office and remote are deduplicated INDEPENDENTLY, so a person who worked from
        # home in the morning and then came to the office appears in BOTH tables, each
        # row carrying only that category's own hours (office hours in the office table,
        # remote hours in "Удалёнка"). Within the office list a person still appears
        # once (the office of their most recent office packet — see v3.8), and within the
        # remote list once as well. get_latest_heartbeats() and
        # get_latest_remote_heartbeats() both return rows sorted by last_seen_utc
        # descending, so keeping the first (domain, user) occurrence keeps the latest.
        latest_office_all = repository.get_latest_heartbeats(lookback_cutoff)
        latest_remote_all = repository.get_latest_remote_heartbeats(lookback_cutoff)

        def _first_per_user(rows: list) -> list:
            seen: set[tuple[str, str]] = set()
            kept: list = []
            for h in rows:
                user_key = (h.domain, h.user)
                if user_key in seen:
                    continue
                seen.add(user_key)
                kept.append(h)
            return kept

        latest_office = _first_per_user(latest_office_all)
        latest_remote = _first_per_user(latest_remote_all)

        # Each office's "today" starts at settings.workday_start in ITS OWN local time, not one shared
        # instant — Moscow's business day and Hong Kong's business day begin several
        # hours apart in absolute UTC terms. Compute every configured office's own
        # cutoff, query from the earliest of them (so nothing is missed), then filter
        # each event against its own office's specific cutoff below. Remote rows use the
        # same per-office cutoffs, keyed by their HOME office.
        office_names = repository.office_group_order()
        office_day_start_utc: dict[str, datetime] = {}
        for name in office_names:
            office_tz = ZoneInfo(repository.office_timezone(name))
            office_day_start_utc[name] = _business_day_start(now_utc.astimezone(office_tz), settings.workday_start).astimezone(timezone.utc)
        fallback_day_start_utc = _business_day_start(now_utc.astimezone(tz), settings.workday_start).astimezone(timezone.utc)
        query_start_utc = min(office_day_start_utc.values()) if office_day_start_utc else fallback_day_start_utc

        candidate_events = repository.get_events(query_start_utc, now_utc)
        candidate_remote_events = repository.get_remote_events(query_start_utc, now_utc)

        def _within_own_business_day(evt) -> bool:
            office_name = repository.office_group_for_ip(evt.source_ip)
            cutoff = office_day_start_utc.get(office_name, fallback_day_start_utc)
            return evt.received_at_utc >= cutoff

        def _within_own_business_day_remote(evt) -> bool:
            home_office = repository.remote_home_office_for_host(evt.host)
            cutoff = office_day_start_utc.get(home_office, fallback_day_start_utc)
            return evt.received_at_utc >= cutoff

        today_events = [evt for evt in candidate_events if _within_own_business_day(evt)]
        today_remote_events = [evt for evt in candidate_remote_events if _within_own_business_day_remote(evt)]

        # Not build_breakdown()'s calendar-day buckets: a business day starting at workday_start
        # spans two calendar dates until the next morning.
        # tz_lookup/office_lookup key everything per (domain, user, office) in that
        # office's own timezone, so a same-day appearance in two different offices is
        # never blended into one continuous-looking block, and each office's hours are
        # computed — and will be displayed — in its own local time.
        sessions_by_user, _hosts_by_user = report.build_user_sessions(
            today_events,
            repository.timezone_for_ip,
            settings.interval_minutes,
            settings.pause_threshold_minutes,
            office_lookup=repository.office_group_for_ip,
        )

        # "First packet today" skips a lone stray packet (a cleaner touched the mouse): the first packet that is
        # followed by enough more within the window (see server/arrival.py). While nothing is confirmed yet (a person
        # has just arrived), the raw first packet is shown rather than a dash.
        arr_cfg = settings.work_start_report or {}
        arr_min, arr_win = arr_cfg.get("min_packets", 3), arr_cfg.get("confirm_minutes", 60)

        def _first_seen(stamps: dict[tuple, list[datetime]]) -> dict[tuple, datetime]:
            out = {}
            for k, times in stamps.items():
                times.sort()
                out[k] = confirmed_start(times, arr_min, arr_win) or times[0]
            return out

        office_stamps: dict[tuple, list[datetime]] = {}
        for evt in today_events:
            key = (evt.domain, evt.user, repository.office_group_for_ip(evt.source_ip))
            office_stamps.setdefault(key, []).append(evt.received_at_utc)
        first_seen_utc = _first_seen(office_stamps)

        # Remote sessions/first-seen are computed the same way, but grouped by HOSTNAME
        # (not source IP, which is meaningless for a remote computer) — see
        # report._build_remote_activity_sheet()'s docstring for why this can't just reuse
        # build_user_sessions() with office_lookup/tz_lookup.
        remote_timestamps_by_key: dict[tuple, list[datetime]] = {}
        for evt in today_remote_events:
            home_office = repository.remote_home_office_for_host(evt.host)
            home_tz = ZoneInfo(repository.office_timezone(home_office))
            key = (evt.domain, evt.user, home_office)
            remote_timestamps_by_key.setdefault(key, []).append(evt.received_at_utc.astimezone(home_tz))

        remote_sessions_by_user: dict[tuple, tuple] = {}
        for key, timestamps in remote_timestamps_by_key.items():
            timestamps.sort()
            remote_sessions_by_user[key] = report.build_sessions(
                timestamps, settings.interval_minutes, settings.pause_threshold_minutes
            )

        remote_stamps: dict[tuple, list[datetime]] = {}
        for evt in today_remote_events:
            home_office = repository.remote_home_office_for_host(evt.host)
            remote_stamps.setdefault((evt.domain, evt.user, home_office), []).append(evt.received_at_utc)
        remote_first_seen_utc = _first_seen(remote_stamps)

        office_index = {name: i for i, name in enumerate(office_names)}

        # Who is behind a login (name and department): the dashboard is split by department and can be searched by name.
        login_to_emp = store.login_map()
        employees_by_id = {e.id: e for e in store.list_employees(include_inactive=True)}

        def _person(h):
            emp = employees_by_id.get(login_to_emp.get(((h.domain or "").strip().lower(), (h.user or "").strip().lower())))
            return (emp.full_name, (emp.dep or "").strip()) if emp else ("", "")

        def _build_row(h, host_tz, key: tuple, sessions_map: dict, first_seen_map: dict) -> dict:
            person_name, person_dep = _person(h)
            display_user = f"{h.domain}\\{h.user}" if h.domain else h.user
            is_online = h.last_seen_utc >= online_cutoff
            minutes_ago = max(0, round((now_utc - h.last_seen_utc).total_seconds() / 60))

            sessions, _pauses = sessions_map.get(key, ([], []))
            hours_today = round(sum((s.duration for s in sessions), timedelta()).total_seconds() / 3600, 2)

            first_seen = first_seen_map.get(key)
            first_seen_today_local = first_seen.astimezone(host_tz).strftime("%H:%M") if first_seen else "—"

            return {
                "user": display_user,
                "name": person_name,
                "dep": person_dep,
                "host": h.host,
                "online": is_online,
                "last_seen_local": h.last_seen_utc.astimezone(host_tz).strftime("%H:%M"),
                "minutes_ago": minutes_ago,
                "first_seen_today": first_seen_today_local,
                "hours_today": hours_today,
            }

        # One separate table per configured office (in configured order), each holding
        # only that office's own current/last-seen people — not one shared table with an
        # "Office" column, per explicit request.
        rows_by_office: dict[str | None, list[dict]] = {name: [] for name in office_names}
        for h in latest_office:
            office_name = repository.office_group_for_ip(h.source_ip)
            host_tz = repository.timezone_for_ip(h.source_ip)
            key = (h.domain, h.user, office_name)
            rows_by_office.setdefault(office_name, []).append(
                _build_row(h, host_tz, key, sessions_by_user, first_seen_utc)
            )

        office_tables = []
        for name in office_names:
            table_rows = sorted(rows_by_office.get(name, []), key=lambda r: (not r["online"], (r["name"] or r["user"]).lower()))
            office_tables.append({"name": name, "rows": table_rows, "groups": group_by_department(table_rows)})
        # Edge case: office_groups misconfigured (empty) — office_group_for_ip() then
        # returns None for everyone, and office_names is []. Surface those rows in one
        # unlabeled table instead of silently dropping them.
        unlabeled_rows = rows_by_office.get(None, [])
        if unlabeled_rows and None not in office_index:
            unlabeled_rows = sorted(unlabeled_rows, key=lambda r: (not r["online"], (r["name"] or r["user"]).lower()))
            office_tables.append({"name": None, "rows": unlabeled_rows, "groups": group_by_department(unlabeled_rows)})

        # Separate "Удалёнка" table, each row carrying its own home office (for display
        # and as a hint of which timezone its times are in) rather than being mixed row
        # by row into any office's own table.
        remote_rows = []
        for h in latest_remote:
            home_office = repository.remote_home_office_for_host(h.host)
            home_tz = ZoneInfo(repository.office_timezone(home_office))
            key = (h.domain, h.user, home_office)
            row = _build_row(h, home_tz, key, remote_sessions_by_user, remote_first_seen_utc)
            row["home_office"] = home_office or "—"
            row["home_office_sort"] = office_index.get(home_office, len(office_index))
            remote_rows.append(row)
        remote_rows.sort(key=lambda r: (r["home_office_sort"], not r["online"], (r["name"] or r["user"]).lower()))

        return render_template(
            "dashboard.html",
            office_tables=office_tables,
            remote_rows=remote_rows,
            remote_groups=group_by_department(remote_rows),
            online_threshold_minutes=settings.online_threshold_minutes,
            workday_start=settings.workday_start.strftime("%H:%M"),
            generated_at=datetime.now(tz).strftime("%H:%M:%S %Z"),
        )

    def _users_rows() -> list[dict]:
        """Все логины из базы с последним пакетом (для страницы «Пользователи» и её выгрузки)."""
        now_utc = datetime.now(timezone.utc)
        fmt_dt = "%Y-%m-%d %H:%M" if current_lang() == "en" else "%d.%m.%Y %H:%M"
        employee_by_id = {e.id: e.full_name for e in store.list_employees(include_inactive=True, include_hr_only=True)}
        login_to_emp = store.login_map()
        rows = []
        for u in repository.get_all_users_last_seen():
            age = max(0, int((now_utc - u.last_seen_utc).total_seconds() // 60))
            emp_id = login_to_emp.get(((u.domain or "").strip().lower(), (u.user or "").strip().lower()))
            where = (u.office or "") if u.category == "office" else (
                t("Удалёнка") + (f" · {u.office}" if u.office else "")) if u.category == "remote" else t("Прочая активность")
            last_local, first_local = u.last_seen_utc.astimezone(tz), u.first_seen_utc.astimezone(tz)
            rows.append({
                "domain": u.domain, "login": u.user,
                "user": f"{u.domain}\\{u.user}" if u.domain else u.user,
                "employee": employee_by_id.get(emp_id, ""),
                "host": u.host,
                "ip": u.source_ip,
                "where": where,
                "last": last_local.strftime(fmt_dt),
                "first": first_local.strftime(fmt_dt),
                "last_dt": last_local.replace(tzinfo=None), "first_dt": first_local.replace(tzinfo=None),
                "last_ts": int(u.last_seen_utc.timestamp()),
                "age": age,
                "online": age <= settings.online_threshold_minutes,
            })
        return rows

    @app.get("/users")
    @admin_required
    def users_page():
        """Все пользователи из базы (когда-либо присылавшие пакет) и время их последнего пакета. Только admin."""
        rows = _users_rows()
        stale_minutes = _USERS_STALE_DAYS * 1440
        return render_template("users.html", rows=rows, settings_tz=settings.timezone,
                               active_rows=[r for r in rows if r["age"] <= stale_minutes],
                               stale_rows=[r for r in rows if r["age"] > stale_minutes],
                               stale_days=_USERS_STALE_DAYS,
                               online_threshold_minutes=settings.online_threshold_minutes)

    @app.get("/users/stale.xlsx")
    @admin_required
    def users_stale_export():
        """Выгрузка в Excel всех, от кого не было пакетов больше _USERS_STALE_DAYS дней."""
        from openpyxl import Workbook
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        stale = [r for r in _users_rows() if r["age"] > _USERS_STALE_DAYS * 1440]
        wb = Workbook()
        ws = wb.active
        ws.title = "Не было на связи"
        ws.cell(row=1, column=1, value=f"Не было на связи больше {_USERS_STALE_DAYS} дн. — на {datetime.now(tz):%d.%m.%Y %H:%M}").font = Font(bold=True, size=13)
        ws.cell(row=2, column=1, value=f"Время — по {settings.timezone}. Всего логинов: {len(stale)}. Сначала те, кто был позже.").font = Font(italic=True, color="595959")
        heads = ["Пользователь", "Сотрудник", "Компьютер", "IP", "Где", "Последний пакет", "Не было дней", "Впервые замечен"]
        thin = Side(style="thin", color="BFBFBF")
        for c, h in enumerate(heads, 1):
            cell = ws.cell(row=4, column=c, value=h)
            cell.font = Font(bold=True, color="FFFFFF"); cell.fill = PatternFill("solid", fgColor="1F3864")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
        for r, row in enumerate(stale, 5):
            vals = [row["user"], row["employee"], row["host"], row["ip"], row["where"], row["last_dt"], row["age"] // 1440, row["first_dt"]]
            for c, v in enumerate(vals, 1):
                if isinstance(v, str):
                    v = ILLEGAL_CHARACTERS_RE.sub("", v)       # управляющие символы в имени ПК/логине ломают .xlsx
                cell = ws.cell(row=r, column=c, value=v or None)
                cell.border = Border(left=thin, right=thin, top=thin, bottom=thin)
                if c in (6, 8):
                    cell.number_format = "dd.mm.yyyy hh:mm"
                if c == 7:
                    cell.alignment = Alignment(horizontal="center")
        for c, w in enumerate([26, 28, 20, 16, 20, 18, 13, 18], 1):
            ws.column_dimensions[get_column_letter(c)].width = w
        ws.freeze_panes = "A5"
        ws.auto_filter.ref = f"A4:{get_column_letter(len(heads))}{max(5, 4 + len(stale))}"
        buf = io.BytesIO()
        wb.save(buf)
        store.audit(session.get("username", "?"), "users-export", f"{len(stale)}")
        resp = make_response(buf.getvalue())
        resp.headers["Content-Type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        resp.headers["Content-Disposition"] = f'attachment; filename="Users_not_seen_{_USERS_STALE_DAYS}d_{datetime.now(tz):%Y-%m-%d}.xlsx"'
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/users/delete-packets")
    @admin_required
    def users_delete_packets():
        """Удаляет ВСЕ пакеты одного логина — только если он действительно не был на связи больше
        _USERS_STALE_DAYS дней (проверка на сервере: кто успел снова появиться — не удаляется)."""
        domain = request.form.get("domain", "")
        login = request.form.get("login", "")
        if not login:
            flash(t("Не указан пользователь."))
            return redirect(url_for("users_page"))
        shown = f"{domain}\\{login}" if domain else login
        n = repository.delete_user_packets(
            domain, login, last_before_utc=datetime.now(timezone.utc) - timedelta(days=_USERS_STALE_DAYS))
        if n is None:
            flash(t("Не удалено: {user} присылал пакеты за последние {d} дн.", user=shown, d=_USERS_STALE_DAYS))
        elif n == 0:
            flash(t("Пакетов пользователя {user} в базе нет.", user=shown))
        else:
            store.audit(session.get("username", "?"), "users-delete-packets", f"{shown}: {n}")
            flash(t("Удалены все пакеты пользователя {user}: {n}.", user=shown, n=n))
        return redirect(url_for("users_page"))

    @app.get("/reports")
    @admin_required
    def reports_page():
        preset = request.args.get("preset")
        today_local = datetime.now(tz).date()
        date_from, date_to = today_local, today_local

        if preset == "today":
            date_from = date_to = today_local
        elif preset == "this_week":
            date_from = today_local - timedelta(days=today_local.weekday())
            date_to = today_local
        elif preset == "last_7":
            date_from = today_local - timedelta(days=6)
            date_to = today_local
        elif preset == "last_30":
            date_from = today_local - timedelta(days=29)
            date_to = today_local

        existing_reports = _list_existing_reports(settings.local_output_folder)

        return render_template(
            "reports.html",
            date_from=date_from.isoformat(),
            date_to=date_to.isoformat(),
            existing_reports=existing_reports,
            this_month=today_local.strftime("%Y-%m"),
            offices=repository.office_group_order() or [],
            late_after=(settings.work_start_report or {"late_after": time(11, 0)})["late_after"].strftime("%H:%M"),
            systematic_over=(settings.work_start_report or {"systematic_over": 10})["systematic_over"],
            min_packets=(settings.work_start_report or {"min_packets": 3})["min_packets"],
            confirm_minutes=(settings.work_start_report or {"confirm_minutes": 60})["confirm_minutes"],
        )

    @app.post("/reports/work-start")
    @admin_required
    def work_start_report_route():
        from server import work_start_report as wsr
        from server.attendance_db import transliterate

        month_str = (request.form.get("month") or "").strip()
        try:
            month = date.fromisoformat(month_str + "-01")
        except ValueError:
            flash(t("Некорректный месяц."))
            return redirect(url_for("reports_page"))
        office = (request.form.get("office") or "").strip()
        order = repository.office_group_order() or []
        if office and office not in order:
            flash(t("Выберите офис."))
            return redirect(url_for("reports_page"))
        cfg = settings.work_start_report or wsr.DEFAULTS
        data = wsr.compute_work_start(
            store, repository, month,
            offices=[office] if office else None,
            late_after=cfg["late_after"], systematic_over=cfg["systematic_over"],
            min_packets=cfg["min_packets"], confirm_minutes=cfg["confirm_minutes"],
        )
        titles = {"Москва": "Москва", "Дубай": "Дубай", "Гонконг": "Гонконг"}
        payload = wsr.workbook_bytes(wsr.build_workbook(data, titles))
        slug = re.sub(r"[^a-z0-9]+", "", transliterate(office)) if office else ""
        name = f"Work_start_{month:%Y-%m}{('_' + slug) if slug else ''}.xlsx"
        store.audit(session.get("username", "?"), "work-start-report", f"{month:%Y-%m}" + (f" ({office})" if office else ""))
        return send_file(
            io.BytesIO(payload), as_attachment=True, download_name=name,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.post("/reports/generate")
    @admin_required
    def generate_report_route():
        date_from_str = request.form.get("date_from", "")
        date_to_str = request.form.get("date_to", "")
        try:
            date_from = date.fromisoformat(date_from_str)
            date_to = date.fromisoformat(date_to_str)
        except ValueError:
            flash(t("Некорректные даты."))
            return redirect(url_for("reports_page"))

        if date_to < date_from:
            flash(t("Дата 'по' не может быть раньше даты 'с'."))
            return redirect(url_for("reports_page"))

        period_start_utc = datetime.combine(date_from, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        # date_to is inclusive in the UI, exclusive internally — push it one day forward.
        period_end_utc = datetime.combine(date_to + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(
            timezone.utc
        )

        events = repository.get_events(period_start_utc, period_end_utc)
        remote_events = repository.get_remote_events(period_start_utc, period_end_utc)
        other_events = repository.get_other_activity_events(period_start_utc, period_end_utc)
        local_path = report.generate_report(
            events,
            period_start_utc,
            period_end_utc,
            settings.interval_minutes,
            settings.pause_threshold_minutes,
            settings.timezone,
            settings.local_output_folder,
            other_events=other_events,
            office_lookup=repository.office_group_for_ip,
            office_order=repository.office_group_order(),
            tz_lookup=repository.timezone_for_ip,
            remote_events=remote_events,
            host_office_lookup=repository.remote_home_office_for_host,
            host_tz_lookup=repository.remote_timezone_for_host,
        )

        return send_file(local_path, as_attachment=True, download_name=Path(local_path).name)

    @app.get("/reports/download/<path:filename>")
    @admin_required
    def download_existing_report(filename: str):
        # Only ever serve files matching our own naming pattern, straight out of the
        # configured output folder — never take the path from the request directly.
        if not _SAFE_REPORT_FILENAME.match(filename):
            abort(404)
        full_path = Path(settings.local_output_folder) / filename
        if not full_path.is_file():
            abort(404)
        return send_file(full_path, as_attachment=True, download_name=filename)

    from server.attendance_web import register_attendance_routes  # noqa: E402

    register_attendance_routes(
        app,
        settings=settings,
        repository=repository,
        store=store,
        login_required=login_required,
    )

    from server.hr_web import register_hr_routes  # noqa: E402

    register_hr_routes(app, settings=settings, repository=repository, store=store)

    from server.status_api import register_status_api  # noqa: E402

    register_status_api(app, settings=settings, repository=repository, store=store)

    from server.public_calendar import register_public_calendar  # noqa: E402

    register_public_calendar(app, settings=settings, repository=repository, store=store)

    from server.public_team import register_public_team  # noqa: E402
    from server.team import TeamStore, register_team_routes  # noqa: E402

    team = TeamStore(settings.database_path)
    register_team_routes(app, settings=settings, repository=repository, store=store, team=team, login_required=login_required)
    register_public_team(app, settings=settings, store=store, team=team)

    from server.packets_web import register_packets_routes  # noqa: E402

    register_packets_routes(app, settings=settings, repository=repository, store=store, admin_required=admin_required)

    from server.surveys import register_survey_routes  # noqa: E402

    register_survey_routes(app, settings=settings, admin_required=admin_required)

    return app


def _list_existing_reports(output_folder: str) -> list[dict]:
    folder = Path(output_folder)
    if not folder.is_dir():
        return []

    entries = []
    for f in folder.glob("OfficePresence_*.xlsx"):
        if not _SAFE_REPORT_FILENAME.match(f.name):
            continue
        entries.append({"name": f.name, "mtime": f.stat().st_mtime})

    entries.sort(key=lambda e: e["mtime"], reverse=True)
    return entries[:20]

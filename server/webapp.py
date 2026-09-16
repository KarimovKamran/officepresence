"""
The web dashboard: a small Flask app with exactly two pages behind a login —

  /          "who's in the office right now" + today's hours so far
  /reports   generate a report for any period and download it immediately

There is no more automatic weekly export to an SMB share (earlier versions of this
project had that); this replaces it. Reports are still saved locally under
local_output_folder every time one is generated here (or via report_cli.py), so the
/reports page can also just re-offer a previously generated file instead of rebuilding
it.
"""
from __future__ import annotations

import functools
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flask import (  # noqa: E402
    Flask,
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
from server.db import PresenceRepository  # noqa: E402
from server.settings import DEFAULT_CONFIG_PATH, Settings, load_settings  # noqa: E402

_SAFE_REPORT_FILENAME = re.compile(r"^OfficePresence_\d{4}-\d{2}-\d{2}_\d{4}-\d{2}-\d{2}\.xlsx$")


def create_app(settings: Settings | None = None) -> Flask:
    settings = settings or load_settings(DEFAULT_CONFIG_PATH)

    if not settings.web_secret_key:
        raise RuntimeError(
            "web_secret_key is not set in config.json. Generate one with: "
            "python -c \"import secrets; print(secrets.token_hex(32))\" and put it there."
        )
    if not settings.admin_password_hash:
        raise RuntimeError(
            "admin_password_hash is not set in config.json. Run: python -m server.hash_password"
        )

    app = Flask(__name__)
    app.secret_key = settings.web_secret_key

    repository = PresenceRepository(settings.database_path, office_host_patterns=settings.office_host_patterns)
    tz = ZoneInfo(settings.timezone)

    def login_required(view):
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("logged_in"):
                return redirect(url_for("login", next=request.path))
            return view(*args, **kwargs)

        return wrapped

    @app.get("/login")
    def login():
        return render_template("login.html")

    @app.post("/login")
    def login_submit():
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if username == settings.admin_username and check_password_hash(settings.admin_password_hash, password):
            session["logged_in"] = True
            session["username"] = username
            next_url = request.args.get("next") or url_for("dashboard")
            return redirect(next_url)
        flash("Неверный логин или пароль.")
        return redirect(url_for("login"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    @login_required
    def dashboard():
        now_utc = datetime.now(timezone.utc)
        online_cutoff = now_utc - timedelta(minutes=settings.online_threshold_minutes)
        lookback_cutoff = now_utc - timedelta(hours=24)

        latest = repository.get_latest_heartbeats(lookback_cutoff)

        today_local = datetime.now(tz).date()
        today_start_utc = datetime.combine(today_local, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        today_events = repository.get_events(today_start_utc, now_utc)
        breakdown, hosts_by_user = report.build_breakdown(
            today_events, tz, settings.interval_minutes, settings.pause_threshold_minutes
        )

        rows = []
        for h in latest:
            key = (h.domain, h.user)
            display_user = f"{h.domain}\\{h.user}" if h.domain else h.user
            is_online = h.last_seen_utc >= online_cutoff
            minutes_ago = max(0, round((now_utc - h.last_seen_utc).total_seconds() / 60))
            rows.append(
                {
                    "user": display_user,
                    "host": h.host,
                    "online": is_online,
                    "last_seen_local": h.last_seen_utc.astimezone(tz).strftime("%H:%M"),
                    "minutes_ago": minutes_ago,
                    "hours_today": report.daily_total_hours(breakdown, key, today_local),
                }
            )

        rows.sort(key=lambda r: (not r["online"], r["user"]))

        return render_template(
            "dashboard.html",
            rows=rows,
            today_str=today_local.strftime("%d.%m.%Y"),
            online_threshold_minutes=settings.online_threshold_minutes,
            generated_at=datetime.now(tz).strftime("%H:%M:%S"),
        )

    @app.get("/reports")
    @login_required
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
        )

    @app.post("/reports/generate")
    @login_required
    def generate_report_route():
        date_from_str = request.form.get("date_from", "")
        date_to_str = request.form.get("date_to", "")
        try:
            date_from = date.fromisoformat(date_from_str)
            date_to = date.fromisoformat(date_to_str)
        except ValueError:
            flash("Некорректные даты.")
            return redirect(url_for("reports_page"))

        if date_to < date_from:
            flash("Дата 'по' не может быть раньше даты 'с'.")
            return redirect(url_for("reports_page"))

        period_start_utc = datetime.combine(date_from, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
        # date_to is inclusive in the UI, exclusive internally — push it one day forward.
        period_end_utc = datetime.combine(date_to + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(
            timezone.utc
        )

        events = repository.get_events(period_start_utc, period_end_utc)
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
        )

        return send_file(local_path, as_attachment=True, download_name=Path(local_path).name)

    @app.get("/reports/download/<path:filename>")
    @login_required
    def download_existing_report(filename: str):
        # Only ever serve files matching our own naming pattern, straight out of the
        # configured output folder — never take the path from the request directly.
        if not _SAFE_REPORT_FILENAME.match(filename):
            abort(404)
        full_path = Path(settings.local_output_folder) / filename
        if not full_path.is_file():
            abort(404)
        return send_file(full_path, as_attachment=True, download_name=filename)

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

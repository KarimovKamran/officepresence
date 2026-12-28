"""
Read-only status API for other internal systems (an intranet portal, a bot, …):

    GET /api/v1/status/today                       all offices the token may see
    GET /api/v1/status/today?office=Дубай          one office
    GET /api/v1/status/today?status=vacation,sick  only these statuses
    GET /api/v1/vacations[?office=..][&from=YYYY-MM-DD][&to=YYYY-MM-DD]   every vacation, not just today's
    Authorization: Bearer <token>

Answers "who is NOT in the office today because of a manual mark made on the calendar page":
vacation, sick leave, business trip, remote — plus two purely informational marks that no report or
percentage ever counts: "late" (Late arrival, with a reason) and "training" (Обучение, with
time_from / time_to). A person can therefore appear more than once (e.g. remote and training). People who are in the office (or have no mark)
are never listed. "Today" is the current date in each office's own timezone, so Dubai/Hong
Kong may already be on the next day while Moscow is not. Weekends and office holidays (and the
weekdays an office has moved to a day off; a weekend day moved to a working one is an ordinary day) are
non-working days (nothing is listed, except a remote mark someone made on purpose).

Security:
  * Disabled (404) until at least one token is configured in config.json "api_tokens".
  * Only a SHA-256 of each token is stored in config.json (generate with
    `python -m server.hash_password --api-token NAME`); the token itself is shown once.
  * Token only in the Authorization header (never the URL, so it stays out of logs);
    compared in constant time; 10 wrong tokens in 5 minutes from one IP -> 429 for a while.
  * A token can be limited to some offices and some statuses (e.g. hide "sick").
  * Independent of the web login: no cookies, no session, no CSRF, never returns files.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Response, abort, request

from server.attendance_db import UI_LABELS

API_STATUSES = ("vacation", "sick", "trip", "remote", "late", "training")  # late / training: informational marks
_ABSENCE_ONLY = ("vacation", "sick", "trip")  # masked by an office holiday (same as the report)

_FAIL_LIMIT = 10
_FAIL_WINDOW = 300.0


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class _FailureLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}

    def blocked(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._fails.get(ip, []) if now - t < _FAIL_WINDOW]
            self._fails[ip] = recent
            return len(recent) >= _FAIL_LIMIT

    def fail(self, ip: str) -> None:
        with self._lock:
            self._fails.setdefault(ip, []).append(time.monotonic())
            if len(self._fails) > 5000:  # never grow without bound
                self._fails.clear()


def _parse_day(value: str):
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _json(payload: dict, status: int = 200) -> Response:
    resp = Response(json.dumps(payload, ensure_ascii=False, indent=2), status=status,
                    mimetype="application/json")
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def register_status_api(app, *, settings, repository, store) -> None:
    tokens = list(settings.api_tokens)
    if not tokens:
        return  # API disabled: the route does not exist (404)
    limiter = _FailureLimiter()
    known_offices = list(repository.office_group_order())

    def authenticate() -> dict:
        ip = request.remote_addr or "?"
        if limiter.blocked(ip):
            resp = _json({"error": "too_many_failed_attempts"}, 429)
            resp.headers["Retry-After"] = str(int(_FAIL_WINDOW))
            abort(resp)
        header = request.headers.get("Authorization", "")
        presented = header[7:].strip() if header[:7].lower() == "bearer " else ""
        digest = token_sha256(presented) if presented else ""
        match = None
        for entry in tokens:  # compare against all of them: no early exit
            if digest and hmac.compare_digest(digest, entry["token_sha256"]):
                match = entry
        if match is None:
            limiter.fail(ip)
            app.logger.warning("status API: rejected request from %s", ip)
            resp = _json({"error": "unauthorized"}, 401)
            resp.headers["WWW-Authenticate"] = 'Bearer realm="officepresence"'
            abort(resp)
        return match

    @app.get("/api/v1/status/today")
    def api_status_today():
        token = authenticate()

        allowed = [o for o in known_offices if token["offices"] is None or o in token["offices"]]
        wanted = request.args.get("office", "").strip()
        if wanted:
            if wanted not in known_offices:
                return _json({"error": "unknown_office", "offices": allowed}, 400)
            if wanted not in allowed:
                return _json({"error": "forbidden_office"}, 403)
            allowed = [wanted]

        statuses = list(token["statuses"])
        asked = [s for s in request.args.get("status", "").replace(" ", "").split(",") if s]
        if asked:
            bad = [s for s in asked if s not in API_STATUSES]
            if bad:
                return _json({"error": "unknown_status", "statuses": list(API_STATUSES)}, 400)
            statuses = [s for s in statuses if s in asked]

        now_utc = datetime.now(timezone.utc)
        today_by_office = {o: now_utc.astimezone(ZoneInfo(repository.office_timezone(o))).date() for o in allowed}
        employees_out, offices_out = [], []
        counts = {s: 0 for s in statuses}
        if allowed:
            lo, hi = min(today_by_office.values()), max(today_by_office.values())
            absences = store.get_absences(lo, hi)
            holidays = store.get_holidays(lo, hi)
            moves = store.get_day_moves(lo, hi)
            late_marks = store.get_late(lo, hi) if "late" in statuses else {}
            training_marks = store.get_training(lo, hi) if "training" in statuses else {}
            people = [e for e in store.list_employees() if e.office in allowed]
            people.sort(key=lambda e: (e.sort_order, e.full_name))
            for office in allowed:
                today = today_by_office[office]
                holiday = holidays.get((office, today))
                working = moves.workday(office, today)
                offices_out.append({
                    "office": office, "date": today.isoformat(), "weekday": today.isoweekday(),
                    "working_day": working and holiday is None,
                    "holiday": (holiday or "Праздник") if holiday is not None else None,
                })
                if not working:
                    continue
                for e in (p for p in people if p.office == office):
                    if e.start_date and today < e.start_date:
                        continue
                    kind = absences.get((e.id, today))
                    if kind in statuses and not (holiday is not None and kind in _ABSENCE_ONLY):
                        counts[kind] += 1
                        employees_out.append({
                            "name": e.full_name, "office": e.office, "dep": e.dep, "job_title": e.job_title,
                            "status": kind, "status_label": UI_LABELS[kind],
                        })
                    reason = late_marks.get((e.id, today))
                    if reason is not None:
                        counts["late"] += 1
                        employees_out.append({
                            "name": e.full_name, "office": e.office, "dep": e.dep, "job_title": e.job_title,
                            "status": "late", "status_label": "Late arrival", "reason": reason,
                        })
                    hours = training_marks.get((e.id, today))
                    if hours is not None:
                        counts["training"] += 1
                        employees_out.append({
                            "name": e.full_name, "office": e.office, "dep": e.dep, "job_title": e.job_title,
                            "status": "training", "status_label": "Обучение",
                            "time_from": hours[0], "time_to": hours[1],
                        })
        return _json({
            "generated_at": now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "offices": offices_out,
            "employees": employees_out,
            "counts": counts,
        })

    @app.get("/api/v1/vacations")
    def api_vacations():
        """Every vacation (merged periods) of the offices the token may see. By default the
        ones that are running now or still ahead (end >= today of the person's office); pass
        from=YYYY-MM-DD (e.g. from=2000-01-01) to include past ones, to=YYYY-MM-DD to cut the future."""
        token = authenticate()
        if "vacation" not in token["statuses"]:
            return _json({"error": "forbidden_status"}, 403)
        allowed = [o for o in known_offices if token["offices"] is None or o in token["offices"]]
        wanted = request.args.get("office", "").strip()
        if wanted:
            if wanted not in known_offices:
                return _json({"error": "unknown_office", "offices": allowed}, 400)
            if wanted not in allowed:
                return _json({"error": "forbidden_office"}, 403)
            allowed = [wanted]
        raw_from, raw_to = request.args.get("from", "").strip(), request.args.get("to", "").strip()
        d_from, d_to = _parse_day(raw_from), _parse_day(raw_to)
        if (raw_from and d_from is None) or (raw_to and d_to is None):
            return _json({"error": "bad_date", "hint": "use YYYY-MM-DD"}, 400)

        now_utc = datetime.now(timezone.utc)
        today_by_office = {o: now_utc.astimezone(ZoneInfo(repository.office_timezone(o))).date() for o in allowed}
        people = {e.id: e for e in store.list_employees() if e.office in allowed}
        out = []
        for emp_id, first, last, count in store.vacation_periods():
            e = people.get(emp_id)
            if e is None:
                continue
            today = today_by_office[e.office]
            if last < (d_from or today) or (d_to is not None and first > d_to):
                continue
            state = "current" if first <= today <= last else ("upcoming" if first > today else "past")
            out.append({
                "name": e.full_name, "office": e.office, "dep": e.dep, "job_title": e.job_title,
                "start": first.isoformat(), "end": last.isoformat(), "days": count, "state": state,
            })
        out.sort(key=lambda v: (v["start"], v["name"]))
        return _json({
            "generated_at": now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "from": d_from.isoformat() if d_from else None,
            "to": d_to.isoformat() if d_to else None,
            "vacations": out,
            "counts": {s: sum(1 for v in out if v["state"] == s) for s in ("current", "upcoming", "past")},
        })

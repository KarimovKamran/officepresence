"""
Storage for the attendance report: the people list (full names, job titles, departments),
which Windows logins belong to whom, and the assistant's manual day marks (vacation, sick
leave, business trip, remote, "new").

Lives in the SAME SQLite file as the heartbeat log (settings.database_path) but in its own
tables, so nothing in the heartbeat path changes. Like PresenceRepository, every call opens
and closes its own short-lived connection (WAL mode) — the listener keeps writing
heartbeats while the web app edits these tables.

Terminology
-----------
* employee  – a real person with a display name, job title, department and home office.
* login     – a Windows (domain, user) pair seen in heartbeats; one employee may have several.
* absence   – a manual mark for one employee on one calendar day, one of KINDS. It always
              overrides whatever the heartbeats say for that day (hours are still shown).
* holiday   – a non-working day of one OFFICE (offices have different public holidays),
              optionally with a name. It is not an employee mark: it is excluded from the %
              columns and printed as "Holiday" for everyone in that office.
* day move  – a weekend day on which an OFFICE works, or a weekday it does not (server/workdays.py).
"""
from __future__ import annotations

import difflib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional

from server.workdays import MOVE_KINDS, OFF, WORK, DayMoves

# Manual day marks. Order = order of the buttons in the calendar UI.
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
KINDS = ("office", "remote", "vacation", "sick", "trip", "new")

# HR-only statuses (the HR calendar, /hr). They live in att_absences next to KINDS, but every
# reader that is not the HR calendar sees them as plain "vacation" (see get_absences) — so the
# assistants' calendar, the reports, the public calendar and the API never get a new status.
#   pv  – PV: vacation planned by the employee   pvw – TD: vacation under the partners' review
#   sl  – study leave                            ul  – unpaid leave
#   sk  – SK: sick WITHOUT a sick note (the plain "sick" = S is the official sick leave)
# For everyone but the HR calendar pv / pvw / sl / ul look like "vacation" and sk like "sick".
HR_KINDS = ("pv", "pvw", "sl", "ul")
PLAN_KINDS = ("pv", "pvw")          # the assistants' / public calendar shows them as a separate "planned" mark
SK_KIND = "sk"
# "Списание отпуска": days HR takes off the vacation balance without any absence. NOT a kind of att_absences: it lives in its own
# table (att_hr_writeoff) that only the HR calendar, its exports and the vacation counters read, so no other calendar, report or
# API can see it, and it may stand on a day next to somebody's Remote / Office mark.
WRITEOFF = "writeoff"
WRITEOFF_CODE = "WO"
WRITEOFF_LABEL = "Списание отпуска"
VACATION_MARKS = ("vacation", "pv", "pvw")   # such a day is already taken off the balance: no write-off on top of it
# What the HR calendar can set, in palette order (V S RW BT are the shared statuses).
HR_PALETTE = ("vacation", "pv", "pvw", "sl", "ul", "sick", "sk", "remote", "trip")
HR_CODES = {"vacation": "V", "pv": "PV", "pvw": "TD", "sl": "SL", "ul": "UL", "sick": "S", "sk": "SK", "remote": "RW", "trip": "BT"}
# HR-only kinds as everybody else sees them (get_absences); with plan=True the planned ones stay apart as "vplan".
PUBLIC_KIND = {"pv": "vacation", "pvw": "vacation", "sl": "vacation", "ul": "vacation", "sk": "sick"}

# Labels printed in the .xlsx (kept in English, exactly like the existing PDF report).
REPORT_LABELS = {
    "office": "Office",
    "remote": "Remote",
    "vacation": "Vacation",
    "sick": "Sick",
    "trip": "Business trip",
    "new": "New",
    "off": "Day off",      # a weekday moved to a day off (server/workdays.py)
    "holiday": "Holiday",  # office holiday; not one of KINDS (never set per employee)
}

# Labels in the web UI.
UI_LABELS = {
    "office": "В офисе",
    "remote": "Удалёнка",
    "vacation": "Отпуск",
    "sick": "Больничный",
    "trip": "Командировка",
    "new": "Новый сотрудник",
    "holiday": "Праздник",
    "late": "Late arrival",
    "training": "Обучение",
    "vplan": "Отпуск: план / на согласовании",  # the assistants' and public calendars (pv / TD of the HR calendar)
}

# HR calendar labels (codes follow the Excel "Vacation Calendar" legend).
HR_UI_LABELS = {
    "vacation": "Отпуск",
    "pv": "Отпуск запланирован сотрудником",
    "pvw": "Отпуск на рассмотрении партнёров",
    "sl": "Учебный отпуск",
    "ul": "Отпуск за свой счёт",
    "sick": "Больничный (официальный)",
    "sk": "Больничный без больничного листа",
    "remote": "Удалёнка",
    "trip": "Командировка",
    "holiday": "Праздничный день",
}

# Журнал изменений («Логи»): коды действий -> понятные подписи.
AUDIT_LABELS = {
    "team-add": "Наша команда: сотрудник добавлен",
    "team-edit": "Наша команда: карточка изменена",
    "team-delete": "Наша команда: карточка удалена",
    "team-photo": "Наша команда: фото изменено",
    "team-move": "Наша команда: порядок изменён",
    "team-pdf": "Наша команда: скачан PDF",
    "team-section": "Наша команда: разделы",
    "team-link": "Наша команда: привязка к сотрудникам",
    "team-seed": "Наша команда: загрузка из презентации",
    "users-export": "Выгрузка «Не было на связи»",
    "packets-export": "Выгрузка «Первый и последний пакет»",
    "users-delete-packets": "Удалены пакеты пользователя",
    "self-plan": "Самообслуживание: отпуск запланирован сотрудником",
    "self-plan-clear": "Самообслуживание: плановый отпуск отменён",
    "self-remote": "Самообслуживание: отмечена удалёнка",
    "self-remote-clear": "Самообслуживание: отметка удалёнки снята",
    "absence": "Отметка в календаре",
    "absence-clear": "Отметка снята",
    "late": "Late arrival",
    "late-clear": "Late arrival снят",
    "training": "Обучение",
    "training-clear": "Обучение снято",
    "holiday": "Праздник офиса",
    "holiday-clear": "Праздник снят",
    "day-move": "Перенос рабочих дней офиса",
    "day-move-clear": "Перенос рабочих дней снят",
    "late-reason-add": "Причина опоздания добавлена",
    "late-reason-delete": "Причина опоздания удалена",
    "employee-add": "Сотрудник добавлен",
    "employee-edit": "Сотрудник изменён",
    "employee-move": "Сотрудник перенесён (№ в списке)",
    "employee-delete": "Сотрудник удалён",
    "login-link": "Логин привязан",
    "login-unlink": "Логин отвязан",
    "login-ignore": "Логин скрыт",
    "seed": "Стартовый список",
    "attendance-report": "Отчёт посещаемости",
    "hours-report": "Отчёт «Отработанные часы, %»",
    "employee-hours-report": "Отчёт «Часы сотрудника по дням»",
    "hr-balance": "Остаток отпуска (HR)",
    "hr-import": "Импорт из Excel (HR)",
    "hr-summary": "Сводка отпусков (HR)",
    "hr-writeoff": "Списание отпуска (HR)",
    "hr-writeoff-clear": "Списание отпуска снято (HR)",
    "hr-note": "Примечание (HR)",
    "hr-note-clear": "Примечание удалено (HR)",
    "hr-employee": "Данные отпуска сотрудника (HR)",
    "daily-summary": "Сводка дня (Word)",
    "work-start-report": "Отчёт «Начало работы»",
    "handover-add": "Компьютер передан коллеге",
    "handover-delete": "Передача компьютера отменена",
}

# Counted as "attended" in the % columns. Matches the existing PDF report, where vacation,
# sick leave, business trips and "New" do not lower a person's percentage — only Remote
# (and a past working day with no information at all) does.
ATTENDED_KINDS = frozenset({"office", "vacation", "sick", "trip", "new"})

DEFAULT_STATUS_VALUES = ("auto", "office")

_MAX_RANGE_DAYS = 400

SEED_PATH = Path(__file__).resolve().parent / "roster_seed.json"


def _norm(s: str) -> str:
    return (s or "").strip().lower()


@dataclass
class Employee:
    id: int
    full_name: str
    job_title: str
    dep: str
    office: str
    sort_order: int
    default_status: str  # "auto": from heartbeats; "office": people without a PC (drivers…) count as in the office on working days
    start_date: Optional[date]  # first working day; earlier days are excluded from the % columns
    active: bool
    name_en: str = ""  # "Surname Name" in Latin letters for the e-mail letter; empty = transliterate automatically
    hr_only: bool = False  # visible only in the HR calendar: not in the assistants' pages, reports, public calendar or API
    vac_extra: float = 0.0  # extra vacation days a year (irregular working day etc.), see server/vacation.py
    vac_carry: float = 0.0  # vacation days carried over from earlier periods (opening balance)
    vac_norm: Optional[float] = None  # the person's own vacation days a year (HR card); None = the office's norm + vac_extra
    no_attendance: bool = False       # in the calendars (assistants', public, HR, day summary, API) but NOT in the attendance
                                      # reports (weekly %, hours, start of work)
    vac_from: Optional[date] = None   # start of the current contract (HR card): vacation accrues and is deducted from this day;
                                      # marks before it stay in the calendar as a picture only. None = from start_date


@dataclass
class UnmappedLogin:
    domain: str
    user: str
    last_seen_utc: datetime
    packets: int
    host: str
    source_ip: str = ""  # of the most recent packet; lets the UI guess which office the person is in

    @property
    def display(self) -> str:
        return f"{self.domain}\\{self.user}" if self.domain else self.user


class AttendanceStore:
    def __init__(self, db_path: str):
        self._db_path = db_path
        self._ensure_schema()

    # ------------------------------------------------------------------ plumbing
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _ensure_schema(self) -> None:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS att_employees (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    full_name      TEXT    NOT NULL,
                    job_title      TEXT    NOT NULL DEFAULT '',
                    dep            TEXT    NOT NULL DEFAULT '',
                    office         TEXT    NOT NULL DEFAULT '',
                    sort_order     INTEGER NOT NULL DEFAULT 0,
                    default_status TEXT    NOT NULL DEFAULT 'auto',
                    start_date     TEXT,
                    active         INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS att_logins (
                    domain      TEXT NOT NULL,
                    user_name   TEXT NOT NULL,
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    PRIMARY KEY (domain, user_name)
                );
                CREATE TABLE IF NOT EXISTS att_ignored_logins (
                    domain    TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    PRIMARY KEY (domain, user_name)
                );
                CREATE TABLE IF NOT EXISTS att_absences (
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    day         TEXT    NOT NULL,
                    kind        TEXT    NOT NULL,
                    updated_by  TEXT    NOT NULL DEFAULT '',
                    updated_at  TEXT    NOT NULL,
                    PRIMARY KEY (employee_id, day)
                );
                CREATE TABLE IF NOT EXISTS att_holidays (
                    office     TEXT NOT NULL,
                    day        TEXT NOT NULL,
                    name       TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (office, day)
                );
                -- Moved working days of an office: kind 'work' (a weekend day it works) | 'off' (a weekday it does not).
                CREATE TABLE IF NOT EXISTS att_day_moves (
                    office     TEXT NOT NULL,
                    day        TEXT NOT NULL,
                    kind       TEXT NOT NULL,
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (office, day)
                );
                -- Late arrival is informational only: a separate layer next to att_absences that no
                -- report or percentage reads. It is handed out through the status API and nothing else.
                CREATE TABLE IF NOT EXISTS att_late (
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    day         TEXT    NOT NULL,
                    reason      TEXT    NOT NULL DEFAULT '',
                    updated_by  TEXT    NOT NULL DEFAULT '',
                    updated_at  TEXT    NOT NULL,
                    PRIMARY KEY (employee_id, day)
                );
                -- Training ("Обучение") with a from-to time: informational like att_late (no report or
                -- percentage reads it); only the status API and the calendars show it.
                CREATE TABLE IF NOT EXISTS att_training (
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    day         TEXT    NOT NULL,
                    time_from   TEXT    NOT NULL,
                    time_to     TEXT    NOT NULL,
                    updated_by  TEXT    NOT NULL DEFAULT '',
                    updated_at  TEXT    NOT NULL,
                    PRIMARY KEY (employee_id, day)
                );
                CREATE TABLE IF NOT EXISTS att_late_reasons (
                    id   INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL UNIQUE COLLATE NOCASE
                );
                -- HR calendar: remaining vacation days per person and year (typed in by HR, like the
                -- "Days till year end" column of the Excel sheet) and small per-year settings.
                CREATE TABLE IF NOT EXISTS att_hr_balance (
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    year        INTEGER NOT NULL,
                    days_left   INTEGER,
                    updated_by  TEXT NOT NULL DEFAULT '',
                    updated_at  TEXT NOT NULL,
                    PRIMARY KEY (employee_id, year)
                );
                CREATE TABLE IF NOT EXISTS att_hr_meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                -- HR calendar: a free-text note on a day, with or without a mark. Per employee and day.
                CREATE TABLE IF NOT EXISTS att_hr_notes (
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    day         TEXT    NOT NULL,
                    note        TEXT    NOT NULL,
                    updated_by  TEXT    NOT NULL DEFAULT '',
                    updated_at  TEXT    NOT NULL,
                    PRIMARY KEY (employee_id, day)
                );
                -- HR calendar: vacation days written off ("Списание отпуска"). Affects the vacation balance and nothing else.
                CREATE TABLE IF NOT EXISTS att_hr_writeoff (
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    day         TEXT    NOT NULL,
                    updated_by  TEXT    NOT NULL DEFAULT '',
                    updated_at  TEXT    NOT NULL,
                    PRIMARY KEY (employee_id, day)
                );
                CREATE TABLE IF NOT EXISTS att_audit (
                    id       INTEGER PRIMARY KEY AUTOINCREMENT,
                    at_utc   TEXT NOT NULL,
                    username TEXT NOT NULL,
                    action   TEXT NOT NULL,
                    details  TEXT NOT NULL DEFAULT ''
                );
                -- What employees did on the self-service vacation page: a notification for HR (new until marked seen).
                CREATE TABLE IF NOT EXISTS att_vac_requests (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    kind        TEXT    NOT NULL,           -- 'plan' | 'cancel'
                    start_day   TEXT    NOT NULL,
                    end_day     TEXT    NOT NULL,
                    days        INTEGER NOT NULL,
                    created_at  TEXT    NOT NULL,
                    actor       TEXT    NOT NULL DEFAULT '',
                    seen_by     TEXT,
                    seen_at     TEXT,
                    day_list    TEXT                        -- the exact days, comma separated (NULL: recorded before v5.47)
                );
                CREATE INDEX IF NOT EXISTS ix_att_vac_requests_seen ON att_vac_requests (seen_at);
                -- "The computer was handed over to a colleague": the packets of the employee's logins in these days
                -- (whole days of the employee's office, both ends included) are not counted as his or her work.
                CREATE TABLE IF NOT EXISTS att_handover (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    employee_id INTEGER NOT NULL REFERENCES att_employees(id),
                    start_day   TEXT    NOT NULL,
                    end_day     TEXT    NOT NULL,
                    host        TEXT    NOT NULL DEFAULT '',     -- empty = every computer of the login, otherwise this one only
                    note        TEXT    NOT NULL DEFAULT '',
                    created_at  TEXT    NOT NULL,
                    created_by  TEXT    NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS ix_att_handover_emp ON att_handover (employee_id);
                """
            )

        # Older databases: add the hr_only flag.
        with self._connect() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(att_employees)")}
            if "hr_only" not in cols:
                conn.execute("ALTER TABLE att_employees ADD COLUMN hr_only INTEGER NOT NULL DEFAULT 0")
            if "name_en" not in cols:
                conn.execute("ALTER TABLE att_employees ADD COLUMN name_en TEXT NOT NULL DEFAULT ''")
            if "vac_extra" not in cols:
                conn.execute("ALTER TABLE att_employees ADD COLUMN vac_extra REAL NOT NULL DEFAULT 0")
            if "vac_carry" not in cols:
                conn.execute("ALTER TABLE att_employees ADD COLUMN vac_carry REAL NOT NULL DEFAULT 0")
            if "vac_norm" not in cols:
                conn.execute("ALTER TABLE att_employees ADD COLUMN vac_norm REAL")
            if "vac_from" not in cols:
                conn.execute("ALTER TABLE att_employees ADD COLUMN vac_from TEXT")
            if "no_attendance" not in cols:
                conn.execute("ALTER TABLE att_employees ADD COLUMN no_attendance INTEGER NOT NULL DEFAULT 0")

            if "day_list" not in {r["name"] for r in conn.execute("PRAGMA table_info(att_vac_requests)")}:
                try:
                    conn.execute("ALTER TABLE att_vac_requests ADD COLUMN day_list TEXT")
                except sqlite3.OperationalError as exc:      # another worker of the service has just added it
                    if "duplicate column" not in str(exc):
                        raise

        # Makes "which logins are new?" cheap on a large heartbeat log. The table is created
        # by the listener/PresenceRepository; if it doesn't exist yet there is nothing to index.
        try:
            with self._connect() as conn:
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS ix_presence_events_user_time "
                    "ON presence_events (user_name, domain, received_at_utc);"
                )
        except sqlite3.OperationalError:
            pass

    def audit(self, username: str, action: str, details: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), username or "?", action, details),
            )

    def recent_audit(self, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT at_utc, username, action, details FROM att_audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "at_utc": datetime.fromisoformat(r["at_utc"]),
                "username": r["username"],
                "action": r["action"],
                "details": r["details"],
            }
            for r in rows
        ]

    def audit_users(self) -> list[str]:
        with self._connect() as conn:
            return [r[0] for r in conn.execute("SELECT DISTINCT username FROM att_audit ORDER BY username COLLATE NOCASE")]

    def audit_actions(self) -> list[str]:
        with self._connect() as conn:
            return [r[0] for r in conn.execute("SELECT DISTINCT action FROM att_audit ORDER BY action")]

    def audit_query(
        self,
        *,
        username: str = "",
        action: str = "",
        text: str = "",
        since_utc: Optional[datetime] = None,
        until_utc: Optional[datetime] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        """Журнал изменений с фильтрами, новые сверху. Возвращает (строки страницы, всего найдено).
        Поиск по тексту без учёта регистра и для кириллицы (SQLite LIKE это умеет только для ASCII)."""
        where, args = [], []
        if username:
            where.append("username = ?"); args.append(username)
        if action:
            where.append("action = ?"); args.append(action)
        if since_utc is not None:
            where.append("at_utc >= ?"); args.append(since_utc.astimezone(timezone.utc).isoformat())
        if until_utc is not None:
            where.append("at_utc < ?"); args.append(until_utc.astimezone(timezone.utc).isoformat())
        needle = " ".join((text or "").split()).casefold()
        if needle:
            esc = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(pyfold(details) LIKE ? ESCAPE '\\' OR pyfold(username) LIKE ? ESCAPE '\\' OR pyfold(action) LIKE ? ESCAPE '\\')")
            args += [f"%{esc}%"] * 3
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._connect() as conn:
            conn.create_function("pyfold", 1, lambda v: (v or "").casefold(), deterministic=True)
            total = int(conn.execute("SELECT COUNT(*) FROM att_audit" + clause, args).fetchone()[0])
            rows = conn.execute(
                "SELECT id, at_utc, username, action, details FROM att_audit" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?",
                args + [max(1, int(limit)), max(0, int(offset))],
            ).fetchall()
        return (
            [
                {
                    "id": r["id"],
                    "at_utc": datetime.fromisoformat(r["at_utc"]),
                    "username": r["username"],
                    "action": r["action"],
                    "label": AUDIT_LABELS.get(r["action"], r["action"]),
                    "details": r["details"],
                }
                for r in rows
            ],
            total,
        )

    # ------------------------------------------------------------------ employees
    @staticmethod
    def _employee(row: sqlite3.Row) -> Employee:
        return Employee(
            id=row["id"],
            full_name=row["full_name"],
            job_title=row["job_title"],
            dep=row["dep"],
            office=row["office"],
            sort_order=row["sort_order"],
            default_status=row["default_status"] if row["default_status"] in DEFAULT_STATUS_VALUES else "auto",
            start_date=date.fromisoformat(row["start_date"]) if row["start_date"] else None,
            active=bool(row["active"]),
            hr_only=bool(row["hr_only"]) if "hr_only" in row.keys() else False,
            name_en=(row["name_en"] or "") if "name_en" in row.keys() else "",
            vac_extra=float(row["vac_extra"] or 0) if "vac_extra" in row.keys() else 0.0,
            vac_carry=float(row["vac_carry"] or 0) if "vac_carry" in row.keys() else 0.0,
            vac_norm=(float(row["vac_norm"]) if row["vac_norm"] is not None else None) if "vac_norm" in row.keys() else None,
            vac_from=date.fromisoformat(row["vac_from"]) if "vac_from" in row.keys() and row["vac_from"] else None,
            no_attendance=bool(row["no_attendance"]) if "no_attendance" in row.keys() else False,
        )

    def list_employees(self, include_inactive: bool = False, include_hr_only: bool = False) -> list[Employee]:
        """People of the assistants' world. HR-only people are left out unless asked for (only the
        HR calendar and the admin's employee list ask), so reports, the API and the public
        calendar never see them."""
        where = []
        if not include_inactive:
            where.append("active = 1")
        if not include_hr_only:
            where.append("hr_only = 0")
        sql = "SELECT * FROM att_employees" + (" WHERE " + " AND ".join(where) if where else "")
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._employee(r) for r in rows]

    def get_employee(self, employee_id: int, include_hr_only: bool = False) -> Optional[Employee]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
        emp = self._employee(row) if row else None
        if emp is not None and emp.hr_only and not include_hr_only:
            return None
        return emp

    def add_employee(
        self,
        full_name: str,
        job_title: str = "",
        dep: str = "",
        office: str = "",
        default_status: str = "auto",
        start_date: Optional[date] = None,
        hr_only: bool = False,
    ) -> int:
        full_name = " ".join((full_name or "").split())
        if not full_name:
            raise ValueError("Имя и фамилия обязательны.")
        if default_status not in DEFAULT_STATUS_VALUES:
            default_status = "auto"
        with self._connect() as conn:
            nxt = conn.execute(
                "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM att_employees WHERE office = ?", (office,)
            ).fetchone()[0]
            cur = conn.execute(
                "INSERT INTO att_employees (full_name, job_title, dep, office, sort_order, default_status, start_date, active, hr_only) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (
                    full_name,
                    " ".join((job_title or "").split()),
                    " ".join((dep or "").split()),
                    office,
                    nxt,
                    default_status,
                    start_date.isoformat() if start_date else None,
                    1 if hr_only else 0,
                ),
            )
            return int(cur.lastrowid)

    def set_order(self, employee_ids: list[int]) -> None:
        """Write sort_order 1, 2, 3 … in the given order (one office: its whole list, hidden and HR-only people too)."""
        with self._connect() as conn:
            for n, eid in enumerate(employee_ids, start=1):
                conn.execute("UPDATE att_employees SET sort_order = ? WHERE id = ?", (n, eid))

    def update_employee(
        self,
        employee_id: int,
        *,
        full_name: str,
        job_title: str,
        dep: str,
        office: str,
        default_status: str,
        start_date: Optional[date],
        active: bool,
        sort_order: Optional[int] = None,
        hr_only: Optional[bool] = None,
        name_en: Optional[str] = None,
        no_attendance: Optional[bool] = None,
    ) -> None:
        full_name = " ".join((full_name or "").split())
        if not full_name:
            raise ValueError("Имя и фамилия обязательны.")
        if default_status not in DEFAULT_STATUS_VALUES:
            default_status = "auto"
        with self._connect() as conn:
            current = conn.execute("SELECT sort_order, office FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if current is None:
                raise ValueError("Сотрудник не найден.")
            order = sort_order if sort_order is not None else current["sort_order"]
            if sort_order is None and current["office"] != office:
                order = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM att_employees WHERE office = ?", (office,)
                ).fetchone()[0]
            conn.execute(
                "UPDATE att_employees SET full_name=?, job_title=?, dep=?, office=?, sort_order=?, "
                "default_status=?, start_date=?, active=?, hr_only=COALESCE(?, hr_only), name_en=COALESCE(?, name_en) WHERE id=?",
                (
                    full_name,
                    " ".join((job_title or "").split()),
                    " ".join((dep or "").split()),
                    office,
                    order,
                    default_status,
                    start_date.isoformat() if start_date else None,
                    1 if active else 0,
                    None if hr_only is None else (1 if hr_only else 0),
                    None if name_en is None else " ".join(name_en.split()),
                    employee_id,
                ),
            )
            if no_attendance is not None:
                conn.execute("UPDATE att_employees SET no_attendance = ? WHERE id = ?", (1 if no_attendance else 0, employee_id))

    def seed_if_empty(self, seed_path: Path = SEED_PATH) -> int:
        """Loads the starter people list (from the original attendance PDF). Does nothing
        — returns 0 — if there already are employees. Returns how many were added."""
        with self._connect() as conn:
            if conn.execute("SELECT COUNT(*) FROM att_employees").fetchone()[0]:
                return 0
            seed = json.loads(Path(seed_path).read_text(encoding="utf-8"))
            for item in seed:
                conn.execute(
                    "INSERT INTO att_employees (full_name, job_title, dep, office, sort_order, default_status, active) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1)",
                    (
                        item["full_name"],
                        item.get("job_title", ""),
                        item.get("dep", ""),
                        item["office"],
                        int(item.get("sort_order", 0)),
                        item.get("default_status", "auto"),
                    ),
                )
            return len(seed)

    # ------------------------------------------------------------------ logins
    def login_map(self) -> dict[tuple[str, str], int]:
        """(domain lower, user lower) -> employee_id"""
        with self._connect() as conn:
            rows = conn.execute("SELECT domain, user_name, employee_id FROM att_logins").fetchall()
        return {(_norm(r["domain"]), _norm(r["user_name"])): r["employee_id"] for r in rows}

    def logins_by_employee(self) -> dict[int, list[tuple[str, str]]]:
        out: dict[int, list[tuple[str, str]]] = {}
        with self._connect() as conn:
            rows = conn.execute("SELECT domain, user_name, employee_id FROM att_logins ORDER BY domain, user_name").fetchall()
        for r in rows:
            out.setdefault(r["employee_id"], []).append((r["domain"], r["user_name"]))
        return out

    def employee_data_counts(self, employee_id: int) -> dict[str, int]:
        """How much would disappear together with this employee (for the confirmation text)."""
        with self._connect() as conn:
            def n(table: str) -> int:
                return int(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE employee_id = ?", (employee_id,)).fetchone()[0])
            return {
                "marks": n("att_absences"),
                "late": n("att_late"),
                "training": n("att_training"),
                "logins": n("att_logins"),
            }

    def delete_employee(self, employee_id: int, ignore_logins: bool = False) -> Optional[dict[str, int]]:
        """Permanently removes the person with all their marks (absences, late, training) and
        login links, in one transaction. Heartbeat history is NOT touched. Returns what was
        removed, or None if there is no such employee. With `ignore_logins` the freed logins are put
        on the ignore list so they do not come back as "new users"."""
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM att_employees WHERE id = ?", (employee_id,)).fetchone() is None:
                return None
            counts = {
                "marks": conn.execute("DELETE FROM att_absences WHERE employee_id = ?", (employee_id,)).rowcount,
                "late": conn.execute("DELETE FROM att_late WHERE employee_id = ?", (employee_id,)).rowcount,
                "training": conn.execute("DELETE FROM att_training WHERE employee_id = ?", (employee_id,)).rowcount,
            }
            logins = conn.execute(
                "SELECT domain, user_name FROM att_logins WHERE employee_id = ?", (employee_id,)
            ).fetchall()
            conn.execute("DELETE FROM att_logins WHERE employee_id = ?", (employee_id,))
            if ignore_logins:
                for r in logins:
                    conn.execute(
                        "INSERT OR IGNORE INTO att_ignored_logins (domain, user_name) VALUES (?, ?)",
                        (r["domain"], r["user_name"]),
                    )
            counts["logins"] = len(logins)
            conn.execute("DELETE FROM att_hr_balance WHERE employee_id = ?", (employee_id,))
            conn.execute("DELETE FROM att_hr_notes WHERE employee_id = ?", (employee_id,))
            conn.execute("DELETE FROM att_hr_writeoff WHERE employee_id = ?", (employee_id,))
            conn.execute("DELETE FROM att_handover WHERE employee_id = ?", (employee_id,))
            conn.execute("DELETE FROM att_employees WHERE id = ?", (employee_id,))
        return counts

    # ------------------------------------------------------------------ computer handed over to a colleague
    def add_handover(self, employee_id: int, start: date, end: date, host: str = "", note: str = "", username: str = "") -> int:
        """From now on the packets of this employee's logins in the days start..end (both included, whole days of the
        employee's office) are not counted as work. `host` limits it to one computer (empty = all of the login's computers)."""
        if end < start:
            raise ValueError("Дата «по» раньше даты «с».")
        if (end - start).days + 1 > _MAX_RANGE_DAYS:
            raise ValueError("Период слишком длинный (не больше 400 дней).")
        host, note = (host or "").strip()[:80], (note or "").strip()[:300]
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM att_employees WHERE id = ?", (employee_id,)).fetchone() is None:
                raise ValueError("Сотрудник не найден.")
            cur = conn.execute(
                "INSERT INTO att_handover (employee_id, start_day, end_day, host, note, created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (employee_id, start.isoformat(), end.isoformat(), host, note, datetime.now(timezone.utc).isoformat(timespec="seconds"), username),
            )
            return int(cur.lastrowid)

    def list_handovers(self, employee_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, start_day, end_day, host, note, created_at, created_by FROM att_handover WHERE employee_id = ? "
                "ORDER BY start_day DESC, id DESC", (employee_id,)
            ).fetchall()
        return [
            {"id": r["id"], "start": date.fromisoformat(r["start_day"]), "end": date.fromisoformat(r["end_day"]), "host": r["host"],
             "note": r["note"], "created_at": r["created_at"], "created_by": r["created_by"]}
            for r in rows
        ]

    def delete_handover(self, employee_id: int, handover_id: int) -> Optional[dict]:
        """Removes the period (only if it is this employee's); returns what was removed, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT start_day, end_day, host FROM att_handover WHERE id = ? AND employee_id = ?", (handover_id, employee_id)
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM att_handover WHERE id = ?", (handover_id,))
        return {"start": row["start_day"], "end": row["end_day"], "host": row["host"]}

    def handover_windows(self, tz_for_office) -> dict[tuple[str, str], list[tuple[datetime, datetime, str]]]:
        """(domain lower, user lower) -> [(from_utc, to_utc, host lower or ""), ...] for every login of an employee who handed
        the computer over. The days are the days of the employee's office (`tz_for_office(office) -> ZoneInfo`)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT l.domain, l.user_name, h.start_day, h.end_day, h.host, e.office "
                "FROM att_handover h JOIN att_employees e ON e.id = h.employee_id JOIN att_logins l ON l.employee_id = h.employee_id"
            ).fetchall()
        out: dict[tuple[str, str], list[tuple[datetime, datetime, str]]] = {}
        for r in rows:
            tz = tz_for_office(r["office"])
            a = datetime.combine(date.fromisoformat(r["start_day"]), datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
            b = datetime.combine(date.fromisoformat(r["end_day"]) + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
            out.setdefault((_norm(r["domain"]), _norm(r["user_name"])), []).append((a, b, _norm(r["host"])))
        return out

    def link_login(self, domain: str, user: str, employee_id: int) -> None:
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM att_employees WHERE id = ?", (employee_id,)).fetchone() is None:
                raise ValueError("Сотрудник не найден.")
            conn.execute(
                "INSERT OR REPLACE INTO att_logins (domain, user_name, employee_id) VALUES (?, ?, ?)",
                (_norm(domain), _norm(user), employee_id),
            )
            conn.execute("DELETE FROM att_ignored_logins WHERE domain = ? AND user_name = ?", (_norm(domain), _norm(user)))

    def unlink_login(self, domain: str, user: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM att_logins WHERE domain = ? AND user_name = ?", (_norm(domain), _norm(user)))

    def ignore_login(self, domain: str, user: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO att_ignored_logins (domain, user_name) VALUES (?, ?)", (_norm(domain), _norm(user))
            )

    def unignore_all(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM att_ignored_logins")

    def unmapped_logins(self, since_utc: datetime) -> list[UnmappedLogin]:
        """Logins that sent heartbeats since `since_utc` but belong to nobody yet and were
        not dismissed — i.e. new people the assistant still has to name."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT domain, user_name, MAX(received_at_utc) AS last_seen, COUNT(*) AS n, MAX(host_name) AS host "
                "FROM presence_events WHERE received_at_utc >= ? GROUP BY domain, user_name",
                (since_utc.isoformat(),),
            ).fetchall()
            known = {(_norm(r["domain"]), _norm(r["user_name"])) for r in conn.execute("SELECT domain, user_name FROM att_logins")}
            ignored = {
                (_norm(r["domain"]), _norm(r["user_name"]))
                for r in conn.execute("SELECT domain, user_name FROM att_ignored_logins")
            }
        out: list[UnmappedLogin] = []
        with self._connect() as conn:
            for r in rows:
                key = (_norm(r["domain"]), _norm(r["user_name"]))
                if key in known or key in ignored:
                    continue
                last = conn.execute(
                    "SELECT source_ip, host_name FROM presence_events WHERE user_name = ? AND domain = ? "
                    "ORDER BY received_at_utc DESC LIMIT 1",
                    (r["user_name"], r["domain"]),
                ).fetchone()
                out.append(
                    UnmappedLogin(
                        domain=r["domain"],
                        user=r["user_name"],
                        last_seen_utc=datetime.fromisoformat(r["last_seen"]),
                        packets=r["n"],
                        host=(last["host_name"] if last else r["host"]) or "",
                        source_ip=(last["source_ip"] if last else "") or "",
                    )
                )
        out.sort(key=lambda u: u.last_seen_utc, reverse=True)
        return out

    # ------------------------------------------------------------------ absences
    def get_absences(self, start: date, end: date, raw: bool = False, plan: bool = False) -> dict[tuple[int, date], str]:
        """(employee_id, day) -> kind, for start <= day <= end (inclusive). HR-only kinds are reported the way
        everybody else may see them (PUBLIC_KIND: pv, pvw, sl, ul -> "vacation", sk -> "sick"); only the HR calendar
        passes raw=True to see them as they are. plan=True (the assistants' and the public calendar): the planned
        vacation (pv, pvw) stays apart as "vplan" so that it can be drawn differently from an approved vacation."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT employee_id, day, kind FROM att_absences WHERE day >= ? AND day <= ?",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        out: dict[tuple[int, date], str] = {}
        for r in rows:
            kind = r["kind"]
            if not raw:
                if plan and kind in PLAN_KINDS:
                    kind = "vplan"
                else:
                    kind = PUBLIC_KIND.get(kind, kind)
            out[(r["employee_id"], date.fromisoformat(r["day"]))] = kind
        return out

    def set_range(
        self, employee_id: int, start: date, end: date, kind: Optional[str], username: str = "",
        *, hr: bool = False, skip_days: Optional[set] = None,
    ) -> int:
        """Marks every day start..end (inclusive, weekends included — the report only prints
        Mon–Fri) as `kind`, or clears the marks when kind is None. Returns the number of days
        touched. Past, present and far-future dates are all allowed (vacations are entered
        months ahead).

        hr=False (the assistants' calendar): only KINDS; an assistant's "vacation" never overwrites a
        day HR has marked pv/pvw/sl/ul (they already look like vacation to the assistant) — and the assistant's
        "sick" does not replace HR's SK (it looks like "sick" to them already).
        hr=True (the HR calendar): HR_PALETTE kinds; "clear" removes only the statuses HR can see
        (an assistant's "office"/"new" marks stay) together with the write-off; a vacation mark (V, PV, TD) replaces
        the write-off of the day."""
        if kind is not None and kind not in (HR_PALETTE if hr else KINDS):
            raise ValueError("Неизвестный тип отметки.")
        if end < start:
            start, end = end, start
        days = (end - start).days + 1
        if days > _MAX_RANGE_DAYS:
            raise ValueError(f"Слишком длинный период (максимум {_MAX_RANGE_DAYS} дней).")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            for i in range(days):
                day = (start + timedelta(days=i)).isoformat()
                if skip_days and (start + timedelta(days=i)) in skip_days:
                    continue
                if kind is None:
                    if hr:
                        conn.execute(
                            "DELETE FROM att_absences WHERE employee_id = ? AND day = ? AND kind IN (%s)"
                            % ",".join("?" * len(HR_PALETTE)),
                            (employee_id, day, *HR_PALETTE),
                        )
                        conn.execute("DELETE FROM att_hr_writeoff WHERE employee_id = ? AND day = ?", (employee_id, day))
                        conn.execute("DELETE FROM att_hr_notes WHERE employee_id = ? AND day = ?", (employee_id, day))
                    else:
                        conn.execute("DELETE FROM att_absences WHERE employee_id = ? AND day = ?", (employee_id, day))
                        # HR's note stays: the assistant does not see it, and a note needs no mark
                else:
                    if kind == "vacation" and not hr:
                        cur = conn.execute(
                            "SELECT kind FROM att_absences WHERE employee_id = ? AND day = ?", (employee_id, day)
                        ).fetchone()
                        if cur is not None and cur["kind"] in HR_KINDS:
                            continue
                    if kind == "sick" and not hr:
                        cur = conn.execute(
                            "SELECT kind FROM att_absences WHERE employee_id = ? AND day = ?", (employee_id, day)
                        ).fetchone()
                        if cur is not None and cur["kind"] == SK_KIND:
                            continue
                    conn.execute(
                        "INSERT OR REPLACE INTO att_absences (employee_id, day, kind, updated_by, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (employee_id, day, kind, username, now),
                    )
                    if hr and kind in VACATION_MARKS:
                        conn.execute("DELETE FROM att_hr_writeoff WHERE employee_id = ? AND day = ?", (employee_id, day))
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (
                    now,
                    username or "?",
                    "absence" if kind else "absence-clear",
                    f"{emp['full_name']}: {start.isoformat()}..{end.isoformat()} -> {kind or 'очищено'}",
                ),
            )
        return days

    # ------------------------------------------------------------------ vacation write-off (HR only)
    def hr_get_writeoffs(self, start: date, end: date) -> set[tuple[int, date]]:
        """{(employee_id, day)} of the written-off vacation days. Only for the HR calendar and the vacation counters."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT employee_id, day FROM att_hr_writeoff WHERE day >= ? AND day <= ?", (start.isoformat(), end.isoformat())
            ).fetchall()
        return {(r["employee_id"], date.fromisoformat(r["day"])) for r in rows}

    def hr_set_writeoff(
        self, employee_id: int, start: date, end: date, on: bool, username: str = "", *, skip_days: Optional[set] = None,
    ) -> tuple[list[date], int]:
        """Writes the days start..end off the vacation balance, or takes the write-off back (on=False). No other mark is
        touched. Days that already carry a vacation mark (V, PV, TD) are left out: they are deducted anyway.
        Returns (days changed, days left out because of a vacation mark)."""
        if end < start:
            start, end = end, start
        n = (end - start).days + 1
        if n > _MAX_RANGE_DAYS:
            raise ValueError(f"Слишком длинный период (максимум {_MAX_RANGE_DAYS} дней).")
        now = datetime.now(timezone.utc).isoformat()
        span = (employee_id, start.isoformat(), end.isoformat())
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            kinds = {r["day"]: r["kind"] for r in conn.execute(
                "SELECT day, kind FROM att_absences WHERE employee_id = ? AND day >= ? AND day <= ?", span)}
            before = {r["day"] for r in conn.execute(
                "SELECT day FROM att_hr_writeoff WHERE employee_id = ? AND day >= ? AND day <= ?", span)}
            changed: list[date] = []
            taken = 0
            for i in range(n):
                d = start + timedelta(days=i)
                iso = d.isoformat()
                if not on:
                    if iso in before:
                        conn.execute("DELETE FROM att_hr_writeoff WHERE employee_id = ? AND day = ?", (employee_id, iso))
                        changed.append(d)
                elif skip_days and d in skip_days:
                    continue
                elif kinds.get(iso) in VACATION_MARKS:
                    taken += 1
                elif iso not in before:
                    conn.execute(
                        "INSERT INTO att_hr_writeoff (employee_id, day, updated_by, updated_at) VALUES (?, ?, ?, ?)",
                        (employee_id, iso, username, now),
                    )
                    changed.append(d)
            if changed:
                conn.execute(
                    "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                    (now, username or "?", "hr-writeoff" if on else "hr-writeoff-clear",
                     f"{emp['full_name']}: {changed[0].isoformat()}..{changed[-1].isoformat()}, дней: {len(changed)}"),
                )
        return changed, taken

    # ------------------------------------------------------------------ self-service vacation planning (server/self_vacation.py)
    def logins_from_ip(self, source_ip: str, since_utc: datetime) -> list[tuple[str, str, str, datetime]]:
        """The Windows accounts whose agent sent a packet from this IP since `since_utc`:
        [(domain, user, host, last packet UTC)], the most recent first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT domain, user_name, MAX(received_at_utc) AS last_seen, MAX(host_name) AS host FROM presence_events "
                "WHERE source_ip = ? AND received_at_utc >= ? GROUP BY domain, user_name ORDER BY last_seen DESC",
                (source_ip, since_utc.isoformat()),
            ).fetchall()
        return [(r["domain"], r["user_name"], r["host"] or "", datetime.fromisoformat(r["last_seen"])) for r in rows]

    def employee_for_login(self, domain: str, user: str) -> Optional[Employee]:
        """The employee (HR-only people included, inactive ones too) a Windows account is mapped to; None when the
        account is not mapped. Matching ignores case, as everywhere else."""
        eid = self.login_map().get((_norm(domain), _norm(user)))
        return self.get_employee(eid, include_hr_only=True) if eid is not None else None

    def plan_vacation_days(self, employee_id: int, days: list[date], username: str) -> tuple[int, int, int]:
        """The employee plans a vacation himself: marks `days` as PV (pv) — only the days that have no mark yet.
        Returns (added, already planned, blocked by another mark). Never touches an existing mark."""
        now = datetime.now(timezone.utc).isoformat()
        added = already = blocked = 0
        added_days: list[date] = []
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            for d in days:
                cur = conn.execute("SELECT kind FROM att_absences WHERE employee_id = ? AND day = ?", (employee_id, d.isoformat())).fetchone()
                if cur is None:
                    conn.execute(
                        "INSERT INTO att_absences (employee_id, day, kind, updated_by, updated_at) VALUES (?, ?, 'pv', ?, ?)",
                        (employee_id, d.isoformat(), username, now),
                    )
                    added += 1
                    added_days.append(d)
                elif cur["kind"] == "pv":
                    already += 1
                else:
                    blocked += 1
            if added:
                conn.execute(
                    "INSERT INTO att_vac_requests (employee_id, kind, start_day, end_day, days, created_at, actor, day_list) "
                    "VALUES (?, 'plan', ?, ?, ?, ?, ?, ?)",
                    (employee_id, min(added_days).isoformat(), max(added_days).isoformat(), added, now, username,
                     ",".join(d.isoformat() for d in sorted(added_days))),
                )
                conn.execute(
                    "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, 'self-plan', ?)",
                    (now, username, f"{emp['full_name']}: {min(days).isoformat()}..{max(days).isoformat()}, дней: {added}"
                                    + (f", пропущено (уже есть отметка): {blocked}" if blocked else "")),
                )
        return added, already, blocked

    def mark_info(self, employee_id: int, day: date) -> Optional[tuple[str, str]]:
        """(kind, who put it) of the mark of the day, None without a mark."""
        with self._connect() as conn:
            r = conn.execute("SELECT kind, updated_by FROM att_absences WHERE employee_id = ? AND day = ?", (employee_id, day.isoformat())).fetchone()
        return (r["kind"], r["updated_by"] or "") if r else None

    def self_set_remote(self, employee_id: int, day: date, username: str) -> str:
        """The employee marks his own day as remote work ("Удалёнка"): 'added', 'already' (the day is already remote) or 'blocked'
        (another mark stands there: vacation, sick leave, trip, an assistant's mark...; it is never overwritten)."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            cur = conn.execute("SELECT kind FROM att_absences WHERE employee_id = ? AND day = ?", (employee_id, day.isoformat())).fetchone()
            if cur is not None:
                return "already" if cur["kind"] == "remote" else "blocked"
            conn.execute("INSERT INTO att_absences (employee_id, day, kind, updated_by, updated_at) VALUES (?, ?, 'remote', ?, ?)",
                         (employee_id, day.isoformat(), username, now))
            conn.execute("INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, 'self-remote', ?)",
                         (now, username, f"{emp['full_name']}: {day.isoformat()}"))
        return "added"

    def self_clear_remote(self, employee_id: int, day: date, username: str) -> bool:
        """Takes back the remote mark the employee put himself (updated_by 'self:...'); a mark put by HR or an assistant stays."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            n = conn.execute("DELETE FROM att_absences WHERE employee_id = ? AND day = ? AND kind = 'remote' AND updated_by LIKE 'self:%'",
                             (employee_id, day.isoformat())).rowcount
            if n:
                conn.execute("INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, 'self-remote-clear', ?)",
                             (now, username, f"{emp['full_name']}: {day.isoformat()}"))
        return bool(n)

    def cancel_planned_days(self, employee_id: int, days: list[date], username: str) -> int:
        """The employee takes back his own planned vacation: removes the PV mark (and only PV: nothing HR approved or
        put under review) from `days`. The HR notes are left. Returns how many days were removed."""
        now = datetime.now(timezone.utc).isoformat()
        removed = 0
        removed_days: list[date] = []
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            for d in days:
                n = conn.execute(
                    "DELETE FROM att_absences WHERE employee_id = ? AND day = ? AND kind = 'pv'", (employee_id, d.isoformat())
                ).rowcount
                removed += n
                if n:
                    removed_days.append(d)
            if removed:
                conn.execute(
                    "INSERT INTO att_vac_requests (employee_id, kind, start_day, end_day, days, created_at, actor, day_list) "
                    "VALUES (?, 'cancel', ?, ?, ?, ?, ?, ?)",
                    (employee_id, min(removed_days).isoformat(), max(removed_days).isoformat(), removed, now, username,
                     ",".join(d.isoformat() for d in sorted(removed_days))),
                )
                conn.execute(
                    "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, 'self-plan-clear', ?)",
                    (now, username, f"{emp['full_name']}: {min(days).isoformat()}..{max(days).isoformat()}, дней: {removed}"),
                )
        return removed

    # ------------------------------------------------------------------ requests from the self-service page
    def vac_requests_unseen(self) -> list[dict]:
        """Not yet acknowledged by HR, the newest first. Employees deleted since are skipped."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT r.id, r.employee_id, e.full_name, e.office, r.kind, r.start_day, r.end_day, r.days, r.created_at "
                "FROM att_vac_requests r JOIN att_employees e ON e.id = r.employee_id "
                "WHERE r.seen_at IS NULL ORDER BY r.id DESC LIMIT 200"
            ).fetchall()
        return [
            {
                "id": r["id"],
                "employee_id": r["employee_id"],
                "name": r["full_name"],
                "office": r["office"],
                "kind": r["kind"],
                "start": r["start_day"],
                "end": r["end_day"],
                "days": r["days"],
                "created_at": datetime.fromisoformat(r["created_at"]),
            }
            for r in rows
        ]

    _SELF_AUDIT = re.compile(r"^(?P<name>.*): (?P<a>\d{4}-\d\d-\d\d)\.\.(?P<b>\d{4}-\d\d-\d\d), дней: (?P<n>\d+)")

    def vac_requests_history(self) -> list[dict]:
        """Everything employees ever did on the self-service vacation page, the newest first: seen and unseen requests, people
        who are inactive or deleted by now included. What happened before att_vac_requests existed is taken from the audit log.
        "day_list" is None when the exact days were not recorded (then only start, end and the number of days are known)."""
        with self._connect() as conn:
            reqs = conn.execute("SELECT * FROM att_vac_requests").fetchall()
            log = conn.execute(
                "SELECT at_utc, username, action, details FROM att_audit WHERE action IN ('self-plan', 'self-plan-clear')").fetchall()
        logins = self.login_map()
        by_id = {e.id: e for e in self.list_employees(include_inactive=True, include_hr_only=True)}
        by_name: dict[str, list[int]] = {}
        for e in by_id.values():
            by_name.setdefault(_norm(e.full_name), []).append(e.id)
        # a request and its audit line are written together with the same time and author
        audit = {(r["at_utc"], r["username"]): (r, m) for r in log if (m := self._SELF_AUDIT.match(r["details"]))}
        out = []
        for r in reqs:
            _row, m = audit.pop((r["created_at"], r["actor"]), (None, None))
            out.append({
                "employee_id": r["employee_id"], "name": m["name"] if m else "", "kind": r["kind"],
                "start": date.fromisoformat(r["start_day"]), "end": date.fromisoformat(r["end_day"]), "days": r["days"],
                "day_list": [date.fromisoformat(x) for x in r["day_list"].split(",")] if r["day_list"] else None,
                "created_at": datetime.fromisoformat(r["created_at"]), "seen_by": r["seen_by"],
                "seen_at": datetime.fromisoformat(r["seen_at"]) if r["seen_at"] else None, "tracked": True,
            })
        for (at, actor), (r, m) in audit.items():
            domain, _, user = actor.removeprefix("self:").rpartition("\\")
            eid = logins.get((_norm(domain), _norm(user)))
            same = by_name.get(_norm(m["name"]), [])
            if eid is None and len(same) == 1:
                eid = same[0]
            out.append({
                "employee_id": eid, "name": m["name"], "kind": "plan" if r["action"] == "self-plan" else "cancel",
                "start": date.fromisoformat(m["a"]), "end": date.fromisoformat(m["b"]), "days": int(m["n"]), "day_list": None,
                "created_at": datetime.fromisoformat(at), "seen_by": None, "seen_at": None, "tracked": False,
            })
        for x in out:
            x["employee"] = by_id.get(x["employee_id"])
            x["name"] = x["employee"].full_name if x["employee"] else x["name"]
        out.sort(key=lambda x: x["created_at"], reverse=True)
        return out

    def vac_requests_unseen_count(self) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM att_vac_requests r JOIN att_employees e ON e.id = r.employee_id WHERE r.seen_at IS NULL"
            ).fetchone()[0]

    def vac_requests_mark_seen(self, ids: Optional[list[int]], username: str) -> int:
        """Acknowledge the given requests (None = all). Returns how many were marked."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            if ids is None:
                cur = conn.execute(
                    "UPDATE att_vac_requests SET seen_by = ?, seen_at = ? WHERE seen_at IS NULL", (username, now)
                )
            else:
                if not ids:
                    return 0
                marks = ",".join("?" * len(ids))
                cur = conn.execute(
                    f"UPDATE att_vac_requests SET seen_by = ?, seen_at = ? WHERE seen_at IS NULL AND id IN ({marks})",
                    (username, now, *ids),
                )
            return cur.rowcount

    # ------------------------------------------------------------------ holidays
    def get_holidays(self, start: date, end: date) -> dict[tuple[str, date], str]:
        """(office, day) -> holiday name ("" when unnamed), for start <= day <= end."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT office, day, name FROM att_holidays WHERE day >= ? AND day <= ?",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        return {(r["office"], date.fromisoformat(r["day"])): r["name"] for r in rows}

    def set_holidays(
        self, offices: Iterable[str], start: date, end: date, name: Optional[str], clear: bool = False, username: str = ""
    ) -> int:
        """Marks start..end (inclusive) as a holiday for each of `offices` (or removes the
        marks when clear=True). Returns the number of day*office entries touched."""
        offices = [o for o in dict.fromkeys(offices) if o]
        if not offices:
            raise ValueError("Не выбран офис.")
        if end < start:
            start, end = end, start
        days = (end - start).days + 1
        if days > _MAX_RANGE_DAYS:
            raise ValueError(f"Слишком длинный период (максимум {_MAX_RANGE_DAYS} дней).")
        name = " ".join((name or "").split())[:80]
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            for office in offices:
                for i in range(days):
                    day = (start + timedelta(days=i)).isoformat()
                    if clear:
                        conn.execute("DELETE FROM att_holidays WHERE office = ? AND day = ?", (office, day))
                    else:
                        conn.execute(
                            "INSERT OR REPLACE INTO att_holidays (office, day, name, updated_by, updated_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (office, day, name, username, now),
                        )
                        conn.execute("DELETE FROM att_day_moves WHERE office = ? AND day = ?", (office, day))
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (
                    now,
                    username or "?",
                    "holiday-clear" if clear else "holiday",
                    f"{', '.join(offices)}: {start.isoformat()}..{end.isoformat()}"
                    + ("" if clear else f" — {name or 'праздник'}")
                    + (" (снято)" if clear else ""),
                ),
            )
        return days * len(offices)

    # ------------------------------------------------------------------ moved working days (server/workdays.py)
    def get_day_moves(self, start: date, end: date) -> DayMoves:
        """The moved days of every office for start <= day <= end; ask its .workday(office, day)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT office, day, kind FROM att_day_moves WHERE day >= ? AND day <= ?", (start.isoformat(), end.isoformat())
            ).fetchall()
        return DayMoves({(r["office"], date.fromisoformat(r["day"])): r["kind"] for r in rows})

    def set_day_moves(self, office: str, start: date, end: date, kind: Optional[str], username: str = "") -> int:
        """Makes start..end working ("work") or non-working ("off") days of the office; None = back to the ordinary week.
        Only the exceptions are stored: a weekday made "work" or a Saturday made "off" is just an ordinary day again.
        "work" takes the holiday off the day (the office works); "off" leaves holidays alone (nobody works anyway).
        Returns how many days changed."""
        if not office:
            raise ValueError("Не выбран офис.")
        if kind is not None and kind not in MOVE_KINDS:
            raise ValueError("Некорректные данные.")
        if end < start:
            start, end = end, start
        n = (end - start).days + 1
        if n > _MAX_RANGE_DAYS:
            raise ValueError(f"Слишком длинный период (максимум {_MAX_RANGE_DAYS} дней).")
        now = datetime.now(timezone.utc).isoformat()
        span = (office, start.isoformat(), end.isoformat())
        with self._connect() as conn:
            moves = {r["day"]: r["kind"] for r in conn.execute(
                "SELECT day, kind FROM att_day_moves WHERE office = ? AND day >= ? AND day <= ?", span)}
            holidays = {r["day"] for r in conn.execute(
                "SELECT day FROM att_holidays WHERE office = ? AND day >= ? AND day <= ?", span)}
            changed: list[str] = []
            dropped: list[str] = []
            for i in range(n):
                d = start + timedelta(days=i)
                iso = d.isoformat()
                if kind == OFF and iso in holidays:
                    continue
                ordinary = WORK if d.weekday() < 5 else OFF
                want = None if kind == ordinary else kind
                touched = False
                if kind == WORK and iso in holidays:
                    conn.execute("DELETE FROM att_holidays WHERE office = ? AND day = ?", (office, iso))
                    dropped.append(iso)
                    touched = True
                if want != moves.get(iso):
                    if want is None:
                        conn.execute("DELETE FROM att_day_moves WHERE office = ? AND day = ?", (office, iso))
                    else:
                        conn.execute(
                            "INSERT OR REPLACE INTO att_day_moves (office, day, kind, updated_by, updated_at) VALUES (?, ?, ?, ?, ?)",
                            (office, iso, want, username, now),
                        )
                    touched = True
                if touched:
                    changed.append(iso)
            if changed:
                what = {WORK: "рабочие дни", OFF: "выходные дни", None: "обычные дни недели"}[kind]
                conn.execute(
                    "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                    (now, username or "?", "day-move" if kind else "day-move-clear",
                     f"{office}: {', '.join(changed)} -> {what}" + (f"; сняты праздники: {', '.join(dropped)}" if dropped else "")),
                )
        return len(changed)

    # ------------------------------------------------------------------ late arrival (informational)
    def get_late(self, start: date, end: date) -> dict[tuple[int, date], str]:
        """(employee_id, day) -> reason ("" when none), for start <= day <= end."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT employee_id, day, reason FROM att_late WHERE day >= ? AND day <= ?",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        return {(r["employee_id"], date.fromisoformat(r["day"])): r["reason"] for r in rows}

    def set_late(
        self, employee_id: int, start: date, end: date, reason: Optional[str], clear: bool = False, username: str = ""
    ) -> int:
        """Marks start..end (inclusive) as "Late arrival" with `reason` (free text, normally one of
        the saved reasons; may be empty), or removes the mark when clear=True. It never touches
        att_absences: the person's Office/Remote/... mark and every percentage stay as they are."""
        if end < start:
            start, end = end, start
        days = (end - start).days + 1
        if days > _MAX_RANGE_DAYS:
            raise ValueError(f"Слишком длинный период (максимум {_MAX_RANGE_DAYS} дней).")
        reason = " ".join((reason or "").split())[:80]
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            for i in range(days):
                day = (start + timedelta(days=i)).isoformat()
                if clear:
                    conn.execute("DELETE FROM att_late WHERE employee_id = ? AND day = ?", (employee_id, day))
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO att_late (employee_id, day, reason, updated_by, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (employee_id, day, reason, username, now),
                    )
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (
                    now,
                    username or "?",
                    "late-clear" if clear else "late",
                    f"{emp['full_name']}: {start.isoformat()}..{end.isoformat()}"
                    + (" (снято)" if clear else f" — {reason or 'без причины'}"),
                ),
            )
        return days

    def list_late_reasons(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT id, text FROM att_late_reasons ORDER BY id").fetchall()
        return [{"id": r["id"], "text": r["text"]} for r in rows]

    def add_late_reason(self, text: str, username: str = "") -> int:
        """Saves a new reason for the drop-down (a case-insensitive duplicate returns the existing one)."""
        text = " ".join((text or "").split())[:80]
        if not text:
            raise ValueError("Введите текст причины.")
        with self._connect() as conn:
            # SQLite's NOCASE only folds ASCII, so the Cyrillic-safe comparison is done here.
            for row in conn.execute("SELECT id, text FROM att_late_reasons").fetchall():
                if row["text"].casefold() == text.casefold():
                    return row["id"]
            cur = conn.execute("INSERT INTO att_late_reasons (text) VALUES (?)", (text,))
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), username or "?", "late-reason-add", text),
            )
            return int(cur.lastrowid)

    def delete_late_reason(self, reason_id: int, username: str = "") -> bool:
        """Removes a reason from the drop-down. Marks already made keep their text."""
        with self._connect() as conn:
            row = conn.execute("SELECT text FROM att_late_reasons WHERE id = ?", (reason_id,)).fetchone()
            if row is None:
                return False
            conn.execute("DELETE FROM att_late_reasons WHERE id = ?", (reason_id,))
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), username or "?", "late-reason-delete", row["text"]),
            )
        return True

    # ------------------------------------------------------------------ training (informational)
    def get_training(self, start: date, end: date) -> dict[tuple[int, date], tuple[str, str]]:
        """(employee_id, day) -> ("HH:MM", "HH:MM"), for start <= day <= end."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT employee_id, day, time_from, time_to FROM att_training WHERE day >= ? AND day <= ?",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        return {(r["employee_id"], date.fromisoformat(r["day"])): (r["time_from"], r["time_to"]) for r in rows}

    def set_training(
        self, employee_id: int, start: date, end: date, time_from: str = "", time_to: str = "",
        clear: bool = False, username: str = ""
    ) -> int:
        """Marks start..end (inclusive) as "Обучение" from time_from to time_to ("HH:MM", the same
        hours on every day of the range), or removes the mark when clear=True. Like Late arrival it
        lives next to — not instead of — the day's main mark and is never used by reports."""
        if not clear:
            time_from, time_to = (time_from or "").strip(), (time_to or "").strip()
            if not (_HHMM.match(time_from) and _HHMM.match(time_to)):
                raise ValueError("Укажите время «с» и «по» в формате ЧЧ:ММ.")
            if time_to <= time_from:
                raise ValueError("Время «по» должно быть позже времени «с».")
        if end < start:
            start, end = end, start
        days = (end - start).days + 1
        if days > _MAX_RANGE_DAYS:
            raise ValueError(f"Слишком длинный период (максимум {_MAX_RANGE_DAYS} дней).")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            for i in range(days):
                day = (start + timedelta(days=i)).isoformat()
                if clear:
                    conn.execute("DELETE FROM att_training WHERE employee_id = ? AND day = ?", (employee_id, day))
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO att_training (employee_id, day, time_from, time_to, updated_by, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (employee_id, day, time_from, time_to, username, now),
                    )
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (
                    now,
                    username or "?",
                    "training-clear" if clear else "training",
                    f"{emp['full_name']}: {start.isoformat()}..{end.isoformat()}"
                    + (" (снято)" if clear else f" {time_from}–{time_to}"),
                ),
            )
        return days

    # ------------------------------------------------------------------ HR calendar
    def hr_get_balances(self, year: int) -> dict[int, Optional[int]]:
        """employee_id -> "days till year end" typed in by HR for `year` (None = left empty)."""
        with self._connect() as conn:
            rows = conn.execute("SELECT employee_id, days_left FROM att_hr_balance WHERE year = ?", (int(year),)).fetchall()
        return {r["employee_id"]: r["days_left"] for r in rows}

    def hr_set_balance(self, employee_id: int, year: int, days_left: Optional[int], username: str = "") -> None:
        if days_left is not None and not (-366 <= int(days_left) <= 366):
            raise ValueError("Некорректное количество дней.")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            if days_left is None:
                conn.execute("DELETE FROM att_hr_balance WHERE employee_id = ? AND year = ?", (employee_id, int(year)))
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO att_hr_balance (employee_id, year, days_left, updated_by, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (employee_id, int(year), int(days_left), username, now),
                )
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (now, username or "?", "hr-balance", f"{emp['full_name']}: {int(year)} -> {'' if days_left is None else int(days_left)}"),
            )

    def hr_get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM att_hr_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def hr_set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            if value:
                conn.execute("INSERT OR REPLACE INTO att_hr_meta (key, value) VALUES (?, ?)", (key, value))
            else:
                conn.execute("DELETE FROM att_hr_meta WHERE key = ?", (key,))

    # ---- notes on days
    NOTE_MAX = 300

    def hr_get_notes(self, start: date, end: date) -> dict[tuple[int, date], str]:
        """(employee_id, day) -> note. A note does not need a mark on the day."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT employee_id, day, note FROM att_hr_notes WHERE day >= ? AND day <= ?",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        return {(r["employee_id"], date.fromisoformat(r["day"])): r["note"] for r in rows}

    def hr_set_note(self, employee_id: int, start: date, end: date, note: str, username: str = "") -> int:
        """Puts `note` (empty = removes it) on every day of start..end, marked or empty; returns how many days changed."""
        note = " ".join((note or "").split())
        if len(note) > self.NOTE_MAX:
            raise ValueError("Примечание слишком длинное (максимум 300 символов).")
        if end < start:
            start, end = end, start
        if (end - start).days + 1 > _MAX_RANGE_DAYS:
            raise ValueError(f"Слишком длинный период (максимум {_MAX_RANGE_DAYS} дней).")
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            n = 0
            for i in range((end - start).days + 1):
                day = (start + timedelta(days=i)).isoformat()
                if note:
                    conn.execute(
                        "INSERT OR REPLACE INTO att_hr_notes (employee_id, day, note, updated_by, updated_at) VALUES (?, ?, ?, ?, ?)",
                        (employee_id, day, note, username, now),
                    )
                    n += 1
                else:
                    n += conn.execute(
                        "DELETE FROM att_hr_notes WHERE employee_id = ? AND day = ?", (employee_id, day)
                    ).rowcount
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (now, username or "?", "hr-note" if note else "hr-note-clear",
                 f"{emp['full_name']}: {start.isoformat()}..{end.isoformat()}" + (f" -> {note}" if note else "")),
            )
        return n

    # ---- HR fields of the employee card
    def set_hr_fields(
        self, employee_id: int, *, start_date: Optional[date], vac_extra: float, vac_carry: float, username: str = "",
        vac_norm: object = ...,
        vac_from: object = ...,
    ) -> None:
        """What HR keeps in the employee card: the hire date, extra vacation days a year (irregular working
        day etc.) and the days carried over from earlier periods."""
        for v in (vac_extra, vac_carry):
            if not (-365 <= float(v) <= 365):
                raise ValueError("Некорректное количество дней.")
        if vac_norm is not ... and vac_norm is not None and not (0 <= float(vac_norm) <= 365):
            raise ValueError("Некорректное количество дней.")
        with self._connect() as conn:
            emp = conn.execute("SELECT full_name FROM att_employees WHERE id = ?", (employee_id,)).fetchone()
            if emp is None:
                raise ValueError("Сотрудник не найден.")
            conn.execute(
                "UPDATE att_employees SET start_date = ?, vac_extra = ?, vac_carry = ? WHERE id = ?",
                (start_date.isoformat() if start_date else None, round(float(vac_extra), 2), round(float(vac_carry), 2), employee_id),
            )
            if vac_norm is not ...:
                conn.execute("UPDATE att_employees SET vac_norm = ? WHERE id = ?",
                             (round(float(vac_norm), 2) if vac_norm is not None else None, employee_id))
            if vac_from is not ...:
                conn.execute("UPDATE att_employees SET vac_from = ? WHERE id = ?",
                             (vac_from.isoformat() if vac_from else None, employee_id))
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), username or "?", "hr-employee",
                 f"{emp['full_name']}: с {start_date.isoformat() if start_date else '—'}, доп. дни {round(float(vac_extra), 2):g}, перенос {round(float(vac_carry), 2):g}"
                 + ("" if vac_norm is ... else f", своя норма {'—' if vac_norm is None else f'{float(vac_norm):g}'}")
                 + ("" if vac_from is ... else f", отпуск с {vac_from.isoformat() if vac_from else '—'}")),
            )

    def hr_bulk_set(self, entries: Iterable[tuple[int, date, str]], username: str = "", note: str = "") -> int:
        """Writes many (employee_id, day, kind) marks in one transaction (the Excel import). One audit line."""
        now = datetime.now(timezone.utc).isoformat()
        n = 0
        with self._connect() as conn:
            for emp_id, day, kind in entries:
                if kind not in HR_PALETTE:
                    raise ValueError("Неизвестный тип отметки.")
                conn.execute(
                    "INSERT OR REPLACE INTO att_absences (employee_id, day, kind, updated_by, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (emp_id, day.isoformat(), kind, username, now),
                )
                n += 1
            conn.execute(
                "INSERT INTO att_audit (at_utc, username, action, details) VALUES (?, ?, ?, ?)",
                (now, username or "?", "hr-import", f"{note}: {n}"),
            )
        return n

    # ------------------------------------------------------------------ vacation periods (for the API)
    def vacation_periods(self) -> list[tuple[int, date, date, int]]:
        """Every vacation as (employee_id, first_day, last_day, marked_days): consecutive marked
        days are merged, and so are two stretches separated only by a weekend (a vacation marked
        Mon-Fri and again the next Mon-Fri is one vacation); the moved days of the office are taken into account."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT a.employee_id, a.day, e.office FROM att_absences a JOIN att_employees e ON e.id = a.employee_id "
                "WHERE a.kind IN ('vacation', 'pv', 'pvw', 'sl', 'ul') AND e.hr_only = 0 ORDER BY a.employee_id, a.day"
            ).fetchall()
        out: list[tuple[int, date, date, int]] = []
        cur_emp, first, last, count = None, None, None, 0

        moves = self.get_day_moves(date.min, date.max)

        def only_weekend_between(office: str, a: date, b: date) -> bool:
            d = a + timedelta(days=1)
            while d < b:
                if moves.workday(office, d):
                    return False
                d += timedelta(days=1)
            return True

        for r in rows:
            emp, day = r["employee_id"], date.fromisoformat(r["day"])
            if emp == cur_emp and (day - last).days >= 1 and only_weekend_between(r["office"], last, day):
                last, count = day, count + 1
                continue
            if cur_emp is not None:
                out.append((cur_emp, first, last, count))
            cur_emp, first, last, count = emp, day, day, 1
        if cur_emp is not None:
            out.append((cur_emp, first, last, count))
        return out


# ---------------------------------------------------------------------- login -> person hints
_TR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z",
    "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
    "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh",
    "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}
# Letters people commonly use as the login's first letter for a given Cyrillic initial.
_INITIAL_VARIANTS = {
    "е": "ey", "ё": "ey", "ю": "yj", "я": "yj", "х": "khx", "ц": "tc", "ч": "c", "ш": "s",
    "щ": "s", "ж": "zj", "й": "yj", "и": "iy", "ы": "y", "э": "e",
}


def transliterate(text: str) -> str:
    return "".join(_TR.get(ch, ch) for ch in (text or "").lower())


def _initial_letters(first_name: str) -> set[str]:
    if not first_name:
        return set()
    ch = first_name[0].lower()
    letters = {transliterate(ch)[:1]}
    letters.update(_INITIAL_VARIANTS.get(ch, ""))
    return {c for c in letters if c}


def suggest_employee(user: str, employees: Iterable[Employee], min_score: float = 0.8) -> Optional[tuple[Employee, float]]:
    """Best guess which person a login like "kkarimov" belongs to, assuming the usual
    <first-name initial><surname> convention, in either name order ("Каримов Камран" or
    "Павел Кузьмин"). Only a HINT shown to the assistant, who confirms it — never applied
    automatically."""
    login = re.sub(r"[^a-z0-9]", "", _norm(user))
    if len(login) < 3:
        return None
    best: Optional[tuple[Employee, float]] = None
    for emp in employees:
        parts = emp.full_name.split()
        if len(parts) < 2:
            continue
        for surname, first in ((parts[0], parts[1]), (parts[1], parts[0])):
            if login[0] not in _initial_letters(first):
                continue
            score = difflib.SequenceMatcher(None, transliterate(surname), login[1:]).ratio()
            if score >= min_score and (best is None or score > best[1]):
                best = (emp, score)
    return best

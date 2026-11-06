"""Опросы сотрудников.

Анкета — статическая HTML-страница на портале (office.whitesquarepartners.com); ответы она сама отправляет на этот сервер,
на порт 8181 (программа officepresence-self): POST /survey/api/submit/<id>. Здесь они хранятся в базе OfficePresence,
а смотреть их может только администратор — страница «Опросы» дашборда (/surveys, порт 8080) и выгрузка в CSV.

Ответ анонимный: имя и адрес респондента не сохраняются. Повторная отправка безопасна: ответ определяется своим id
(его выдаёт страница), второй раз с тем же id он не сохраняется. Вопросы описаны в server/survey_defs/*.json
(этот же файл «вшит» в страницу анкеты).

config.json:  "surveys": {"allowed_origins": ["https://office.whitesquarepartners.com"], "rate_limit_per_hour": 30}
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import statistics
import ipaddress
import re
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DEFS_DIR = Path(__file__).resolve().parent / "survey_defs"


def load_defs(directory: Path | str = DEFS_DIR) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for p in sorted(Path(directory).glob("*.json")):
        s = json.loads(p.read_text(encoding="utf-8"))
        out[str(s["id"])] = s
    return out


class SurveyStore:
    def __init__(self, db_path: str):
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sv_answers (
                    id          TEXT PRIMARY KEY,           -- the id the form gave the answer: makes re-delivery harmless
                    survey      TEXT NOT NULL,
                    at_utc      TEXT NOT NULL,
                    answers     TEXT NOT NULL,              -- JSON {"q1": 7, ...}
                    comments    TEXT NOT NULL DEFAULT '{}', -- JSON {"q1": "text"}
                    general     TEXT NOT NULL DEFAULT '',
                    seq         INTEGER NOT NULL DEFAULT 0, -- the number on the form server
                    received_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_sv_answers_survey ON sv_answers (survey, at_utc);
                """
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    # -- answers
    def add(self, records: list[dict]) -> int:
        """Store the records; the ones already here (same id) are skipped. Returns how many were new."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        new = 0
        with self._connect() as conn:
            for r in records:
                rid = str(r.get("id") or "")
                if not rid or not isinstance(r.get("answers"), dict) or not r.get("survey"):
                    continue                                  # not an answer of ours: never invent one
                cur = conn.execute(
                    "INSERT OR IGNORE INTO sv_answers (id, survey, at_utc, answers, comments, general, seq, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        rid[:64],
                        str(r["survey"])[:60],
                        str(r.get("at") or now),
                        json.dumps(r["answers"], ensure_ascii=False),
                        json.dumps(r.get("comments") or {}, ensure_ascii=False),
                        str(r.get("general") or "")[:4000],
                        int(r.get("seq") or 0),
                        now,
                    ),
                )
                new += cur.rowcount
        return new

    def answers(self, survey: str) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM sv_answers WHERE survey = ? ORDER BY at_utc, id", (survey,)).fetchall()
        return [
            {"id": r["id"], "at": r["at_utc"], "answers": json.loads(r["answers"]), "comments": json.loads(r["comments"]), "general": r["general"]}
            for r in rows
        ]

    def counts(self) -> dict[str, int]:
        with self._connect() as conn:
            return {r["survey"]: r["n"] for r in conn.execute("SELECT survey, COUNT(*) AS n FROM sv_answers GROUP BY survey")}


# ---------------------------------------------------------------------- results
def summarize(defn: dict, rows: list[dict], tz: ZoneInfo) -> dict:
    def local(iso: str) -> str:
        try:
            return datetime.fromisoformat(iso).astimezone(tz).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            return iso

    qs = []
    for qu in defn["questions"]:
        lo, hi = q_range(defn, qu)
        vals = [r["answers"][qu["id"]] for r in rows if isinstance(r["answers"].get(qu["id"]), int) and lo <= r["answers"][qu["id"]] <= hi]
        dist = [vals.count(v) for v in range(lo, hi + 1)]
        item = {
            "q": qu,
            "kind": qu.get("type", "scale"),
            "n": len(vals),
            "dist": dist,
            "dist_max": max(dist) if dist else 0,
            "comments": [{"at": local(r["at"]), "text": r["comments"][qu["id"]]} for r in reversed(rows) if r["comments"].get(qu["id"])],
        }
        if item["kind"] == "choice":
            item["options"] = [
                {"label": o["label"], "tone": o.get("tone", "m"), "n": c, "pct": round(100 * c / len(vals)) if vals else 0}
                for o, c in zip(qu["options"], dist)
            ]
        else:
            item.update(
                avg=round(sum(vals) / len(vals), 2) if vals else None,
                median=statistics.median(vals) if vals else None,
                low_share=round(100 * sum(1 for v in vals if v <= 4) / len(vals)) if vals else None,
                high_share=round(100 * sum(1 for v in vals if v >= 8) / len(vals)) if vals else None,
                scale=list(range(lo, hi + 1)),
            )
        qs.append(item)
    scales = [x for x in qs if x["kind"] == "scale" and x["avg"] is not None]
    return {
        "count": len(rows),
        "questions": qs,
        "rating": scales[-1]["avg"] if scales else None,       # the overall rating of the IT team: the last scale question
        "general": [{"at": local(r["at"]), "text": r["general"]} for r in reversed(rows) if r["general"]],
        "first": local(rows[0]["at"]) if rows else "",
        "last": local(rows[-1]["at"]) if rows else "",
    }


def csv_text(defn: dict, rows: list[dict], tz: ZoneInfo) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    n = len(defn["questions"])
    w.writerow(["Дата (время офиса)"] + [f"В{i}" for i in range(1, n + 1)] + [f"В{i} комментарий" for i in range(1, n + 1)] + ["Общий комментарий"])
    for r in rows:
        try:
            at = datetime.fromisoformat(r["at"]).astimezone(tz).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            at = r["at"]
        one = lambda s: str(s).replace("\r", " ").replace("\n", " ")
        def shown(q):
            v = r["answers"].get(q["id"], "")
            if q.get("type") == "choice" and isinstance(v, int) and 1 <= v <= len(q["options"]):
                return q["options"][v - 1]["label"]               # the words, not the number: readable in Excel
            return v

        w.writerow([at] + [shown(q) for q in defn["questions"]] + [one(r["comments"].get(q["id"], "")) for q in defn["questions"]] + [one(r["general"])])
    return "﻿" + buf.getvalue()


# ---------------------------------------------------------------------- receiving the answers (port 8181)
MAX_COMMENT = 2000
MAX_BODY = 64 * 1024
_ID = re.compile(r"^[0-9a-fA-F]{32}$|^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def q_range(defn: dict, qu: dict) -> tuple[int, int]:
    """Allowed numbers of an answer: the number of the chosen option (1 = the first one in the list) for a "choice" question,
    the score for a "scale" question."""
    if qu.get("type") == "choice":
        return 1, len(qu["options"])
    return int(defn["min"]), int(defn["max"])


def validate_answer(defn: dict, payload) -> tuple[dict | None, str, str]:
    """-> (record without id/at, error text, id of the question to point at)."""
    if not isinstance(payload, dict):
        return None, "Некорректные данные.", ""
    answers_in, comments_in = payload.get("answers"), payload.get("comments") or {}
    if not isinstance(answers_in, dict) or not isinstance(comments_in, dict):
        return None, "Некорректные данные.", ""
    answers, comments = {}, {}
    for i, qu in enumerate(defn["questions"], 1):
        lo, hi = q_range(defn, qu)
        v = answers_in.get(qu["id"])
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            return None, (f"Выберите ответ на вопрос {i}." if qu.get("type") == "choice" else f"Оцените вопрос {i} по шкале от {lo} до {hi}."), qu["id"]
        answers[qu["id"]] = v
        c = comments_in.get(qu["id"])
        if isinstance(c, str) and c.strip():
            comments[qu["id"]] = c.strip()[:MAX_COMMENT]
    general = payload.get("general")
    return {"answers": answers, "comments": comments, "general": general.strip()[:MAX_COMMENT] if isinstance(general, str) else ""}, "", ""


def register_survey_receiver(app, *, settings, store: "SurveyStore | None" = None) -> None:
    """POST /survey/api/submit/<id> and GET /survey/api/ping on the (internet-facing) self-service program.
    Only a page from `allowed_origins` may post; the endpoint cannot read anything, it only adds an answer."""
    from flask import jsonify, request

    cfg = getattr(settings, "surveys", None) or {}
    if not cfg.get("enabled", True):
        return
    store = store or SurveyStore(settings.database_path)
    defs = load_defs()
    origins = set(cfg.get("allowed_origins") or [])
    limit = int(cfg.get("rate_limit_per_hour", 30))
    proxies = [ipaddress.ip_network(p, strict=False) for p in cfg.get("trusted_proxies") or []]
    hits: dict[str, deque] = defaultdict(deque)

    def client_ip() -> str:
        ip = request.remote_addr or "?"
        if proxies:
            try:
                if any(ipaddress.ip_address(ip) in n for n in proxies):
                    xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
                    if xff:
                        return xff                                  # only a proxy we trust may tell us the address
            except ValueError:
                pass
        return ip

    def cors(resp):
        origin = (request.headers.get("Origin") or "").strip().rstrip("/").lower()
        if origin and origin in origins:
            resp.headers["Access-Control-Allow-Origin"] = request.headers["Origin"].strip().rstrip("/")
            resp.headers["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
            resp.headers["Access-Control-Max-Age"] = "600"
        resp.headers["Vary"] = "Origin"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def origin_ok() -> bool:
        origin = (request.headers.get("Origin") or "").strip().rstrip("/").lower()
        return not origin or origin in origins               # a browser always sends Origin on a cross-site post

    @app.route("/survey/api/submit/<survey_id>", methods=["POST", "OPTIONS"])
    def survey_submit(survey_id):
        if not origin_ok():
            return cors(jsonify(ok=False, error="Эта страница не имеет права отправлять ответы.")), 403
        if request.method == "OPTIONS":
            return cors(app.response_class(status=204))
        defn = defs.get(survey_id)
        if defn is None:
            return cors(jsonify(ok=False, error="Опрос не найден.")), 404
        if (request.content_length or 0) > MAX_BODY:
            return cors(jsonify(ok=False, error="Слишком большой ответ.")), 413
        ip, now = client_ip(), time.time()
        q = hits[ip]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= limit:
            return cors(jsonify(ok=False, error="Слишком много отправок с вашего адреса. Попробуйте позже.")), 429
        payload = request.get_json(silent=True, force=True)     # text/plain is accepted too: it needs no CORS preflight
        if isinstance(payload, dict) and str(payload.get("website") or "").strip():
            return cors(jsonify(ok=True))                       # the hidden field: only robots fill it in
        rec, error, qid = validate_answer(defn, payload)
        if rec is None:
            return cors(jsonify(ok=False, error=error, question=qid)), 400
        cid = str(payload.get("client_id") or "")
        rec["id"] = cid.replace("-", "").lower() if _ID.match(cid) else uuid.uuid4().hex
        rec["survey"] = survey_id
        rec["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        q.append(now)
        new = store.add([rec])
        return cors(jsonify(ok=True, duplicate=not new))

    @app.get("/survey/api/ping")
    def survey_ping():
        return cors(jsonify(ok=True, surveys=sorted(defs)))


# ---------------------------------------------------------------------- admin page (dashboard, port 8080)
def register_survey_routes(app, *, settings, admin_required) -> SurveyStore:
    from flask import Response, abort, render_template, request, url_for

    store = SurveyStore(settings.database_path)
    defs = load_defs()
    tz = ZoneInfo(settings.timezone)

    def current():
        sid = request.args.get("survey") or next(iter(defs), "")
        return sid, (defs.get(sid) or abort(404))

    @app.get("/surveys")
    @admin_required
    def surveys_page():
        sid, defn = current()
        r = summarize(defn, store.answers(sid), tz)
        resp = Response(render_template("surveys.html", defs=defs, sid=sid, s=defn, r=r, counts=store.counts()))
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/surveys/results.csv")
    @admin_required
    def surveys_csv():
        sid, defn = current()
        return Response(
            csv_text(defn, store.answers(sid), tz),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{sid}.csv"'},
        )

    return store

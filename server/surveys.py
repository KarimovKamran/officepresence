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
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DEFS_DIR = Path(__file__).resolve().parent / "survey_defs"


QTYPES = ("scale", "choice", "multi", "matrix", "text")


def flatten(defn: dict) -> dict:
    """Adds defn["questions"]: all the questions in the order of the form, each with its number ("num") and section ("section")."""
    qs = []
    for si, sec in enumerate(defn["sections"], 1):
        for qu in sec["questions"]:
            if qu.get("people"):
                qu["options"] = defn.get("people") or []        # a vote for a colleague: the options are the shared list of the people
            qu["num"], qu["section"] = len(qs) + 1, si
            qs.append(qu)
    defn["questions"] = qs
    return defn


def opts(qu: dict) -> list[tuple[int, dict]]:
    """The options of a choice/multi question as [(stored number, option)]. The stored number is the position (1, 2, ...) unless the
    option has its own "id": then an option can be added or moved later without changing the meaning of the answers already stored."""
    return [(o.get("id", i), o) for i, o in enumerate(qu["options"], 1)]


def check_def(defn: dict) -> None:
    """The questionnaire file is ours, but a typo in it must fail at the start, not in front of an employee."""
    seen = set()
    for qu in defn["questions"]:
        assert qu["id"] not in seen, f"повтор вопроса {qu['id']}"
        seen.add(qu["id"])
        assert qu.get("type") in QTYPES, f"{qu['id']}: неизвестный тип"
        if qu["type"] in ("choice", "multi"):
            assert qu.get("options"), f"{qu['id']}: нет вариантов"
            ids = [i for i, _ in opts(qu)]
            assert all(isinstance(i, int) and not isinstance(i, bool) and i >= 1 for i in ids) and len(set(ids)) == len(ids), f"{qu['id']}: id вариантов должны быть уникальными целыми"
        if qu["type"] == "matrix":
            assert qu.get("rows") and qu.get("columns"), f"{qu['id']}: нет строк или столбцов"
            assert len({r["id"] for r in qu["rows"]}) == len(qu["rows"]), f"{qu['id']}: повтор строки"
        if qu.get("pair"):
            assert qu["type"] == "multi", f"{qu['id']}: пара — только у multi"
        if qu["type"] == "scale":
            assert len(qu.get("labels") or []) >= 2, f"{qu['id']}: нет подписей шкалы"


def load_defs(directory: Path | str = DEFS_DIR) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for p in sorted(Path(directory).glob("*.json")):
        s = json.loads(p.read_text(encoding="utf-8"))
        if "sections" not in s:
            continue                                  # a file of the old format (it-2026.json of v5.26): not shown, not accepted
        s = flatten(s)
        check_def(s)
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
def _local(iso: str, tz: ZoneInfo) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone(tz).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return iso


def _pct(n: int, total: int) -> int:
    return round(100 * n / total) if total else 0


def _tone(i: int, n: int) -> str:
    """Colour of the i-th of n ordered options: the low end red, the middle amber, the high end green."""
    pos = i / (n - 1) if n > 1 else 0.5
    return "b" if pos < 0.4 else ("m" if pos < 0.6 else "g")


def summarize(defn: dict, rows: list[dict], tz: ZoneInfo) -> dict:
    sections = []
    items: dict[str, dict] = {}
    for si, sec in enumerate(defn["sections"], 1):
        sec_items = []
        for qu in sec["questions"]:
            qid, kind = qu["id"], qu["type"]
            item = {"q": qu, "num": qu["num"], "kind": kind, "n": 0}
            texts = []                                    # free text: the answer itself (kind "text") or the follow-up
            for r in reversed(rows):
                t = r["comments"].get(qid)
                if t:
                    texts.append({"at": _local(r["at"], tz), "text": t})
            item["texts"] = texts
            if kind == "scale":
                lo, hi = 1, len(qu["labels"])
                vals = [r["answers"][qid] for r in rows if isinstance(r["answers"].get(qid), int) and lo <= r["answers"][qid] <= hi]
                item["n"] = len(vals)
                item["bars"] = [
                    {"label": f"{v} — {qu['labels'][v - 1]}", "tone": _tone(v - lo, hi - lo + 1), "n": vals.count(v), "pct": _pct(vals.count(v), len(vals))}
                    for v in range(lo, hi + 1)
                ]
                item["avg"] = round(sum(vals) / len(vals), 2) if vals else None
                item["median"] = statistics.median(vals) if vals else None
                item["max"] = hi
                item["low_share"] = _pct(sum(1 for v in vals if v <= lo + 1), len(vals))
                item["high_share"] = _pct(sum(1 for v in vals if v >= hi - 1), len(vals))
            elif kind == "choice":
                known = {i for i, _ in opts(qu)}
                vals = [r["answers"][qid] for r in rows if isinstance(r["answers"].get(qid), int) and r["answers"][qid] in known]
                item["n"] = len(vals)
                item["bars"] = [{"label": o["label"], "tone": "n", "n": vals.count(i), "pct": _pct(vals.count(i), len(vals))} for i, o in opts(qu)]
                if qu.get("people"):
                    item["bars"] = _ranking(item["bars"])
            elif kind == "multi" and qu.get("pair"):
                byid = dict(opts(qu))
                pairs = [tuple(sorted(r["answers"][qid])) for r in rows if isinstance(r["answers"].get(qid), list)
                         and len(set(r["answers"][qid])) == 2 and all(v in byid for v in r["answers"][qid])]
                item["n"] = len(pairs)
                cnt = Counter(pairs)
                item["bars"] = _ranking([{"label": " + ".join(sorted(byid[v]["label"] for v in p)), "tone": "n", "n": c, "pct": _pct(c, len(pairs))}
                                         for p, c in cnt.items()])
            elif kind == "multi":
                known = {i for i, _ in opts(qu)}
                given = [
                    {v for v in r["answers"][qid] if isinstance(v, int) and v in known}
                    for r in rows if isinstance(r["answers"].get(qid), list)
                ]
                given = [g for g in given if g]
                item["n"] = len(given)
                item["bars"] = [{"label": o["label"], "tone": "n", "n": sum(1 for g in given if i in g), "pct": _pct(sum(1 for g in given if i in g), len(given))} for i, o in opts(qu)]
                others = []
                for r in reversed(rows):
                    t = r["comments"].get(qid + "_other")
                    if t:
                        others.append({"at": _local(r["at"], tz), "text": t})
                item["others"] = others
            elif kind == "matrix":
                cols = qu["columns"]
                hot = int(qu.get("hot_cols") or 0)
                answered = [r["answers"][qid] for r in rows if isinstance(r["answers"].get(qid), dict)]
                item["n"] = sum(1 for a in answered if any(isinstance(v, int) for v in a.values()))
                item["cols"] = [{"label": c, "hot": i < hot} for i, c in enumerate(cols)]
                mrows = []
                for row in qu["rows"]:
                    vs = [a[row["id"]] for a in answered if isinstance(a.get(row["id"]), int) and 1 <= a[row["id"]] <= len(cols)]
                    cells = [{"n": vs.count(i), "pct": _pct(vs.count(i), len(vs)), "hot": i <= hot} for i in range(1, len(cols) + 1)]
                    mrows.append({"label": row["label"], "n": len(vs), "cells": cells, "hot_pct": _pct(sum(1 for v in vs if v <= hot), len(vs)) if hot else None})
                item["rows"] = mrows
                item["has_hot"] = bool(hot)
            else:                                                 # text
                item["n"] = len(texts)
            sec_items.append(item)
            items[qid] = item
        sections.append({"title": sec["title"], "intro": sec.get("intro", ""), "n": si, "qs": sec_items})
    winners = []                                          # a vote for colleagues: who leads in each nomination (a tie shows them all)
    for it in items.values():
        if it["q"].get("people"):
            top = it["bars"][0]["n"] if it.get("bars") else 0
            winners.append({"num": it["num"], "label": it["q"].get("short", it["q"]["text"]), "n": it["n"], "votes": top,
                            "names": [b["label"] for b in it.get("bars", []) if top and b["n"] == top]})
    kpis = [
        {"num": it["num"], "label": it["q"].get("short", it["q"]["text"]), "avg": it["avg"], "max": it["max"], "n": it["n"]}
        for it in items.values() if it["kind"] == "scale"
    ]
    return {"count": len(rows), "sections": sections, "kpis": kpis, "winners": winners,
            "first": _local(rows[0]["at"], tz) if rows else "", "last": _local(rows[-1]["at"], tz) if rows else ""}


def _ranking(bars: list[dict]) -> list[dict]:
    """A vote for colleagues: only the ones who got votes, the most votes first (then by name); the leaders in gold."""
    bars = sorted((b for b in bars if b["n"]), key=lambda b: (-b["n"], b["label"]))
    for b in bars:
        b["tone"] = "g" if b["n"] == bars[0]["n"] else "n"
    return bars


def _safe(s) -> str:
    """One line, and not a formula for Excel."""
    s = str(s).replace("\r", " ").replace("\n", " ")
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


def columns(defn: dict) -> list[tuple[str, object]]:
    """The table of the answers, one row per answer: [(header, function(row) -> cell)]. The words of the chosen options,
    not their numbers; a matrix gives a column per row; a follow-up has a column of its own. Used by the CSV and the Excel file."""
    cols: list[tuple[str, object]] = []                          # (header, function(row) -> cell)
    for qu in defn["questions"]:
        qid, head = qu["id"], f"В{qu['num']}. {qu.get('short', '')}".strip()
        kind = qu["type"]
        if kind == "scale":
            def f(r, qid=qid, qu=qu):
                v = r["answers"].get(qid)
                return f"{v} — {qu['labels'][v - 1]}" if isinstance(v, int) and 1 <= v <= len(qu["labels"]) else ""
            cols.append((head, f))
        elif kind == "choice":
            def f(r, qid=qid, qu=qu):
                v = r["answers"].get(qid)
                return dict(opts(qu))[v]["label"] if isinstance(v, int) and v in dict(opts(qu)) else ""
            cols.append((head, f))
        elif kind == "multi":
            def f(r, qid=qid, qu=qu):
                v = r["answers"].get(qid)
                if not isinstance(v, list):
                    return ""
                out = []
                byid = dict(opts(qu))
                for i in sorted(x for x in v if isinstance(x, int)):
                    if i in byid:
                        o = byid[i]
                        t = r["comments"].get(qid + "_other") if o.get("other") else ""
                        out.append(o["label"] + (f": {t}" if t else ""))
                return (" + " if qu.get("pair") else "; ").join(out)
            cols.append((head, f))
        elif kind == "matrix":
            for row in qu["rows"]:
                def f(r, qid=qid, qu=qu, rid=row["id"]):
                    a = r["answers"].get(qid)
                    v = a.get(rid) if isinstance(a, dict) else None
                    return qu["columns"][v - 1] if isinstance(v, int) and 1 <= v <= len(qu["columns"]) else ""
                cols.append((f"{head}: {row['label']}", f))
        else:
            cols.append((head, lambda r, qid=qid: r["comments"].get(qid, "")))
        if qu.get("followup"):
            cols.append((f"В{qu['num']}. уточнение", lambda r, qid=qid: r["comments"].get(qid, "")))
    return cols


def csv_text(defn: dict, rows: list[dict], tz: ZoneInfo) -> str:
    cols = columns(defn)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Дата (время офиса)"] + [h for h, _ in cols])
    for r in rows:
        w.writerow([_local(r["at"], tz)] + [_safe(f(r)) for _, f in cols])
    return "\ufeff" + buf.getvalue()


# ---------------------------------------------------------------------- receiving the answers (port 8181)
MAX_COMMENT = 2000
MAX_OTHER = 300
MAX_BODY = 64 * 1024
_ID = re.compile(r"^[0-9a-fA-F]{32}$|^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _text(v, limit: int) -> str:
    return v.strip()[:limit] if isinstance(v, str) else ""


def validate_answer(defn: dict, payload) -> tuple[dict | None, str, str]:
    """-> (record without id/at, error text, id of the question to point at).
    What is stored in "answers": scale/choice - the number (1 = the first option); multi - a list of such numbers;
    matrix - {row id: column number}; text questions have no entry there. Free text goes to "comments":
    qid - the text answer or the follow-up, qid + "_other" - the text of the option "other"."""
    if not isinstance(payload, dict):
        return None, "Некорректные данные.", ""
    answers_in, comments_in = payload.get("answers"), payload.get("comments") or {}
    if not isinstance(answers_in, dict) or not isinstance(comments_in, dict):
        return None, "Некорректные данные.", ""
    answers, comments = {}, {}
    for qu in defn["questions"]:
        qid, kind, n = qu["id"], qu["type"], qu["num"]
        v = answers_in.get(qid)
        bad = f"Некорректный ответ на вопрос {n}."
        if kind in ("scale", "choice"):
            valid = set(range(1, len(qu["labels"]) + 1)) if kind == "scale" else {i for i, _ in opts(qu)}
            top = len(qu["labels"]) if kind == "scale" else len(qu["options"])
            if v is None:
                if qu.get("required"):
                    return None, (f"Оцените вопрос {n} по шкале от 1 до {top}." if kind == "scale" else f"Выберите ответ на вопрос {n}."), qid
            elif not _int(v) or v not in valid:
                return None, bad, qid
            else:
                answers[qid] = v
        elif kind == "multi":
            if v is None or v == []:
                if qu.get("required"):
                    return None, f"Выберите ответ на вопрос {n}.", qid
            else:
                byid = dict(opts(qu))
                if not isinstance(v, list) or not all(_int(i) and i in byid for i in v) or len(set(v)) != len(v):
                    return None, bad, qid
                if qu.get("pair") and len(v) != 2:
                    return None, f"В вопросе {n} выберите двух разных людей.", qid
                if len(v) > 1 and any(byid[i].get("exclusive") for i in v):
                    return None, f"В вопросе {n} нельзя выбрать этот вариант вместе с другими.", qid
                answers[qid] = sorted(v)
                if any(byid[i].get("other") for i in v):
                    t = _text(comments_in.get(qid + "_other"), MAX_OTHER)
                    if t:
                        comments[qid + "_other"] = t
        elif kind == "matrix":
            if v is None or v == {}:
                if qu.get("required"):
                    return None, f"Ответьте на вопрос {n}.", qid
            else:
                ids = {r["id"] for r in qu["rows"]}
                if not isinstance(v, dict) or not set(v) <= ids or not all(_int(c) and 1 <= c <= len(qu["columns"]) for c in v.values()):
                    return None, bad, qid
                answers[qid] = {k: v[k] for k in v}
        # the free text: an answer of a "text" question, or the follow-up of another one
        t = _text(comments_in.get(qid), min(MAX_COMMENT, int(qu.get("maxlen") or MAX_COMMENT)))      # a short line (the name) has its own limit "maxlen"
        fu = qu.get("followup")
        if t and (kind == "text" or fu):
            if kind != "text" and fu.get("when") and answers.get(qid) not in fu["when"]:
                t = ""                                            # the follow-up is for the other answer: drop what a robot sent
            if t:
                comments[qid] = t
    if len(answers) + len(comments) < int(defn.get("min_answers") or 0):
        return None, "Выберите хотя бы одну номинацию." if any(qu.get("people") for qu in defn["questions"]) else "Ответьте хотя бы на один вопрос.", ""
    return {"answers": answers, "comments": comments, "general": ""}, "", ""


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

    @app.get("/surveys/results.xlsx")
    @admin_required
    def surveys_xlsx():
        from server.surveys_xlsx import build
        sid, defn = current()
        return Response(
            build(defn, store.answers(sid), tz),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{sid}.xlsx"', "Cache-Control": "no-store"},
        )

    return store

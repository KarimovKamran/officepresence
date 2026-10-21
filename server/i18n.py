"""Двуязычный интерфейс (русский / English).

Ключ перевода — сам русский текст (нормализованные пробелы); подстановки — через {имя} и kwargs. `t()` возвращает
русский текст как есть или его английский вариант из `i18n_en.EN`; нет перевода — показывается
русский (и фраза попадает в MISSING, по нему тесты ловят непереведённое).

Язык выбирается переключателем RU/EN в шапке (`/lang/<код>`), хранится в cookie `lang`.
Excel-отчёты и API не переводятся.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from flask import g, has_request_context, make_response, redirect, request

from server.i18n_en import EN

SUPPORTED = ("ru", "en")
DEFAULT = "ru"
COOKIE = "lang"
MISSING: set[str] = set()   # русские фразы, у которых нет английского перевода (для тестов)
_CYR = re.compile(r"[А-Яа-яЁё]")


def _norm(text: str) -> str:
    return " ".join(str(text).split())


def current_lang() -> str:
    if not has_request_context():
        return DEFAULT
    lang = getattr(g, "_lang", None)
    if lang is None:
        lang = request.cookies.get(COOKIE, "")
        lang = lang if lang in SUPPORTED else DEFAULT
        g._lang = lang
    return lang


def t(text: str, **kw) -> str:
    key = _norm(text)
    out = key
    if current_lang() == "en" and _CYR.search(key):
        tr = EN.get(key)
        if tr is None:
            MISSING.add(key)
        else:
            out = tr
    if kw:
        out = out.format(**kw)
    return out


def js_catalog() -> dict[str, str]:
    """Что отдать скрипту страницы: весь словарь ru->en при английском интерфейсе, иначе пусто."""
    return EN if current_lang() == "en" else {}


def _safe_next(value: str) -> str:
    parts = urlsplit(value or "")
    path = parts.path or "/"
    if parts.scheme or parts.netloc or not path.startswith("/") or path.startswith("//") or "\\" in value:
        return "/"
    return path + (("?" + parts.query) if parts.query else "")


def register_i18n(app) -> None:
    app.jinja_env.globals["_"] = t
    app.jinja_env.globals["lang"] = current_lang
    app.jinja_env.globals["js_catalog"] = js_catalog

    @app.after_request
    def _vary_cookie(resp):
        # the response text depends on the "lang" cookie: keep proxies/browsers from mixing languages
        if request.endpoint != "static":
            resp.vary.add("Cookie")
        return resp

    @app.get("/lang/<code>")
    def set_language(code: str):
        if code not in SUPPORTED:
            code = DEFAULT
        resp = make_response(redirect(_safe_next(request.args.get("next", "/"))))
        resp.set_cookie(COOKIE, code, max_age=365 * 24 * 3600, samesite="Lax", secure=request.is_secure, path="/")
        return resp

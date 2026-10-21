"""
Small setup helper: generates password hashes for the web app's accounts in config.json.

The web app never stores a password itself — only a salted hash — so this is the one place
the plaintext password is typed in.

Usage:
    python -m server.hash_password                       # the admin: value for "admin_password_hash"
    python -m server.hash_password --setup-assistants    # the 4 assistant accounts in one go (see below)
    python -m server.hash_password --user anna           # one extra assistant (all offices)
    python -m server.hash_password --user anna --offices Москва
    python -m server.hash_password --user boss --role admin
    python -m server.hash_password --api-token portal    # token for the read-only status API
    python -m server.hash_password --api-token portal --offices Москва --statuses vacation trip remote

--setup-assistants asks for four passwords and prints the whole "users" list: one assistant
per office from config.json's office_groups (limited to that office: only its people,
calendar, holidays and report block) plus one assistant for all offices at once.
"""
from __future__ import annotations

import argparse
import getpass
import json
import re
import secrets

from werkzeug.security import generate_password_hash

_KNOWN_SLUGS = {"Москва": "msk", "Дубай": "dxb", "Гонконг": "hk"}


def _ask_password(label: str) -> str:
    while True:
        password = getpass.getpass(f"{label}: ")
        confirm = getpass.getpass("Повторите пароль: ")
        if password != confirm:
            print("Пароли не совпадают, попробуйте ещё раз.")
        elif not password:
            print("Пароль не может быть пустым.")
        else:
            return password


def _office_names() -> list[str]:
    try:
        from server.settings import DEFAULT_CONFIG_PATH, load_settings

        names = list(load_settings(DEFAULT_CONFIG_PATH).office_groups.keys())
        if names:
            return names
    except Exception:
        pass
    return list(_KNOWN_SLUGS)


def _slug(office: str) -> str:
    if office in _KNOWN_SLUGS:
        return _KNOWN_SLUGS[office]
    from server.attendance_db import transliterate

    return re.sub(r"[^a-z0-9]+", "", transliterate(office)) or "office"


def _setup_assistants() -> None:
    offices = _office_names()
    print(f"Офисы из config.json: {', '.join(offices)}")
    print("Будут созданы учётки ассистентов:")
    plan = [(f"assistant_{_slug(o)}", [o], f"только офис «{o}»") for o in offices]
    plan.append(("assistant_all", None, "все офисы сразу"))
    for username, _offices, desc in plan:
        print(f"  {username}: {desc}")
    print()
    users = []
    for username, scope, desc in plan:
        password = _ask_password(f"Пароль для {username} ({desc})")
        entry = {"username": username, "password_hash": generate_password_hash(password), "role": "assistant"}
        if scope is not None:
            entry["offices"] = scope
        users.append(entry)
        print()
    print("Вставьте этот список как \"users\" в server/config.json:")
    print(json.dumps(users, ensure_ascii=False, indent=2))


def _api_token(name: str, offices, statuses) -> None:
    from server.status_api import API_STATUSES, token_sha256

    if statuses:
        bad = [s for s in statuses if s not in API_STATUSES]
        if bad:
            raise SystemExit(f"Неизвестные статусы {bad}; допустимы: {', '.join(API_STATUSES)}")
    token = secrets.token_urlsafe(32)
    entry = {"name": name, "token_sha256": token_sha256(token)}
    if offices:
        entry["offices"] = offices
    if statuses:
        entry["statuses"] = statuses
    print("ТОКЕН (показан один раз, нигде не хранится — передайте его владельцу интеграции):")
    print(f"  {token}")
    print()
    print("Добавьте этот объект в список \"api_tokens\" в server/config.json (в нём только хеш):")
    print(json.dumps(entry, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate password hashes for the OfficePresence web app")
    parser.add_argument("--setup-assistants", action="store_true", help="create one assistant per office plus one for all offices")
    parser.add_argument("--user", help="username of an extra account to add to \"users\" (omit for the legacy admin)")
    parser.add_argument("--role", choices=("assistant", "admin", "hr"), default="assistant", help="role of that account: assistant, admin or hr = HR calendar only (default: assistant)")
    parser.add_argument("--offices", nargs="+", help="limit that assistant to these offices (default: all offices)")
    parser.add_argument("--api-token", metavar="NAME", help="generate a token for the read-only status API (name = who uses it)")
    parser.add_argument("--statuses", nargs="+", help="with --api-token: limit to these statuses (vacation sick trip remote)")
    args = parser.parse_args()

    if args.api_token:
        _api_token(args.api_token, args.offices, args.statuses)
        return

    if args.setup_assistants:
        _setup_assistants()
        return

    label = f"Пароль для «{args.user}»" if args.user else "Пароль администратора для веб-дашборда"
    password_hash = generate_password_hash(_ask_password(label))
    print()
    if args.user:
        entry = {"username": args.user, "password_hash": password_hash, "role": args.role}
        if args.offices and args.role == "assistant":
            entry["offices"] = args.offices
        print("Добавьте этот объект в список \"users\" в server/config.json:")
        print(json.dumps(entry, ensure_ascii=False, indent=2))
    else:
        print("Вставьте это значение в server/config.json как \"admin_password_hash\":")
        print(password_hash)


if __name__ == "__main__":
    main()

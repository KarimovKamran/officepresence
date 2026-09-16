"""
Small setup helper: generates the value to put in config.json's admin_password_hash.

The dashboard never stores the admin password itself — only a salted hash — so this
is the one place the plaintext password is typed in.

Usage:
    python -m server.hash_password
"""
from __future__ import annotations

import getpass

from werkzeug.security import generate_password_hash


def main() -> None:
    password = getpass.getpass("Пароль администратора для веб-дашборда: ")
    confirm = getpass.getpass("Повторите пароль: ")
    if password != confirm:
        print("Пароли не совпадают.")
        raise SystemExit(1)
    if not password:
        print("Пароль не может быть пустым.")
        raise SystemExit(1)

    print()
    print("Вставьте это значение в server/config.json как \"admin_password_hash\":")
    print(generate_password_hash(password))


if __name__ == "__main__":
    main()

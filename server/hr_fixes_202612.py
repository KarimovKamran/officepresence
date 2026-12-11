"""
HR's corrections of 09.12.2026 to the vacation counters (one-off). Dry run by default; --apply writes (backup first).

    python -m server.hr_fixes_202612            # shows every change and the counters before -> after
    python -m server.hr_fixes_202612 --apply

What it does (HR's letter):
* Айрапетов: «Работает с» 04.11.2025 (in the sheet the year was 2026, but he took vacation all 2026), balance 1.
* Калашьян: balance 1.   Голубева: balance 12.   Билялов: balance 3.
* Киреева: 28 days a year (extra 0), balance 12.
* Голубева: hired 20.07.2026 (days accrue from it), carry 0.
* Барковой (hired 16.11.2026), Телякова -> «Телякавова Адиля» (hired 24.11.2026): by the rule, carry 0.
* Гонконг: the 2026 norm is 21 for everybody (the rule itself is in server/vacation.py), so the +1 extra days taken from
  the "Контракт" column are reset to 0; Evelina Kail: her own norm 21 (also in 2027, when the office norm is 20);
  Esther Lee: her own norm 7 days a year, vacation counted from her contract of 09.11.2026 (earlier V marks are kept as a
  picture only, not deducted).
* Салихова, Хабибуллина, Подлесная, Зеленкова (HR did not find them in the list): found by surname among ALL employees,
  made active again and "only in the calendars" (no_attendance: not in the attendance reports).
"Balance" = the HR calendar's «Баланс» on 31.12.2026: carry + days of the year - V of the year. It is reached by setting
"Перенос" (carry) of the card: carry_new = carry + (target - balance now).
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.attendance_db import AttendanceStore  # noqa: E402
from server.vacation import compute_counters, load_rules  # noqa: E402

YEAR = 2026
REF = date(YEAR, 12, 31)
ACTOR = "hr-fixes-202612"
# surname prefix (Russian or Latin) -> changes. start: hire date; extra; norm (own days a year, None = clear); bal: target
# balance on 31.12; rename: new full name.
FIXES = [
    ("Айрапетов", {"start": date(2025, 11, 4), "bal": 1}),
    ("Калашьян", {"bal": 1}),
    ("Голубева", {"start": date(2026, 7, 20), "carry": 0}),
    ("Билялов", {"bal": 3}),
    ("Киреева", {"extra": 0, "bal": 12}),
    ("Барковой|Barkovoi", {"start": date(2026, 11, 16), "carry": 0}),
    ("Телякова|Телякавова", {"rename": "Телякавова Адиля", "start": date(2026, 11, 24), "carry": 0, "extra": 3}),
    ("Esther", {"norm": 7, "extra": 0, "start": date(2026, 11, 9), "vfrom": date(2026, 11, 9)}),
    ("Evelina|Kail", {"norm": 21, "extra": 0}),
]
HK_OFFICE = "Гонконг"
FIND_MISSING = ["Салихова", "Хабибуллина", "Подлесная", "Зеленкова", "Salikhova", "Khabibullina", "Podlesnaya", "Zelenkova"]


def main() -> None:
    ap = argparse.ArgumentParser(description="HR corrections of 09.12.2026")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.json"))
    ap.add_argument("--db")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    settings = None
    if Path(args.config).exists():
        from server.settings import load_settings

        settings = load_settings(args.config)
    db = args.db or (settings.database_path if settings else None)
    if not db:
        raise SystemExit("Укажите --db или --config.")
    rules = getattr(settings, "vacation", None) or load_rules(None)
    store = AttendanceStore(db)
    print(f"База: {db}\nРЕЖИМ: " + ("ЗАПИСЬ" if args.apply else "проверка (ничего не пишется; добавьте --apply)") + "\n")

    def everyone():
        return store.list_employees(include_inactive=True, include_hr_only=True)

    def counters(emps):
        lo, hi = date(YEAR - 1, 1, 1), date(YEAR + 1, 12, 31)
        marks = store.get_absences(lo, hi, raw=True)
        hol: dict[str, set] = {}
        for (office, d) in store.get_holidays(lo, hi):
            hol.setdefault(office, set()).add(d)
        return compute_counters(emps, marks, hol, rules, REF, asof=REF)

    def find(prefix):
        alts = [x.lower() for x in prefix.split("|")]
        return [e for e in everyone() if any(w.lower().startswith(a) for w in e.full_name.split() for a in alts)]

    backup_done = False

    def backup():
        nonlocal backup_done
        if backup_done or not args.apply:
            return
        path = f"{db}.bak-before-hr-fixes-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        src, dst = sqlite3.connect(db), sqlite3.connect(path)
        src.backup(dst)
        dst.close()
        src.close()
        print(f"Бэкап базы: {path}\n")
        backup_done = True

    def show(c):
        return f"положено {c['ent']:g}, взято {c['v']}, баланс {c['bal']:g}"

    # ---- Hong Kong: extra days back to 0 (the 2026 norm 21 is in the rule)
    plan: list[tuple] = []          # (employee, changes, why)
    for e in everyone():
        if e.office == HK_OFFICE and float(e.vac_extra or 0) != 0 and not e.full_name.startswith(("Esther", "Evelina")) and "Kail" not in e.full_name:
            plan.append((e, {"extra": 0}, "Гонконг: норма 2026 года 21 для всех, доп. дни 0"))
    for prefix, ch in FIXES:
        found = find(prefix)
        if len(found) != 1:
            print(f"!! «{prefix}»: найдено {len(found)} — " + ", ".join(f"{x.full_name} (id {x.id})" for x in found) + " — пропущено")
            continue
        plan.append((found[0], dict(ch), "письмо HR"))

    before = counters(everyone())
    print("== Правки карточек")
    for e, ch, why in plan:
        start = ch.get("start", e.start_date)
        extra = ch.get("extra", float(e.vac_extra or 0))
        norm = ch.get("norm", e.vac_norm)
        vfrom = ch.get("vfrom", e.vac_from)
        carry = float(ch.get("carry", e.vac_carry or 0))
        line = [f"{e.full_name} ({e.office}, id {e.id}) [{why}]"]
        if ch.get("rename"):
            line.append(f"имя -> «{ch['rename']}»")
        if start != e.start_date:
            line.append(f"работает с {e.start_date or '—'} -> {start}")
        if extra != float(e.vac_extra or 0):
            line.append(f"доп. дни {float(e.vac_extra or 0):g} -> {extra:g}")
        if norm != e.vac_norm:
            line.append(f"своя норма {e.vac_norm if e.vac_norm is not None else '—'} -> {norm}")
        if vfrom != e.vac_from:
            line.append(f"отпуск считается с {e.vac_from or '—'} -> {vfrom}")
        if carry != float(e.vac_carry or 0):
            line.append(f"перенос {float(e.vac_carry or 0):g} -> {carry:g}")
        if args.apply:
            backup()
            if ch.get("rename"):
                store.update_employee(e.id, full_name=ch["rename"], job_title=e.job_title, dep=e.dep, office=e.office,
                                      default_status=e.default_status, start_date=start, active=e.active)
            store.set_hr_fields(e.id, start_date=start, vac_extra=extra, vac_carry=carry, username=ACTOR, vac_norm=norm,
                               vac_from=vfrom)
        if "bal" in ch:
            # the balance with the new hire date / extra / norm, then the carry that gives the target
            if args.apply:
                e2 = store.get_employee(e.id, include_hr_only=True)
            else:
                from dataclasses import replace

                e2 = replace(e, start_date=start, vac_extra=extra, vac_norm=norm, vac_from=vfrom, vac_carry=carry)
            now_bal = counters([e2])[e.id]["bal"]
            new_carry = round(carry + ch["bal"] - now_bal, 2)
            line.append(f"перенос {carry:g} -> {new_carry:g} (баланс на 31.12 станет {ch['bal']:g})")
            if args.apply:
                store.set_hr_fields(e.id, start_date=start, vac_extra=extra, vac_carry=new_carry, username=ACTOR, vac_norm=norm,
                                   vac_from=vfrom)
        line.append(f"сейчас: {show(before[e.id])}")
        print("  " + "; ".join(line))

    print("\n== Сотрудницы, которых HR не нашла в списке")
    seen = set()
    for prefix in FIND_MISSING:
        for e in find(prefix):
            if e.id in seen:
                continue
            seen.add(e.id)
            state = "АКТИВНА" if e.active else "НЕАКТИВНА (скрыта из списков)"
            print(f"  {e.full_name} (id {e.id}): {e.office}/{e.dep}, {state}" + (", только HR" if e.hr_only else "")
                  + ("" if e.no_attendance else " -> будет: активна, только в календарях (без посещаемости)"))
            if (not e.active or not e.no_attendance) and args.apply:
                backup()
                store.update_employee(e.id, full_name=e.full_name, job_title=e.job_title, dep=e.dep, office=e.office,
                                      default_status=e.default_status, start_date=e.start_date, active=True,
                                      no_attendance=True)
                print("    -> активна, только в календарях (в посещаемости не учитывается)")
    for name in ("Салихова", "Хабибуллина", "Подлесная", "Зеленкова"):
        lat = {"Салихова": "Salikhova", "Хабибуллина": "Khabibullina", "Подлесная": "Podlesnaya", "Зеленкова": "Zelenkova"}[name]
        if not find(name) and not find(lat):
            print(f"  {name}: в базе НЕТ (ни активной, ни скрытой) — нужно завести заново")

    if args.apply:
        after = counters(everyone())
        print("\n== После правок")
        for e, ch, why in plan:
            e2 = store.get_employee(e.id, include_hr_only=True)
            print(f"  {e2.full_name}: {show(after[e.id])}")
        print("\nГотово. Перезапуск не нужен; в браузере Ctrl+F5.")
    else:
        print("\nПроверка завершена, ничего не записано. Для записи: --apply")


if __name__ == "__main__":
    main()

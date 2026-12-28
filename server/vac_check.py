"""
Vacation reconciliation: what the HR calendar counts for every person, by the accrual rules (server/vacation.py),
side by side with HR's own Excel sheet — to check the rules and the data person by person.

    python -m server.vac_check                                     # report for today -> vac_check_<date>.xlsx
    python -m server.vac_check --date 2026-10-31 --hr "Vacation Calendar 2026_рабочий файл HR.xlsx"
    python -m server.vac_check --hr file.xlsx --set-extra --apply  # fill "extra days" of the cards from the
                                                                   # sheet's "Контракт" column (31 -> +3 in Москва)

Columns: office, hire date, months of service on the date, the rule, days a month, carry, earned in the year,
earned up to the date, V up to the date, balance on the date, PV / TD, the rest at the end of the year — and, with --hr,
HR's "Контракт", "Unused leave from last year", "Положено на год", "Days taken", "Days till year end" and the
differences (red when they differ by a day or more). The sheet's people are matched like the import does.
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


def read_hr(path: str) -> list[dict]:
    """HR sheet rows: name, office, and the numeric columns found by their headers."""
    import openpyxl

    from server.hr_import import OFFICE_OF

    ws = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    head = next((r for r in range(1, 40) if str(ws.cell(r, 1).value or "").strip().lower() == "employee"), None)
    if head is None:
        raise SystemExit("В файле HR не найдена строка заголовка с «Employee» в колонке A.")
    want = {"contract": "контракт", "carry": "unused leave days", "ent": "положено дней", "total": "total annual leave",
            "taken": "days taken", "left": "days till year end", "hire": "дата приема", "comment": "комментарий"}
    cols = {}
    for c in range(1, 40):
        h = str(ws.cell(head, c).value or "").strip().lower()
        for k, prefix in want.items():
            if k not in cols and h.startswith(prefix):
                cols[k] = c
    out = []
    r = head + 1
    while ws.cell(r, 1).value:
        loc = str(ws.cell(r, 2).value or "").strip()
        row = {"name": " ".join(str(ws.cell(r, 1).value).split()), "location": loc,
               "office": OFFICE_OF.get(loc.split(" - ")[0].strip().lower(), "")}
        for k, c in cols.items():
            v = ws.cell(r, c).value
            if k == "hire":
                v = v.date() if isinstance(v, datetime) else v if isinstance(v, date) else None
            elif k == "comment":
                v = str(v or "").strip()
            else:
                v = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
            row[k] = v
        out.append(row)
        r += 1
    return out


def match_hr(hr_rows: list[dict], emps) -> dict[int, dict]:
    """employee id -> HR row (same office first, then any office), like server/hr_import.py."""
    from server.hr_import import MATCH_MIN, _score

    res: dict[int, dict] = {}
    used: set[int] = set()
    for same_office in (True, False):
        pairs = []
        for i, h in enumerate(hr_rows):
            if i in used:
                continue
            for e in emps:
                if e.id in res or (same_office and h["office"] and e.office != h["office"]):
                    continue
                s = _score(h["name"], e.full_name)
                if s >= MATCH_MIN:
                    pairs.append((s, i, e))
        for s, i, e in sorted(pairs, key=lambda t: -t[0]):
            if i in used or e.id in res:
                continue
            res[e.id] = hr_rows[i]
            used.add(i)
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description="Vacation reconciliation report (accrual rules vs HR's sheet)")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.json"))
    ap.add_argument("--db", help="database file (overrides database_path from the config)")
    ap.add_argument("--date", help="the date of the balance, YYYY-MM-DD (default: today)")
    ap.add_argument("--hr", help="HR's Excel sheet to compare with (optional)")
    ap.add_argument("--out", help="the report file (default: vac_check_<date>.xlsx in the current folder)")
    ap.add_argument("--set-extra", action="store_true", help="with --hr: extra days of the cards = «Контракт» - office norm")
    ap.add_argument("--apply", action="store_true", help="with --set-extra: actually write (backup first)")
    args = ap.parse_args()

    settings = None
    if Path(args.config).exists():
        from server.settings import load_settings

        settings = load_settings(args.config)
    db = args.db or (settings.database_path if settings else None)
    if not db:
        raise SystemExit("Укажите --db или --config.")
    rules = getattr(settings, "vacation", None) or load_rules(None)
    ref = date.fromisoformat(args.date) if args.date else date.today()
    store = AttendanceStore(db)
    emps = [e for e in store.list_employees(include_hr_only=True)]
    hr_rows = read_hr(args.hr) if args.hr else []
    hr_of = match_hr(hr_rows, emps) if hr_rows else {}

    print("Правила по офисам:")
    for office in sorted({e.office for e in emps}):
        r = rules.for_office(office)
        print(f"  {office or '?'}: начисление {r.accrual}, норма {r.days_per_year:g}, дни {'рабочие' if r.count == 'working' else 'календарные'}"
              + (f", формула {r.formula}" if r.accrual == "formula" else ""))

    # ---- extra days from the "Контракт" column
    if args.set_extra:
        if not hr_rows:
            raise SystemExit("--set-extra нужен файл HR (--hr).")
        changes = []
        for e in emps:
            h = hr_of.get(e.id)
            if not h or h.get("contract") is None:
                continue
            extra = round(h["contract"] - rules.for_office(e.office).days_per_year, 2)
            if float(e.vac_extra or 0) != extra:
                changes.append((e, extra))
        print(f"\nДоп. дни из колонки «Контракт» (контракт − норма офиса): изменений {len(changes)}")
        for e, x in changes:
            print(f"  {e.full_name} ({e.office}): {float(e.vac_extra or 0):g} -> {x:g}")
        if args.apply and changes:
            backup = f"{db}.bak-before-vac-extra-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            src, dst = sqlite3.connect(db), sqlite3.connect(backup)
            src.backup(dst)
            dst.close()
            src.close()
            print(f"  Бэкап базы: {backup}")
            for e, x in changes:
                store.set_hr_fields(e.id, start_date=e.start_date, vac_extra=x, vac_carry=float(e.vac_carry or 0), username="vac-check")
            print(f"  ЗАПИСАНО: {len(changes)}")
            emps = [e for e in store.list_employees(include_hr_only=True)]
        elif changes:
            print("  (проверка: ничего не записано; добавьте --apply)")

    # ---- counters
    lo, hi = date(ref.year - 1, 1, 1), date(ref.year + 1, 12, 31)
    marks = store.get_absences(lo, hi, raw=True)
    hol: dict[str, set] = {}
    for (office, d) in store.get_holidays(lo, hi):
        hol.setdefault(office, set()).add(d)
    wo = store.hr_get_writeoffs(lo, hi)
    moves = store.get_day_moves(lo, hi)
    cnt = compute_counters(emps, marks, hol, rules, ref, asof=ref, writeoffs=wo, moves=moves)          # balance on the date
    cnt_all = compute_counters(emps, marks, hol, rules, ref, writeoffs=wo, moves=moves)                  # the whole year, every planned mark

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = "Сверка"
    ws["A1"] = f"Сверка отпусков на {ref.strftime('%d.%m.%Y')} (календарный год {ref.year})"
    ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = ("Начислено = перенос + дни за отработанные месяцы. Москва: (28 + доп.) / 12 в месяц, остаток от 15 дней — месяц. "
                "Дубай: до 6 мес. 0, в 6 мес. 12, далее 2 в месяц до 24, после года 2,5 в месяц. Гонконг: (20 + доп.) / 12, рабочие дни.")
    head = ["Сотрудник", "Офис", "Отдел", "Работает с", "Стаж на дату, мес.", "Правило", "Дней в месяц", "Доп. дни (карточка)",
            "Перенос", "Начислено за год", "Начислено на дату", "Взято V + списано WO на дату", "Баланс на дату", "PV + TD (весь год)",
            "Взято V + списано WO за год", "Остаток на конец года"]
    if hr_rows:
        head += ["HR: имя в файле", "HR: дата приёма", "HR: контракт", "HR: перенос", "HR: положено на год", "HR: взято",
                 "HR: остаток (Days till year end)", "Разница: положено за год (система − HR)", "Разница: взято V за год",
                 "Разница: дата приёма", "HR: комментарий"]
    hr_row = 4
    for c, t in enumerate(head, start=1):
        cell = ws.cell(hr_row, c, t)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        cell.fill = PatternFill("solid", fgColor="DDEBF7" if c <= 16 else "FCE4D6")
    ws.row_dimensions[hr_row].height = 60
    red = PatternFill("solid", fgColor="FFC7CE")
    rule_name = {"monthly": "помесячно", "uae": "Дубай (6 мес./год)", "formula": "формула (старое)"}
    r = hr_row + 1
    for e in emps:
        c, ca = cnt[e.id], cnt_all[e.id]
        rule = rules.for_office(e.office)
        row = [e.full_name, e.office, e.dep, e.start_date, c.get("months"), rule_name.get(rule.accrual, rule.accrual)
               + (", рабочие дни" if rule.count == "working" else ""), c.get("rate"), float(e.vac_extra or 0), c.get("carry"),
               ca["ent"], c.get("acc"), c["v"] + c["wo"], c.get("bal"), ca["pv"] + ca["td"], ca["v"] + ca["wo"], ca["rest"]]
        h = hr_of.get(e.id)
        if hr_rows:
            if h:
                ent_hr = h.get("total") if h.get("total") is not None else ((h.get("ent") or 0) + (h.get("carry") or 0) if h.get("ent") is not None else None)
                d_ent = round(ca["ent"] - ent_hr, 2) if ent_hr is not None else None
                d_taken = round(ca["v"] - h["taken"], 2) if h.get("taken") is not None else None
                d_hire = "" if h.get("hire") == e.start_date else f"{h.get('hire') or '—'} в файле"
                row += [h["name"], h.get("hire"), h.get("contract"), h.get("carry"), ent_hr, h.get("taken"), h.get("left"),
                        d_ent, d_taken, d_hire, h.get("comment", "")]
            else:
                row += ["нет в файле HR"]
        for k, v in enumerate(row, start=1):
            cell = ws.cell(r, k, v)
            if isinstance(v, date):
                cell.number_format = "DD.MM.YYYY"
        if hr_rows and h:
            for k in (24, 25):
                v = ws.cell(r, k).value
                if isinstance(v, (int, float)) and abs(v) >= 1:
                    ws.cell(r, k).fill = red
            if ws.cell(r, 26).value:
                ws.cell(r, 26).fill = red
        r += 1
    if hr_rows:
        missing = [h for h in hr_rows if h not in hr_of.values()]
        if missing:
            r += 1
            ws.cell(r, 1, "Есть в файле HR, нет в системе (или сотрудник неактивен):").font = Font(bold=True)
            for h in missing:
                r += 1
                ws.cell(r, 1, h["name"])
                ws.cell(r, 2, h["location"])
    widths = [26, 10, 10, 12, 9, 18, 9, 9, 9, 10, 10, 9, 10, 10, 9, 10, 24, 12, 9, 9, 10, 9, 12, 12, 11, 16, 40]
    from openpyxl.utils import get_column_letter as L

    for i, w in enumerate(widths[:len(head)], start=1):
        ws.column_dimensions[L(i)].width = w
    ws.freeze_panes = ws.cell(hr_row + 1, 2)
    ws.auto_filter.ref = f"A{hr_row}:{L(len(head))}{hr_row + len(emps)}"
    out = args.out or f"vac_check_{ref.isoformat()}.xlsx"
    wb.save(out)
    print(f"\nОтчёт: {out}  (сотрудников {len(emps)}" + (f", сопоставлено с файлом HR {len(hr_of)} из {len(hr_rows)}" if hr_rows else "") + ")")


if __name__ == "__main__":
    main()

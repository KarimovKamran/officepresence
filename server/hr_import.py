"""
Loads the HR "Vacation Calendar" Excel sheet into the database (once, or again next year).

    python -m server.hr_import "Vacation Calendar 2026.xlsx"            # dry run: only prints the report
    python -m server.hr_import "Vacation Calendar 2026.xlsx" --apply    # writes

What is read: the codes in the day cells (only cells that contain a code — fills without a code are
ignored), the "Days till year end" column and the bank holidays (B). "Days taken" is not read: the HR
calendar counts it from the V marks (calendar days, weekends inside a vacation included).

Mapping of the codes (the HR calendar's statuses, see server/attendance_db.py):
    V -> vacation   S -> sick   RW -> remote   BT -> trip          (the same marks the assistants use)
    PV -> pv   SL -> sl   UL -> ul                                  (HR only; assistants see them as "vacation")
    B  -> the holiday of the person's office (att_holidays), not a mark of the person.
The sheet cannot tell "Plan Vacation" from "slot awaiting approval" (same code, same colour), so every PV is
imported as planned; HR can change single days to "awaiting approval" in the calendar.

People are matched by transliteration (the sheet is in Latin, our list in Russian) and by office. A person who
cannot be matched is created (office/department/position from the sheet, departments are mapped to OUR ones:
Marketing and Finance count as Admin, Hong Kong as Corp) — spelled in Russian from NEW_PEOPLE below — and
the names in HR_ONLY become "HR only" people: they exist in the HR calendar only (not in the assistants'
pages, reports, public calendar or API).

Marks that already exist for the same person and day with a DIFFERENT status are left alone (the report lists
them) unless --overwrite is given.
"""
from __future__ import annotations

import argparse
import difflib
import re
import sys
from datetime import date
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.attendance_db import AttendanceStore, transliterate  # noqa: E402

CODES = {"V": "vacation", "PV": "pv", "TD": "pvw", "SL": "sl", "UL": "ul", "S": "sick", "SK": "sk", "RW": "remote", "BT": "trip"}
OFFICE_OF = {"moscow": "Москва", "dubai": "Дубай", "hong kong": "Гонконг"}
DEP_OF = {  # sheet "Location" suffix -> OUR department
    ("Москва", "legal"): "Legal", ("Москва", "admin"): "Admin", ("Москва", "marketing"): "Admin", ("Москва", "finance"): "Admin",
    ("Дубай", "legal"): "Legal", ("Дубай", "corp service"): "Corp", ("Дубай", "admin"): "Admin",
}
HR_ONLY = {"Suvorov Mikhail"}  # exist only in the HR calendar
# Russian spelling for people the sheet has and our list does not (Latin name as written in the sheet).
NEW_PEOPLE = {
    "Suvorov Mikhail": "Суворов Михаил",
    "Sinchilo Ekaterina": "Синчило Екатерина",
    "Zelenkova Eleonora": "Зеленкова Элеонора",
    "Salikhova Svetlana": "Салихова Светлана",
    "Khabibullina Elza": "Хабибуллина Эльза",
    "Podlesnaya Ekaterina": "Подлесная Екатерина",
}
NAME_OVERRIDES: dict[str, str] = {}  # sheet name -> exact full_name in our list, if matching ever gets it wrong
MATCH_MIN = 0.8


# --------------------------------------------------------------------------- matching
_REDUCE = (("sch", "sh"), ("kh", "h"), ("ts", "c"), ("ch", "c"), ("zh", "j"), ("yu", "u"), ("ya", "a"), ("ye", "e"),
           ("ks", "x"), ("ou", "u"), ("ia", "a"), ("iy", "i"), ("yi", "i"), ("ii", "i"), ("y", "i"), ("j", "i"),
           ("w", "v"), ("ee", "i"), ("ey", "i"), ("ei", "i"), ("x", "ks"), ("q", "k"), ("h", "k"), ("c", "k"))


def _key(word: str) -> str:
    x = re.sub("[^a-z]", "", transliterate(word).lower())
    for a, b in _REDUCE:
        x = x.replace(a, b)
    return re.sub(r"(.)\1", r"\1", x)


def _score(sheet_name: str, full_name: str) -> float:
    a, b = sheet_name.split(), full_name.split()
    if len(a) < 2 or len(b) < 2:
        return 0.0
    best = 0.0
    for order in (b, b[::-1]):  # ours is "Surname Name" or "Name Surname"
        s1 = difflib.SequenceMatcher(None, _key(a[0]), _key(order[0])).ratio()
        s2 = difflib.SequenceMatcher(None, _key(a[1]), _key(order[1])).ratio()
        best = max(best, (2 * s1 + s2) / 3)
    return best


# --------------------------------------------------------------------------- reading the sheet
class SheetPerson:
    def __init__(self, row: int, name: str, location: str, position: str, balance: Optional[int]):
        self.row, self.name, self.location, self.position, self.balance = row, name, location, position, balance
        self.marks: dict[date, str] = {}   # kind
        self.holidays: set[date] = set()
        self.taken_in_sheet: Optional[int] = None
        loc = [p.strip() for p in location.split(" - ", 1)]
        self.office = OFFICE_OF.get(loc[0].lower(), "")
        self.dep_raw = loc[1] if len(loc) > 1 else ""

    @property
    def dep(self) -> str:
        if self.office == "Гонконг":
            return "Corp"
        return DEP_OF.get((self.office, self.dep_raw.lower()), "Admin")


def read_sheet(path: str, year: Optional[int] = None) -> tuple[int, list[SheetPerson]]:
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=False)
    ws = wb.worksheets[0]
    head = None
    for r in range(1, 40):
        if str(ws.cell(r, 1).value or "").strip().lower() == "employee":
            head = r
            break
    if head is None:
        raise SystemExit("В файле не найдена строка заголовка с «Employee» в колонке A.")
    if year is None:
        m = re.search(r"(20\d\d)", str(ws.cell(head, 4).value or ""))
        year = int(m.group(1)) if m else date.today().year
    # day columns: numbers 1..31 that restart every month; "Total" columns are skipped
    cols: dict[int, date] = {}
    month, prev = 0, 99
    for c in range(6, ws.max_column + 1):
        v = ws.cell(head, c).value
        if isinstance(v, (int, float)):
            v = int(v)
            if v < prev:
                month += 1
            prev = v
            cols[c] = date(year, month, v)
    people: list[SheetPerson] = []
    r = head + 1
    while r <= ws.max_row and ws.cell(r, 1).value:
        name = " ".join(str(ws.cell(r, 1).value).split())
        bal = ws.cell(r, 5).value
        p = SheetPerson(r, name, str(ws.cell(r, 2).value or "").strip(), " ".join(str(ws.cell(r, 3).value or "").split()),
                        int(bal) if isinstance(bal, (int, float)) else None)
        d_taken = ws.cell(r, 4).value
        p.taken_in_sheet = int(d_taken) if isinstance(d_taken, (int, float)) else None
        for c, day in cols.items():
            v = ws.cell(r, c).value
            if not isinstance(v, str):
                continue
            code = v.strip().upper()
            if code == "B":
                p.holidays.add(day)
            elif code in CODES:
                p.marks[day] = CODES[code]
        people.append(p)
        r += 1
    return year, people


# --------------------------------------------------------------------------- the import
def run(path: str, db_path: str, *, apply: bool, overwrite: bool, year: Optional[int], username: str = "hr-import") -> None:
    year, people = read_sheet(path, year)
    store = AttendanceStore(db_path)
    ours = store.list_employees(include_inactive=True, include_hr_only=True)
    print(f"Файл: {path}\nГод: {year}; строк сотрудников в файле: {len(people)}; в базе сотрудников: {len(ours)}")
    print("РЕЖИМ: " + ("ЗАПИСЬ" if apply else "проверка (ничего не пишется; добавьте --apply)") + "\n")

    # ---- match
    pairs = []
    for p in people:
        if p.name in NAME_OVERRIDES:
            for e in ours:
                if e.full_name == NAME_OVERRIDES[p.name]:
                    pairs.append((2.0, p, e))
            continue
        for e in ours:
            if p.office and e.office != p.office:
                continue
            s = _score(p.name, e.full_name)
            if s >= MATCH_MIN:
                pairs.append((s, p, e))
    match: dict[int, tuple] = {}   # sheet row -> (employee, score)
    used: set[int] = set()
    for s, p, e in sorted(pairs, key=lambda t: -t[0]):
        if p.row in match or e.id in used:
            continue
        match[p.row] = (e, s)
        used.add(e.id)

    print("== Сопоставление имён")
    for p in people:
        if p.row in match:
            e, s = match[p.row]
            if s < 0.99:
                print(f"  {p.name:28} -> {e.full_name} ({e.office}/{e.dep})  [{s:.2f}]")
    unmatched = [p for p in people if p.row not in match]
    print(f"  сопоставлено точно/приблизительно: {len(match)}; не найдено в базе: {len(unmatched)}")

    # ---- create the missing
    created: dict[int, int] = {}
    for p in unmatched:
        ru = NEW_PEOPLE.get(p.name, p.name)
        hr_only = p.name in HR_ONLY
        print(f"  СОЗДАТЬ: {ru}  ({p.office or '?'} / {p.dep}; {p.position or '—'})" + ("  [только HR]" if hr_only else ""))
        if not p.office:
            print("    ! офис не распознан — пропущен"); continue
        if apply:
            created[p.row] = store.add_employee(ru, job_title=p.position, dep=p.dep, office=p.office, hr_only=hr_only)
    emp_id = {row: (v[0].id) for row, v in match.items()}
    emp_id.update(created)
    office_of_row = {p.row: (match[p.row][0].office if p.row in match else p.office) for p in people}

    # ---- marks
    existing: dict[tuple[int, date], str] = {}
    if emp_id:
        existing = store.get_absences(date(year, 1, 1), date(year, 12, 31), raw=True)
    to_write, same, conflicts = [], 0, []
    counts: dict[str, int] = {}
    for p in people:
        eid = emp_id.get(p.row)
        if eid is None and p.row not in created and not apply:
            eid = -p.row  # dry run: would be created, nothing to compare with
        if eid is None:
            continue
        for day, kind in sorted(p.marks.items()):
            old = existing.get((eid, day)) if eid > 0 else None
            if old == kind:
                same += 1
            elif old and not overwrite:
                conflicts.append((p.name, day, old, kind))
            else:
                to_write.append((eid, day, kind))
                counts[kind] = counts.get(kind, 0) + 1
    print("\n== Отметки")
    print(f"  будет записано: {len(to_write)}  " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    print(f"  уже есть такие же: {same}; конфликтов (в базе другой статус на этот день): {len(conflicts)}")
    for name, day, old, new in conflicts[:25]:
        print(f"    {name}: {day.isoformat()} в базе «{old}», в файле «{new}»")
    if len(conflicts) > 25:
        print(f"    … и ещё {len(conflicts) - 25} (--overwrite перезапишет их значениями из файла)")

    # ---- holidays
    by_office: dict[str, dict[date, int]] = {}
    people_per_office: dict[str, int] = {}
    for p in people:
        o = office_of_row[p.row]
        people_per_office[o] = people_per_office.get(o, 0) + 1
        for d in p.holidays:
            by_office.setdefault(o, {})[d] = by_office.setdefault(o, {}).get(d, 0) + 1
    have = store.get_holidays(date(year, 1, 1), date(year, 12, 31))
    new_holidays: list[tuple[str, date]] = []
    print("\n== Праздничные дни (B)")
    for o, ds in sorted(by_office.items()):
        n_all = people_per_office[o]
        # a person on vacation/sick leave has the code instead of B, so a day is an office holiday when at
        # least half of the office has B on it; days with B for a few people only are listed below.
        full = sorted(d for d, n in ds.items() if n * 2 >= n_all)
        few = sorted(d for d, n in ds.items() if n * 2 < n_all)
        add = [d for d in full if (o, d) not in have]
        new_holidays += [(o, d) for d in add]
        print(f"  {o}: праздников {len(full)}, новых {len(add)}" + (f"; B только у отдельных людей (в офисные праздники не берутся): {[d.isoformat() for d in few]}" if few else ""))

    # ---- balances / job titles
    bal_rows = [(emp_id[p.row], p.balance) for p in people if p.balance is not None and p.row in emp_id]
    print(f"\n== «Days till year end»: значений {sum(1 for p in people if p.balance is not None)}")
    diffs = []
    for p in people:
        if p.taken_in_sheet is not None:
            mine = sum(1 for k in p.marks.values() if k == "vacation")
            if mine != p.taken_in_sheet:
                diffs.append(f"{p.name}: в файле «Days taken» {p.taken_in_sheet}, по кодам V {mine}")
    if diffs:
        print("  «Days taken» в файле не совпадает с числом V (в календаре считается по V):")
        for x in diffs:
            print("    " + x)

    if not apply:
        print("\nПроверка завершена, в базу ничего не записано. Для записи повторите с --apply.")
        return
    if to_write:
        store.hr_bulk_set(to_write, username, f"Excel {Path(path).name}")
    for o, d in new_holidays:
        store.set_holidays([o], d, d, "", username=username)
    for eid, bal in bal_rows:
        store.hr_set_balance(eid, year, bal, username)
    filled = 0
    for p in people:
        if p.row in match and p.position:
            e = match[p.row][0]
            if not e.job_title:
                store.update_employee(e.id, full_name=e.full_name, job_title=p.position, dep=e.dep, office=e.office,
                                      default_status=e.default_status, start_date=e.start_date, active=e.active)
                filled += 1
    print(f"\nЗАПИСАНО: отметок {len(to_write)}, праздников {len(new_holidays)}, остатков {len(bal_rows)}, "
          f"новых сотрудников {len(created)}, заполнено должностей {filled}.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Import the HR Vacation Calendar sheet into OfficePresence")
    ap.add_argument("xlsx", help="path to the .xlsx")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.json"), help="server config.json (for database_path)")
    ap.add_argument("--db", help="database file (overrides database_path from the config)")
    ap.add_argument("--year", type=int, help="year of the sheet (default: from the header)")
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    ap.add_argument("--overwrite", action="store_true", help="overwrite different existing statuses of the same day")
    args = ap.parse_args()
    db = args.db
    if not db:
        from server.settings import load_settings

        db = load_settings(args.config).database_path
    run(args.xlsx, db, apply=args.apply, overwrite=args.overwrite, year=args.year)


if __name__ == "__main__":
    main()

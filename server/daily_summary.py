"""
"Сводка дня": the day's schedule of the assistants' calendar as a Word file (button on /calendar).

The text (English, plain paragraphs) is built from the calendar for TODAY in the offices of the person who
clicks (an office-limited assistant: their offices; admin / unlimited assistant: every office, or the one
chosen on the page):

    Vacation:                       <- vacation periods that include today ("Name - October 19 - October 21")
    In Moscow:                      <- kept as an empty block (nothing is collected for it yet)
    Late Arrival:                   <- "Name due to <reason>"
    Paralegals Schedule:            <- «Обучение»: "Name - from 10:00 till 14:00 at the university"
    Work from home:                 <- «Удалёнка» today (names)
    Planned vacation:               <- vacation periods that start after today (within planned_days_ahead)
    Sick leave:                     <- S and HR's SK (no sick note), names only (health data: no dates)
    Meetings:                       <- empty block (no source in the calendar)
    Public holidays:                <- today's holiday of the office
    Business trips:                 <- trip periods that include today
    Study leave:                    <- SL (HR status) periods that include today
    In the office:                  <- «В офисе» put by hand today      } these blocks are printed
    New employees:                  <- «Новый сотрудник» today          } only when there is somebody
    Other marks:                    <- a kind this file does not know   } to list

Every mark the assistants' calendar shows for today must be in the letter, whoever put it (an assistant, HR
or the employee). The HR vacation write-off (WO) is not a calendar mark and is never listed.
Only manual calendar marks are used (not the automatic "по пакетам" status). A person's period is shown
whole, days separated only by weekends / the office's holidays are one period (as in the HR summary).
Empty blocks are "-----------------". The .docx itself is made by hr_summary.make_docx.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Callable, Iterable, Optional

from server.hr_summary import build_periods, split_name

EMPTY = "-----------------"
MONTHS_EN = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
             "November", "December")
OFFICE_EN = {"Москва": "Moscow", "Дубай": "Dubai", "Гонконг": "Hong Kong"}
VACATION_KINDS = frozenset({"vacation", "pv", "pvw", "ul"})  # "sl" (study leave) has its own block
SICK_KINDS = frozenset({"sick", "sk"})  # everybody but HR sees SK as a plain sick leave
_LISTED_KINDS = VACATION_KINDS | SICK_KINDS | {"sl", "trip", "remote", "office", "new"}

# ------------------------------------------------------------------ names in Latin letters
_TR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y",
    "ь": "", "э": "e", "ю": "yu", "я": "ya",
}
# Spellings the assistants already use in their own letters; they are not systematic (Maria, but
# Viktoriya / Yuliya), so for these first names they win over the automatic transliteration.
# The employee card ("Имя латиницей") overrides everything for one person.
FIRST_NAME_EN = {"Мария": "Maria", "Дарья": "Daria", "Ксения": "Ksenia", "Алексей": "Alexey"}


def _translit_word(word: str) -> str:
    w = word.lower()
    if w.endswith("ия"):
        out = "".join(_TR.get(c, c) for c in w[:-2]) + "iya"
    elif w.endswith(("ий", "ый")):
        out = "".join(_TR.get(c, c) for c in w[:-2]) + "y"
    else:
        out = "".join(_TR.get(c, c) for c in w)
    return out


def _cap(word: str) -> str:
    return "-".join(p[:1].upper() + p[1:] for p in word.split("-"))


def latin_name(full_name: str, name_en: str = "") -> str:
    """"Surname Name" in Latin letters, the way the letter prints it."""
    if name_en and name_en.strip():
        return " ".join(name_en.split())
    full_name = " ".join((full_name or "").split())
    first, last = split_name(full_name)
    if not re.search("[А-Яа-яЁё]", full_name):  # already Latin: "Evelina Kail" -> "Kail Evelina"
        return f"{last} {first}".strip()
    first_en = FIRST_NAME_EN.get(first) or _cap(_translit_word(first)) if first else ""
    return " ".join(w for w in (_cap(_translit_word(last)), first_en) if w)


# ------------------------------------------------------------------ the letter
def _md(d: date) -> str:
    return f"{MONTHS_EN[d.month - 1]} {d.day:02d}"


def _period(a: date, b: date) -> str:
    return _md(a) if a == b else f"{_md(a)} - {_md(b)}"


def office_title(office: str, extra: Optional[dict] = None) -> str:
    if extra and office in extra:
        return extra[office]
    return OFFICE_EN.get(office) or _cap(_translit_word(office)) or "No office"


def _block(title: str, lines: Iterable[str]) -> list[str]:
    lines = list(lines)
    return [f"{title}:"] + (lines if lines else [EMPTY]) + [""]


def build_office_letter(store, office: str, today: date, cfg: dict) -> list[str]:
    ahead = int(cfg.get("planned_days_ahead", 45))
    suffix = (cfg.get("training_suffix") or "").strip()
    people = [e for e in store.list_employees() if e.office == office]  # active, not "HR only"; roster order
    order = {e.id: i for i, e in enumerate(people)}
    by_id = {e.id: e for e in people}
    name = {e.id: latin_name(e.full_name, getattr(e, "name_en", "")) for e in people}

    margin = timedelta(days=400)
    lo, hi = today - margin, today + timedelta(days=ahead) + margin
    marks: dict[int, dict[date, str]] = {}
    for (emp_id, d), kind in store.get_absences(lo, hi, raw=True).items():
        if emp_id in by_id:
            marks.setdefault(emp_id, {})[d] = kind
    holidays = {d for (o, d) in store.get_holidays(lo, hi) if o == office}
    moves = store.get_day_moves(lo, hi)
    holiday_names = {d: n for (o, d), n in store.get_holidays(today, today).items() if o == office}

    def periods(kinds):
        for emp_id, m in marks.items():
            for a, b in build_periods(m, kinds, holidays, moves, office):
                yield emp_id, a, b

    def line(emp_id, a, b):
        return f"{name[emp_id]} - {_period(a, b)}"

    current = sorted((p for p in periods(VACATION_KINDS) if p[1] <= today <= p[2]), key=lambda p: (p[2], p[1], name[p[0]]))
    planned = sorted(
        (p for p in periods(VACATION_KINDS) if today < p[1] <= today + timedelta(days=ahead)),
        key=lambda p: (p[1], order[p[0]]),
    )
    trips = sorted((p for p in periods({"trip"}) if p[1] <= today <= p[2]), key=lambda p: (p[2], p[1], name[p[0]]))
    study = sorted((p for p in periods({"sl"}) if p[1] <= today <= p[2]), key=lambda p: (p[2], p[1], name[p[0]]))

    def on_day(*kinds):
        return sorted((i for i, m in marks.items() if m.get(today) in kinds), key=lambda i: name[i])

    unknown = sorted((name[i], m[today]) for i, m in marks.items() if today in m and m[today] not in _LISTED_KINDS)

    late = store.get_late(today, today)
    late_lines = [
        f"{name[i]} due to {reason.strip()}" if reason and reason.strip() else name[i]
        for i in sorted((i for (i, d) in late if i in by_id), key=lambda i: order[i])
        for reason in [late[(i, today)]]
    ]
    training = store.get_training(today, today)
    train_lines = [
        f"{name[i]} - from {training[(i, today)][0]} till {training[(i, today)][1]}" + (f" {suffix}" if suffix else "")
        for i in sorted((i for (i, d) in training if i in by_id), key=lambda i: order[i])
    ]

    out: list[str] = []
    out += _block("Vacation", (line(*p) for p in current))
    out += _block("In " + office_title(office, cfg.get("office_names_en")), [])
    out += _block("Late Arrival", late_lines)
    out += _block("Paralegals Schedule", train_lines)
    out += _block("Work from home", (name[i] for i in on_day("remote")))
    out += _block("Planned vacation", (line(*p) for p in planned))
    out += _block("Sick leave", (name[i] for i in on_day(*SICK_KINDS)))
    out += _block("Meetings", [])
    out += _block("Public holidays", (n or "Public holiday" for n in holiday_names.values()) if holiday_names else [])
    out += _block("Business trips", (line(*p) for p in trips))
    out += _block("Study leave", (line(*p) for p in study))
    for title, lines in (
        ("In the office", [name[i] for i in on_day("office")]),
        ("New employees", [name[i] for i in on_day("new")]),
        ("Other marks", [f"{n} - {kind}" for n, kind in unknown]),
    ):
        if lines:
            out += _block(title, lines)
    return out


def build_lines(store, offices: list[str], today_of: Callable[[str], date], cfg: dict) -> list[str]:
    """The whole text as paragraphs ("" = blank line). One block per office; a header line only when
    there are several offices."""
    parts: list[str] = []
    for i, office in enumerate(offices):
        block = build_office_letter(store, office, today_of(office), cfg)
        if len(offices) > 1:
            parts += ([""] if i else []) + [f"===== {office_title(office, cfg.get('office_names_en'))} =====", ""]
        parts += block
    while parts and parts[-1] == "":
        parts.pop()
    return parts

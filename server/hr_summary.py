"""
The HR "сводка по графику отпусков": a plain-text letter for colleagues, one block per week (Mon–Sun):

    Коллеги, привет!

    Направляю сводку по графику отпусков

    Октябрь, неделя с 12 октября
    А.Мареев - 12.10 - 18.10
    Д.Партоу - 16.10
    А.Ющенко - 02.11 - 03.11 - удаленная работа

Rules (taken from HR's own letters):
* a person is listed in every week their period touches, with the WHOLE period (not cut at the week);
* a period is a run of marked days; days separated only by non-working days (weekends, the office's
  holidays) are one period — so Fri 09.10 + Mon–Fri 12–16.10 is "09.10 - 16.10";
* vacation, planned vacation (also "awaiting approval"), study leave and unpaid leave are all just
  "отпуск" lines; remote work gets "- удаленная работа"; business trips (if chosen) "- командировка".
  Sick leave is never listed;
* the week's heading carries the month of its Monday: «Ноябрь, неделя со 2 ноября»;
* names are "И.Фамилия" (a Latin name: "E.Kail"); weeks nobody is away in are left out.

The .docx is written by hand (a handful of XML parts), so nothing beyond the standard library is needed.
"""
from __future__ import annotations

import io
import zipfile
from datetime import date, timedelta
from typing import Iterable, Optional
from xml.sax.saxutils import escape

from server.workdays import DayMoves

MONTHS_NOM = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
MONTHS_GEN = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")

VACATION_KINDS = frozenset({"vacation", "pv", "pvw", "sl", "ul"})
GROUPS = (  # (key, kinds, suffix)
    ("vac", VACATION_KINDS, ""),
    ("rw", frozenset({"remote"}), " - удаленная работа"),
    ("bt", frozenset({"trip"}), " - командировка"),
)

# Common first names: tells "Павел Кузьмин" (name first) from "Кузьмин Павел" (the usual order in our list).
_FIRST_NAMES = frozenset("""
Александр Александра Алексей Алла Алиса Алина Алия Альфия Аля Анастасия Анатолий Андрей Анжелика Анна Антон Арина Аркадий Артем Артём
Азамат Айгуль Валентин Валентина Валерий Валерия Василий Вера Вероника Виктор Виктория Виталий Владимир Владислав Вадим Георгий Григор
Григорий Гульнара Дана Даниил Дарья Денис Диана Динислам Дмитрий Евгений Евгения Екатерина Елена Елизавета Елизаета Жанна Зарина Зоя
Игорь Илья Ильдар Инара Инна Ирина Камран Карина Кира Кирилл Клавдия Константин Ксения Лариса Леонид Лидия Лилия Любовь Людмила Максим
Марат Марина Мария Марк Михаил Надежда Наталья Никита Николай Нина Оксана Олег Олеся Ольга Павел Полина Равиль Регина Роман Руслан Рустам
Светлана Святослав Семен Семён Сергей София Софья Станислав Степан Тамара Татьяна Тимур Ульяна Фарид Федор Фёдор Филипп Эдуард Элеонора Элина
Эльвира Эльза Эмиль Эрик Юлия Юрий Яна Ян Ярослав Эстер Белла Гоар Гор Давид Артур Артём Арсений Арсен Рафаэль Эльдар Тигран Левон Карен Ашот
Захар Богдан Всеволод Глеб Егор Иван Лев Макар Мирон Назар Нияз Радик Ренат Рамиль Рашид Салават Тагир Тимофей Фаина Эвелина Эвелин
""".split())


def _is_cyr(s: str) -> bool:
    return any("а" <= ch.lower() <= "я" or ch.lower() == "ё" for ch in s)


def split_name(full_name: str) -> tuple[str, str]:
    """(first name, surname) of "Мареев Алексей" / "Павел Кузьмин" / "Evelina Kail" (our list is mostly
    "Фамилия Имя", Latin names are "First Last"). One word -> ("", the word)."""
    parts = full_name.split()
    if len(parts) < 2:
        return "", full_name.strip()
    a, b = parts[0], parts[1]
    if _is_cyr(a) and _is_cyr(b):
        name_first = a in _FIRST_NAMES and b not in _FIRST_NAMES
    else:
        name_first = True  # Latin names in our list are "First Last"
    first, last = (a, " ".join(parts[1:])) if name_first else (b, a)
    return first, last


def short_name(full_name: str) -> str:
    """"Мареев Алексей" -> "А.Мареев"; "Павел Кузьмин" -> "П.Кузьмин"; "Evelina Kail" -> "E.Kail"."""
    first, last = split_name(full_name)
    return f"{first[0].upper()}.{last}" if first else last


def week_title(monday: date) -> str:
    # "со" before 2 ("со 2 ноября"), "с" otherwise
    prep = "со" if monday.day == 2 else "с"
    return f"{MONTHS_NOM[monday.month - 1]}, неделя {prep} {monday.day} {MONTHS_GEN[monday.month - 1]}"


def _dm(d: date) -> str:
    return f"{d.day:02d}.{d.month:02d}"


def build_periods(
    marks: dict[date, str],
    kinds: Iterable[str],
    holidays: set[date],
    moves: Optional[DayMoves] = None,
    office: str = "",
) -> list[tuple[date, date]]:
    """Runs of marked days; days separated only by weekends / the office's holidays are joined (`moves`: the office's
    moved working days)."""
    moves = DayMoves() if moves is None else moves
    kinds = set(kinds)
    days = sorted(d for d, k in marks.items() if k in kinds)
    out: list[list[date]] = []
    for d in days:
        if out:
            gap = [out[-1][1] + timedelta(days=i) for i in range(1, (d - out[-1][1]).days)]
            if all(not moves.workday(office, g) or g in holidays for g in gap):
                out[-1][1] = d
                continue
        out.append([d, d])
    return [(a, b) for a, b in out]


def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def build_summary(
    people: list,                      # objects with .id .full_name .office
    marks: dict[tuple[int, date], str],
    holidays: dict[tuple[str, date], str],
    start: date,
    end: date,
    groups: Iterable[str] = ("vac", "rw"),
    moves: Optional[DayMoves] = None,
) -> list[str]:
    """The letter as a list of paragraphs ("" = blank line)."""
    want = set(groups)
    per_person: dict[int, dict[date, str]] = {}
    for (emp_id, d), kind in marks.items():
        per_person.setdefault(emp_id, {})[d] = kind
    hol_by_office: dict[str, set[date]] = {}
    for (office, d) in holidays:
        hol_by_office.setdefault(office, set()).add(d)

    entries: list[tuple[str, date, date, str, str]] = []  # (person, a, b, suffix, sort name)
    for p in people:
        m = per_person.get(p.id)
        if not m:
            continue
        for key, kinds, suffix in GROUPS:
            if key not in want:
                continue
            for a, b in build_periods(m, kinds, hol_by_office.get(p.office, set()), moves, p.office):
                entries.append((short_name(p.full_name), a, b, suffix, p.full_name))

    paras = ["Коллеги, привет!", "", "Направляю сводку по графику отпусков"]
    week = monday_of(start)
    last_monday = monday_of(end)
    while week <= last_monday:
        sunday = week + timedelta(days=6)
        rows = sorted((e for e in entries if e[1] <= sunday and e[2] >= week), key=lambda e: (e[1], e[2], e[4], e[3]))
        if rows:
            paras += ["", week_title(week)]
            for name, a, b, suffix, _full in rows:
                period = _dm(a) if a == b else f"{_dm(a)} - {_dm(b)}"
                paras.append(f"{name} - {period}{suffix}")
        week += timedelta(days=7)
    return paras


# --------------------------------------------------------------------------- .docx (no dependencies)
_CT = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
       '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
       '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
       '<Default Extension="xml" ContentType="application/xml"/>'
       '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
       '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
       '</Types>')
_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
         '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
         '</Relationships>')
_DOC_RELS = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
             '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
             '</Relationships>')
_STYLES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           '<w:docDefaults><w:rPrDefault><w:rPr>'
           '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Calibri" w:cs="Calibri"/>'
           '<w:sz w:val="22"/><w:szCs w:val="22"/><w:lang w:val="ru-RU"/></w:rPr></w:rPrDefault>'
           '<w:pPrDefault><w:pPr><w:spacing w:after="0" w:line="259" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
           '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
           '</w:styles>')


def make_docx(paragraphs: list[str]) -> bytes:
    body = []
    for text in paragraphs:
        if text == "":
            body.append("<w:p/>")
        else:
            body.append(f'<w:p><w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>')
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                + "".join(body)
                + '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="850" w:bottom="1134" w:left="1701" '
                  'w:header="708" w:footer="708" w:gutter="0"/></w:sectPr></w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CT)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("word/document.xml", document)
        z.writestr("word/_rels/document.xml.rels", _DOC_RELS)
        z.writestr("word/styles.xml", _STYLES)
    return buf.getvalue()

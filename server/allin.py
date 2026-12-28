"""
"All IN": on which days of a period everybody is in the office (or at most N people are away).

Input is the assistants' calendar (manual marks only — the future has no heartbeats, and the
automatic "по пакетам" status would make past and future days incomparable):

* working days only: Mon–Fri with the moved days of each office; a person whose office does not work that day is not expected and not counted
  (a day nobody is expected on is not a working day at all);
* "away" = the person has one of the statuses the assistant ticked (vacation / sick / trip / remote and,
  if wanted, the informational "late" and "training" layers). PV/SL/UL of the HR calendar are shown as
  "vacation" (the calendar API already maps them). No mark = in the office;
* a day is listed when the number of away people <= max_absent (0 = "all in"), with who is away and why.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Iterable, Optional

from server.workdays import DayMoves

MAX_DAYS = 366
ABSENT_KINDS = ("vacation", "sick", "trip", "remote")   # offered as ticked boxes
EXTRA_KINDS = ("late", "training")                       # offered, not ticked
ALL_KINDS = ABSENT_KINDS + EXTRA_KINDS


def compute_allin(
    people: list,                                   # objects with .id .full_name .office (roster order)
    marks: dict[tuple[int, date], str],
    late: dict[tuple[int, date], str],
    training: dict[tuple[int, date], tuple],
    holidays: Iterable[tuple[str, date]],
    start: date,
    end: date,
    kinds: Iterable[str],
    max_absent: int = 0,
    moves: Optional[DayMoves] = None,
) -> dict:
    sel = set(kinds) & set(ALL_KINDS)
    hol = set(holidays)
    moves = DayMoves() if moves is None else moves
    days_out: list[dict] = []
    working = 0
    d = start
    while d <= end:
        expected = [p for p in people if moves.workday(p.office, d) and (p.office, d) not in hol]
        if expected:
            working += 1
            away = []
            for p in expected:
                why = []
                k = marks.get((p.id, d))
                if k in sel:
                    why.append(k)
                if "late" in sel and (p.id, d) in late:
                    why.append("late")
                if "training" in sel and (p.id, d) in training:
                    why.append("training")
                if why:
                    away.append({"id": p.id, "name": p.full_name, "office": p.office, "why": why})
            if len(away) <= max_absent:
                days_out.append({"date": d.isoformat(), "expected": len(expected), "away": away})
        d += timedelta(days=1)
    return {
        "days": days_out,
        "working_days": working,
        "offices": sorted({p.office for p in people}),
    }

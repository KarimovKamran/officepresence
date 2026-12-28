"""
Moved working days ("перенос рабочих дней"): exceptions from the ordinary Mon–Fri week, kept per OFFICE like the holidays.

* "work" – a weekend day on which the office works;
* "off"  – a weekday on which the office does not work.

It is not a holiday: an "off" weekday behaves exactly like a Saturday (a vacation in calendar days still counts it), a "work"
Saturday exactly like a weekday. HR sets the moves in the HR calendar; everything that asks "is it a working day?" (reports,
counters, All IN, letters, API) asks DayMoves.workday(). A day is never both a holiday and a moved one: the last one set wins
(AttendanceStore.set_day_moves / set_holidays).
"""
from __future__ import annotations

from datetime import date
from typing import Iterable, Optional

WORK, OFF = "work", "off"
MOVE_KINDS = (WORK, OFF)
MOVE_CODES = {WORK: "WD", OFF: "DO"}
MOVE_LABELS = {WORK: "Рабочий день (перенос)", OFF: "Выходной день (перенос)"}

_DOW = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


class DayMoves(dict):
    """{(office, day): "work" | "off"}; empty = the ordinary week everywhere."""

    def workday(self, office: str, day: date) -> bool:
        """Does the office work on this day of the week, moves included? Holidays are a separate question."""
        kind = self.get((office, day))
        return kind == WORK if kind else day.weekday() < 5

    def by_office(self, offices: Optional[Iterable[str]] = None) -> dict[str, dict[str, str]]:
        """{office: {iso day: kind}} for the calendars in the browser; `offices` None = all."""
        allowed = None if offices is None else set(offices)
        out: dict[str, dict[str, str]] = {}
        for (office, d), kind in self.items():
            if allowed is None or office in allowed:
                out.setdefault(office, {})[d.isoformat()] = kind
        return out

    def describe(self, office: str, first: date, last: date) -> str:
        """The line printed under an office's table in the reports; "" when nothing is moved in first..last."""
        parts = []
        for kind, title in ((WORK, "рабочие"), (OFF, "выходные")):
            days = sorted(d for (o, d), k in self.items() if o == office and k == kind and first <= d <= last)
            if days:
                parts.append(f"{title} — " + ", ".join(f"{d:%d.%m} ({_DOW[d.weekday()]})" for d in days))
        return "Перенос дней: " + "; ".join(parts) if parts else ""

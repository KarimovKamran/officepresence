"""
Vacation, SK and study-leave counters of the HR calendar.

Vacation (V / PV / TD marks)
----------------------------
* The vacation year of a person starts on the anniversary of the hire date ("Работает с" in the employee card)
  and lasts a year: hired 15.03.2024 -> 15.03.2026 .. 14.03.2027. Without a hire date (or for an office whose rule says
  "year_start": "calendar") it is the calendar year.
* "Положено" (entitled) = the office's formula. The default formula is "norm + extra + carry":
  norm = days a year of the office (config.json "vacation", default 28), extra = the person's additional days
  (irregular working day...), carry = days carried over from earlier periods (both from the employee card).
  A formula can be set per office — the foreign offices' rules are meant to go there (see FORMULA_NAMES).
* Used = V days of the vacation year, planned = PV, awaiting the partners = TD. Calendar days, weekends inside a
  vacation count (as in the HR sheet). Remaining = entitled - used - planned - TD.
* "On a date" D: the vacation year that contains D and only the marks up to D. Without a date: the vacation year of
  today and ALL its marks, i.e. what will be left after everything that is already planned.

SK (sick without a sick note): `sk_days_per_year` (10) a calendar year, starts again on 01.01.
Study leave (SL): `study_per_month` (0.83) days for every full month worked in the calendar year, starts again on 01.01.
SK and SL count working days only (Mon-Fri, not an office holiday).

Formulas (config.json "vacation"): see FORMULA_NAMES for the variables; evaluated by a tiny whitelisting
evaluator (no names or calls other than the listed ones).
"""
from __future__ import annotations

import ast
import math
import operator
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Optional

DEFAULT_DAYS_PER_YEAR = 28
DEFAULT_FORMULA = "norm + extra + carry"
DEFAULT_SK_DAYS = 10
DEFAULT_STUDY_PER_MONTH = 0.83
YEAR_STARTS = ("hire", "calendar")

# What a formula may use.
FORMULA_NAMES = {
    "norm": "days a year of the office (days_per_year)",
    "extra": "the person's additional days a year (employee card)",
    "carry": "days carried over from earlier periods (employee card)",
    "months": "full months worked in the vacation year up to the date (0..12)",
    "years": "full years of service at the start of the vacation year",
    "days": "days of the vacation year",
}
_FUNCS = {"min": min, "max": max, "round": round, "abs": abs, "floor": math.floor, "ceil": math.ceil}
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod}
_CMP = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
        ast.Eq: operator.eq, ast.NotEq: operator.ne}


def check_formula(text: str) -> ast.Expression:
    """Parses a formula and rejects everything but numbers, the FORMULA_NAMES, + - * / // %, comparisons,
    `a if c else b` and the functions min / max / round / abs / floor / ceil. Raises ValueError."""
    try:
        tree = ast.parse(str(text).strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"формула не разобрана: {exc.msg}") from None

    def walk(n):
        if isinstance(n, ast.Expression):
            return walk(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
            return
        if isinstance(n, ast.Name):
            if n.id not in FORMULA_NAMES:
                raise ValueError(f"неизвестное имя «{n.id}» (доступны: {', '.join(FORMULA_NAMES)})")
            return
        if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
            walk(n.left), walk(n.right)
            return
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, (ast.UAdd, ast.USub)):
            walk(n.operand)
            return
        if isinstance(n, ast.IfExp):
            walk(n.test), walk(n.body), walk(n.orelse)
            return
        if isinstance(n, ast.Compare) and all(type(o) in _CMP for o in n.ops):
            walk(n.left)
            for c in n.comparators:
                walk(c)
            return
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS and not n.keywords:
            for a in n.args:
                walk(a)
            return
        raise ValueError("в формуле допустимы числа, имена, + - * / // %, сравнения, «a if условие else b» и min/max/round/abs/floor/ceil")

    walk(tree)
    return tree


def eval_formula(tree: ast.Expression, names: dict) -> float:
    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.Name):
            return names[n.id]
        if isinstance(n, ast.BinOp):
            return _BIN[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp):
            return +ev(n.operand) if isinstance(n.op, ast.UAdd) else -ev(n.operand)
        if isinstance(n, ast.IfExp):
            return ev(n.body) if ev(n.test) else ev(n.orelse)
        if isinstance(n, ast.Compare):
            left = ev(n.left)
            for op, c in zip(n.ops, n.comparators):
                right = ev(c)
                if not _CMP[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(n, ast.Call):
            return _FUNCS[n.func.id](*[ev(a) for a in n.args])
        raise ValueError("bad formula")  # pragma: no cover — check_formula already refused it

    return float(ev(tree))


@dataclass(frozen=True)
class Rule:
    days_per_year: float = DEFAULT_DAYS_PER_YEAR
    formula: str = DEFAULT_FORMULA
    year_start: str = "hire"


@dataclass
class Rules:
    """The "vacation" block of config.json, resolved per office."""
    default: Rule = Rule()
    offices: dict = None
    sk_days: float = DEFAULT_SK_DAYS
    study_per_month: float = DEFAULT_STUDY_PER_MONTH

    def for_office(self, office: str) -> Rule:
        return (self.offices or {}).get(office, self.default)


def load_rules(raw) -> Rules:
    """config.json "vacation" (optional):
    {"days_per_year": 28, "formula": "norm + extra + carry", "year_start": "hire", "sk_days_per_year": 10,
     "study_days_per_month": 0.83,
     "offices": {"Дубай": {"days_per_year": 30, "formula": "norm + extra + carry + min(years, 5)", "year_start": "calendar"}}}
    Anything missing keeps its default; the offices inherit what they do not set. Raises RuntimeError on nonsense."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise RuntimeError("config.json: \"vacation\" must be an object.")

    def make(cfg: dict, base: Rule, where: str) -> Rule:
        try:
            days = float(cfg.get("days_per_year", base.days_per_year))
        except (TypeError, ValueError):
            raise RuntimeError(f"config.json: {where}.days_per_year must be a number.") from None
        if not (0 <= days <= 365):
            raise RuntimeError(f"config.json: {where}.days_per_year must be between 0 and 365.")
        formula = str(cfg.get("formula", base.formula)).strip() or DEFAULT_FORMULA
        try:
            tree = check_formula(formula)
            eval_formula(tree, {k: 1 for k in FORMULA_NAMES})
        except (ValueError, ZeroDivisionError, TypeError) as exc:
            raise RuntimeError(f"config.json: {where}.formula: {exc}") from None
        year_start = str(cfg.get("year_start", base.year_start))
        if year_start not in YEAR_STARTS:
            raise RuntimeError(f"config.json: {where}.year_start must be \"hire\" or \"calendar\".")
        return Rule(days, formula, year_start)

    default = make(raw, Rule(), "vacation")
    offices = {}
    for name, cfg in (raw.get("offices") or {}).items():
        if not isinstance(cfg, dict):
            raise RuntimeError(f"config.json: vacation.offices.{name} must be an object.")
        offices[str(name)] = make(cfg, default, f"vacation.offices.{name}")
    try:
        sk = float(raw.get("sk_days_per_year", DEFAULT_SK_DAYS))
        study = float(raw.get("study_days_per_month", DEFAULT_STUDY_PER_MONTH))
    except (TypeError, ValueError):
        raise RuntimeError("config.json: vacation.sk_days_per_year / study_days_per_month must be numbers.") from None
    if sk < 0 or study < 0:
        raise RuntimeError("config.json: vacation.sk_days_per_year / study_days_per_month must be 0 or more.")
    return Rules(default, offices, sk, study)


# ---------------------------------------------------------------------------------------- dates
def _add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 February
        return date(d.year + years, 3, 1)


def vacation_year(start: Optional[date], ref: date, year_start: str = "hire") -> tuple[date, date]:
    """The vacation year that contains `ref` (from the hire anniversary, or the calendar year)."""
    if start is None or year_start == "calendar":
        return date(ref.year, 1, 1), date(ref.year, 12, 31)
    if ref < start:
        return start, _add_years(start, 1) - timedelta(days=1)
    k = ref.year - start.year
    ys = _add_years(start, k)
    if ys > ref:
        ys = _add_years(start, k - 1)
    k = ys.year - start.year
    return ys, _add_years(start, k + 1) - timedelta(days=1)


def full_months(since: date, until: date) -> int:
    """Full months between `since` and `until` (both days inclusive), 0 when until < since."""
    if until < since:
        return 0
    end = until + timedelta(days=1)
    m = (end.year - since.year) * 12 + end.month - since.month
    if end.day < since.day:
        m -= 1
    return max(0, m)


def _fmt(x: float) -> float:
    return round(x + 1e-9, 2)


def entitlement(rule: Rule, emp, ys: date, ye: date, ref: date) -> float:
    names = {
        "norm": rule.days_per_year,
        "extra": float(getattr(emp, "vac_extra", 0) or 0),
        "carry": float(getattr(emp, "vac_carry", 0) or 0),
        "months": min(12, full_months(ys, min(ref, ye))),
        "years": max(0, ys.year - emp.start_date.year - (1 if (ys.month, ys.day) < (emp.start_date.month, emp.start_date.day) else 0)) if emp.start_date else 0,
        "days": (ye - ys).days + 1,
    }
    return eval_formula(check_formula(rule.formula), names)


def _working(day: date, holidays: set) -> bool:
    return day.weekday() < 5 and day not in holidays


def compute_counters(
    employees: Iterable,
    marks: dict,
    holidays: dict,
    rules: Rules,
    today: date,
    asof: Optional[date] = None,
    year: Optional[int] = None,
) -> dict[int, dict]:
    """employee_id -> counters. `marks`: {(employee_id, day): raw kind}; `holidays`: {office: {day, ...}}.
    `asof` (None = today with every planned mark counted): see the module docstring. `year`: the calendar
    year on screen — when it is not the current one and no date is given, December 31 of it is the reference."""
    if asof is not None:
        ref, upto_all = asof, False
    elif year is not None and year != today.year:
        ref, upto_all = date(year, 12, 31), True
    else:
        ref, upto_all = today, True
    by_emp: dict[int, dict[date, str]] = {}
    for (eid, d), kind in marks.items():
        by_emp.setdefault(eid, {})[d] = kind
    out: dict[int, dict] = {}
    for e in employees:
        rule = rules.for_office(e.office)
        m = by_emp.get(e.id, {})
        hol = holidays.get(e.office, set())
        ys, ye = vacation_year(e.start_date, ref, rule.year_start)
        limit = ye if upto_all else min(ye, ref)
        v = pv = td = 0
        for d, kind in m.items():
            if ys <= d <= limit:
                if kind == "vacation":
                    v += 1
                elif kind == "pv":
                    pv += 1
                elif kind == "pvw":
                    td += 1
        ent = entitlement(rule, e, ys, ye, ref)
        # SK and study leave: the calendar year of `ref`
        cy0, cy1 = date(ref.year, 1, 1), date(ref.year, 12, 31)
        cy_limit = cy1 if upto_all else min(cy1, ref)
        sk = sum(1 for d, k in m.items() if k == "sk" and cy0 <= d <= cy_limit and _working(d, hol))
        sl = sum(1 for d, k in m.items() if k == "sl" and cy0 <= d <= cy_limit and _working(d, hol))
        first = max(cy0, e.start_date) if e.start_date else cy0
        accrued = rules.study_per_month * min(12, full_months(first, min(ref, cy1)))
        out[e.id] = {
            "ys": ys.isoformat(), "ye": ye.isoformat(), "hire": bool(e.start_date and rule.year_start == "hire"),
            "ent": _fmt(ent), "v": v, "pv": pv, "td": td,
            "rest": _fmt(ent - v - pv - td),
            "sk": sk, "sk_limit": _fmt(rules.sk_days), "sk_left": _fmt(rules.sk_days - sk),
            "sl_accr": _fmt(accrued), "sl": sl, "sl_left": _fmt(accrued - sl),
        }
    return out

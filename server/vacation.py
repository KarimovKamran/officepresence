"""
Vacation, SK and study-leave counters of the HR calendar.

Vacation accrual (the HR rules, the default since v5.38)
--------------------------------------------------------
The counters run over the CALENDAR year (the year on screen) and start from the days carried over from the year before
("Перенос" in the employee card). Within the year vacation days are EARNED month by month of service, counted from the
hire date ("Работает с"):
* "monthly" (Москва, Гонконг): (norm + extra) / 12 per month of service. Москва: norm 28, extra 3 for an irregular
  working day -> 2.33 or 2.58 a month. Гонконг: norm 20 WORKING days (a person with fewer days has a negative extra).
  A remainder of 15 days or more counts as a whole month, less is dropped (`half_month`, as in HR's sheet: hired 13.04 ->
  9 months by 31.12; hired 18.05 -> 7 months).
* "uae" (Дубай): under 6 months of service nothing; at 6 months 12 days (2 a month), then 2 a month up to 24 at
  12 months; from the 13th month (norm + extra) / 12 = 2.5 a month (30 a year). Whole months only.
  Earned in a year = A(months at the end) - A(months at the start of the year), A = the lifetime curve above.
* "formula": the older model below (the whole year's days at once by a formula, the vacation year from the hire date).
Without a hire date the person counts as employed for years (the full yearly rate).
Counted days: "calendar" (Москва, Дубай: weekends inside a vacation count) or "working" (Гонконг: only Mon-Fri that are
not the office's holidays; the office's moved working days, server/workdays.py, are taken into account).
Counters: ent = carry + earned in the whole year ("Положено за год"); acc = carry + earned up to the date (today, or the
"as of" date) ("Накоплено"); bal = acc - V - WO up to that date ("Баланс на дату"); rest = ent - V - WO - PV - TD ("Остаток").
WO = days HR wrote off ("Списание отпуска", AttendanceStore.hr_get_writeoffs): counted like V (same calendar / working-day rule,
same contract date), except a day that also carries V, PV or TD: one day is never deducted twice.

Vacation, "formula" model (V / PV / TD marks)
---------------------------------------------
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

from server.workdays import DayMoves

DEFAULT_DAYS_PER_YEAR = 28
DEFAULT_FORMULA = "norm + extra + carry"
DEFAULT_SK_DAYS = 10
DEFAULT_STUDY_PER_MONTH = 0.83
YEAR_STARTS = ("hire", "calendar")
ACCRUALS = ("monthly", "uae", "formula")
COUNTS = ("calendar", "working")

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
    accrual: str = "monthly"          # see ACCRUALS
    count: str = "calendar"           # see COUNTS
    half_month: bool = True           # a remainder of >= 15 days counts as a month (monthly accrual)
    probation_months: int = 6         # uae: nothing before, then first_year_rate a month retroactively
    first_year_rate: float = 2.0      # uae: days a month during the first year of service
    norm_by_year: tuple = ()          # ((year, days), ...): the norm of particular years instead of days_per_year

    def norm(self, year: int) -> float:
        return dict(self.norm_by_year).get(int(year), self.days_per_year)


# The HR rules per office; config.json "vacation" may override any key (an office missing here gets the default).
BUILTIN_OFFICES = {
    "Дубай": {"accrual": "uae", "days_per_year": 30, "count": "calendar", "half_month": False},
    "Гонконг": {"accrual": "monthly", "days_per_year": 20, "count": "working", "days_per_year_by_year": {"2026": 21}},
}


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
        # an older config that only sets a formula keeps the formula model
        accrual = str(cfg.get("accrual", "formula" if "formula" in cfg else base.accrual))
        if accrual not in ACCRUALS:
            raise RuntimeError(f"config.json: {where}.accrual must be one of {', '.join(ACCRUALS)}.")
        count = str(cfg.get("count", base.count))
        if count not in COUNTS:
            raise RuntimeError(f"config.json: {where}.count must be \"calendar\" or \"working\".")
        try:
            half = bool(cfg.get("half_month", base.half_month))
            prob = int(cfg.get("probation_months", base.probation_months))
            fyr = float(cfg.get("first_year_rate", base.first_year_rate))
        except (TypeError, ValueError):
            raise RuntimeError(f"config.json: {where}: probation_months / first_year_rate must be numbers.") from None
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
        nby = cfg.get("days_per_year_by_year", None)
        if nby is None:
            norm_by_year = base.norm_by_year
        else:
            try:
                norm_by_year = tuple(sorted((int(y), float(d)) for y, d in dict(nby).items()))
            except (TypeError, ValueError):
                raise RuntimeError(f"config.json: {where}.days_per_year_by_year must be {{\"2026\": 21, ...}}.") from None
        return Rule(days, formula, year_start, accrual, count, half, prob, fyr, norm_by_year)

    default = make(raw, Rule(), "vacation")
    offices = {}
    cfg_offices = raw.get("offices") or {}
    for name, cfg in BUILTIN_OFFICES.items():
        if name not in cfg_offices:
            offices[name] = make(cfg, default, f"vacation.offices.{name} (встроенное правило)")
    for name, cfg in cfg_offices.items():
        if not isinstance(cfg, dict):
            raise RuntimeError(f"config.json: vacation.offices.{name} must be an object.")
        base = make(BUILTIN_OFFICES[name], default, name) if name in BUILTIN_OFFICES else default
        offices[str(name)] = make(cfg, base, f"vacation.offices.{name}")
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


def service_months(hire: date, until: date, half_month: bool) -> int:
    """Months of service from `hire` to `until` (both days inclusive): whole months, plus one when the remainder is
    15 days or more and `half_month` is on."""
    if until < hire:
        return 0
    m = full_months(hire, until)
    if half_month:
        anchor = _add_months(hire, m)
        if (until - anchor).days + 1 >= 15:
            m += 1
    return m


def _add_months(d: date, months: int) -> date:
    y, mo = divmod(d.month - 1 + months, 12)
    y += d.year
    mo += 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(y, mo, day)
        except ValueError:
            continue
    return date(y, mo, 28)


def accrued_curve(rule: Rule, months: int, per_year: float) -> float:
    """Days earned over `months` months of service since hire (lifetime curve)."""
    if rule.accrual == "uae":
        if months < rule.probation_months:
            return 0.0
        if months <= 12:
            return rule.first_year_rate * months
        return rule.first_year_rate * 12 + per_year / 12 * (months - 12)
    return per_year / 12 * months


def person_norm(rule: Rule, emp, year: int) -> float:
    """Vacation days a year of the person: their own norm from the HR card, else the office's norm of that year + extra."""
    own = getattr(emp, "vac_norm", None)
    if own is not None:
        return float(own)
    return rule.norm(year) + float(getattr(emp, "vac_extra", 0) or 0)


_LONG_AGO = 600  # months of service assumed for a person without a hire date


def accrual(rule: Rule, emp, year: int, ref: date) -> dict:
    """Earned days of the calendar `year`: for the whole year and up to `ref` (clamped into the year).
    Carry is NOT included. Returns {"year": .., "to_date": .., "months": months of service at ref, "rate": per month}."""
    per_year = person_norm(rule, emp, year)
    y0, y1 = date(year, 1, 1), date(year, 12, 31)
    r = min(max(ref, y0 - timedelta(days=1)), y1)
    hire = getattr(emp, "vac_from", None) or getattr(emp, "start_date", None)
    if hire is None:
        m0 = _LONG_AGO
        m1 = m0 + 12
        mr = m0 + (service_months(y0, r, rule.half_month) if r >= y0 else 0)
    else:
        m0 = service_months(hire, y0 - timedelta(days=1), rule.half_month)
        m1 = service_months(hire, y1, rule.half_month)
        mr = service_months(hire, r, rule.half_month)
    a0 = accrued_curve(rule, m0, per_year)
    return {"year": accrued_curve(rule, m1, per_year) - a0, "to_date": accrued_curve(rule, mr, per_year) - a0,
            "months": mr if hire is not None else None, "rate": per_year / 12}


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


def _working(office: str, day: date, holidays: set, moves: DayMoves) -> bool:
    return moves.workday(office, day) and day not in holidays


def compute_counters(
    employees: Iterable,
    marks: dict,
    holidays: dict,
    rules: Rules,
    today: date,
    asof: Optional[date] = None,
    year: Optional[int] = None,
    writeoffs: Iterable = (),
    moves: Optional[DayMoves] = None,
) -> dict[int, dict]:
    """employee_id -> counters. `marks`: {(employee_id, day): raw kind}; `holidays`: {office: {day, ...}}.
    `writeoffs`: {(employee_id, day)} of the written-off vacation days. `moves`: the offices' moved working days.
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
    wo_by_emp: dict[int, list[date]] = {}
    for eid, d in writeoffs:
        wo_by_emp.setdefault(eid, []).append(d)
    moves = DayMoves() if moves is None else moves
    out: dict[int, dict] = {}
    for e in employees:
        rule = rules.for_office(e.office)
        m = by_emp.get(e.id, {})
        hol = holidays.get(e.office, set())
        accruing = rule.accrual != "formula"
        if accruing:
            ys, ye = date(ref.year, 1, 1), date(ref.year, 12, 31)
        else:
            ys, ye = vacation_year(e.start_date, ref, rule.year_start)
        limit = ye if upto_all else min(ye, ref)
        working = rule.count == "working"
        vfrom = getattr(e, "vac_from", None) if accruing else None   # marks before the current contract are a picture only
        v = pv = td = v_to_ref = 0
        for d, kind in m.items():
            if ys <= d <= limit:
                if working and not _working(e.office, d, hol, moves):
                    continue
                if vfrom is not None and d < vfrom:
                    continue
                if kind == "vacation":
                    v += 1
                    if d <= ref:
                        v_to_ref += 1
                elif kind == "pv":
                    pv += 1
                elif kind == "pvw":
                    td += 1
        wo = wo_to_ref = 0
        for d in wo_by_emp.get(e.id, ()):
            if not ys <= d <= limit or m.get(d) in ("vacation", "pv", "pvw"):
                continue
            if (working and not _working(e.office, d, hol, moves)) or (vfrom is not None and d < vfrom):
                continue
            wo += 1
            wo_to_ref += d <= ref
        carry = float(getattr(e, "vac_carry", 0) or 0)
        if accruing:
            acc = accrual(rule, e, ref.year, ref)
            ent = carry + acc["year"]
            acc_to_date = carry + acc["to_date"]
            months, rate = acc["months"], acc["rate"]
        else:
            ent = entitlement(rule, e, ys, ye, ref)
            acc_to_date, months, rate = ent, None, None
        # SK and study leave: the calendar year of `ref`
        cy0, cy1 = date(ref.year, 1, 1), date(ref.year, 12, 31)
        cy_limit = cy1 if upto_all else min(cy1, ref)
        sk = sum(1 for d, k in m.items() if k == "sk" and cy0 <= d <= cy_limit and _working(e.office, d, hol, moves))
        sl = sum(1 for d, k in m.items() if k == "sl" and cy0 <= d <= cy_limit and _working(e.office, d, hol, moves))
        first = max(cy0, e.start_date) if e.start_date else cy0
        accrued = rules.study_per_month * min(12, full_months(first, min(ref, cy1)))
        out[e.id] = {
            "ys": ys.isoformat(), "ye": ye.isoformat(), "hire": bool(e.start_date and rule.year_start == "hire"),
            "ent": _fmt(ent), "v": v, "wo": wo, "pv": pv, "td": td,
            "rest": _fmt(ent - v - wo - pv - td),
            "mode": rule.accrual, "count": rule.count, "vfrom": vfrom.isoformat() if vfrom else None, "carry": _fmt(carry), "ref": ref.isoformat(),
            "acc": _fmt(acc_to_date), "bal": _fmt(acc_to_date - v_to_ref - wo_to_ref), "v_ref": v_to_ref, "wo_ref": wo_to_ref, "months": months,
            "rate": _fmt(rate) if rate is not None else None, "norm": _fmt(rate * 12) if rate is not None else None,
            "sk": sk, "sk_limit": _fmt(rules.sk_days), "sk_left": _fmt(rules.sk_days - sk),
            "sl_accr": _fmt(accrued), "sl": sl, "sl_left": _fmt(accrued - sl),
        }
    return out

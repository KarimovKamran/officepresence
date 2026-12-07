"""Порядок сотрудников по отделам внутри офиса — общий для календаря ассистентов и публичного календаря."""
from __future__ import annotations

# Legal, потом Corp, потом Admin; остальные отделы по алфавиту; без отдела — в конце.
DISPLAY_ORDER = ("Legal", "Corp", "Admin")


def is_legal(dep) -> bool:
    """Отдел Legal (без учёта регистра и пробелов). Всё остальное, в том числе пустой отдел, — Non-Legal."""
    return (dep or "").strip().lower() == "legal"


def legal_first(employees) -> list:
    """Сначала Legal, потом все остальные; порядок внутри каждой группы сохраняется."""
    employees = list(employees)
    return [e for e in employees if is_legal(e.dep)] + [e for e in employees if not is_legal(e.dep)]


def sort_by_department(employees):
    """Внутри каждого офиса — по отделам. Порядок офисов (по первому появлению) и людей внутри отдела
    сохраняется (сортировка устойчивая)."""
    rank = {d.lower(): i for i, d in enumerate(DISPLAY_ORDER)}
    office_pos: dict[str, int] = {}
    for e in employees:
        office_pos.setdefault(e.office, len(office_pos))

    def key(e):
        dep = (e.dep or "").strip()
        if not dep:
            return (office_pos[e.office], 2, 0, "")
        if dep.lower() in rank:
            return (office_pos[e.office], 0, rank[dep.lower()], "")
        return (office_pos[e.office], 1, 0, dep.lower())

    return sorted(employees, key=key)


def group_by_department(rows, dep_of=lambda r: r.get("dep", "")):
    """Rows (already in the wanted order) -> [{"dep": name or "", "rows": [...]}, ...]: Legal, Corp, Admin, the other departments
    alphabetically, people without a department last. The order of the rows inside a department is kept."""
    rank = {d.lower(): i for i, d in enumerate(DISPLAY_ORDER)}
    groups: dict[str, list] = {}
    for r in rows:
        groups.setdefault((dep_of(r) or "").strip(), []).append(r)

    def key(dep: str):
        if not dep:
            return (2, 0, "")
        if dep.lower() in rank:
            return (0, rank[dep.lower()], "")
        return (1, 0, dep.lower())

    return [{"dep": dep, "rows": groups[dep]} for dep in sorted(groups, key=key)]

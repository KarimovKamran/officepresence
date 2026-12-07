"""Выгрузка итогов опроса в Excel: те же итоги, что на странице «Опросы», только с настоящими диаграммами Excel.

Листы: «Итоги» (показатели, ответы по дням, по каждому вопросу таблица и диаграмма), «Ответы» (одна строка — один ответ,
фильтры), «Комментарии» (все свободные тексты в одном списке). Имени и адреса респондента в выгрузке нет: их нет и в базе.
"""
from __future__ import annotations

import io
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.legend import Legend
from openpyxl.chart.series import DataPoint
from openpyxl.formatting.rule import ColorScaleRule, DataBarRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from server.surveys import columns, summarize

GOLD, DARK, INK, MUTED, LINE = "C8A45A", "26262B", "17171B", "6B6B66", "DCDAD2"
TONE = {"b": "B3261E", "m": "D9A441", "g": "2E7D4F", "n": GOLD}
FREQ = ["B3261E", "E07B39", "E0B84A", "8DB67A", "2E7D4F"]       # a matrix of frequencies: often (bad) -> never (good)
PAIR = ["2E7D4F", "9A9A94", GOLD, "5B7FA6", "B3261E"]
FONT = "Calibri"
THIN = Side(style="thin", color=LINE)
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP = Alignment(wrap_text=True, vertical="top")
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
BAR_ROWS = 15                      # rows taken by a chart standing right of a table (7 cm high)


def _f(**kw):
    return Font(name=FONT, **kw)


def _put(ws, row: int, col: int, value, *, font=None, fill=None, align=None, border=None, fmt=None):
    """A cell. Texts are always stored as text: a comment that starts with "=" must never become a formula."""
    c = ws.cell(row=row, column=col)
    c.value = value
    if isinstance(value, str):
        c.data_type = "s"
    if font: c.font = font
    if fill: c.fill = PatternFill("solid", fgColor=fill)
    if align: c.alignment = align
    if border: c.border = border
    if fmt: c.number_format = fmt
    return c


def _head(ws, row: int, labels: list[str], col: int = 2):
    for i, t in enumerate(labels):
        _put(ws, row, col + i, t, font=_f(bold=True, color="FFFFFF", size=10), fill=DARK, align=CENTER if i else Alignment(vertical="center", wrap_text=True), border=BOX)


def _labels(ch, show_pct: bool = True):
    ch.dataLabels = DataLabelList()
    ch.dataLabels.showVal = True
    for k in ("showSerName", "showCatName", "showLegendKey", "showPercent"):
        setattr(ch.dataLabels, k, False)
    if show_pct:
        ch.dataLabels.numFmt = "0%"


def _axes(ch, *, pct: bool = True, horizontal: bool = True):
    ch.x_axis.delete = False                                   # without this newer Excel draws a chart with no axes
    ch.y_axis.delete = False
    ch.y_axis.majorGridlines = None
    ch.y_axis.number_format = "0%" if pct else "0.0"
    if horizontal:
        ch.x_axis.scaling.orientation = "maxMin"               # the first option on top, as in the table
        ch.y_axis.crosses = "max"                              # ... and the scale at the bottom, not above the first bar
    ch.legend = None


def _bar_chart(ws, title: str, first: int, last: int, tones: list[str]):
    """Horizontal bars: categories in column B, shares in column D (rows first..last)."""
    ch = BarChart()
    ch.type, ch.style, ch.title = "bar", 10, title
    ch.add_data(Reference(ws, min_col=4, min_row=first, max_row=last), titles_from_data=False)
    ch.set_categories(Reference(ws, min_col=2, min_row=first, max_row=last))
    s = ch.series[0]
    s.graphicalProperties.solidFill = GOLD
    for i, t in enumerate(tones):
        pt = DataPoint(idx=i)
        pt.graphicalProperties.solidFill = t
        s.dPt.append(pt)
    ch.gapWidth = 40
    _labels(ch)
    _axes(ch)
    ch.y_axis.scaling.min, ch.y_axis.scaling.max = 0, 1
    ch.width, ch.height = 17, 7
    return ch


def _add(ws, ch, anchor: str):
    """Puts the chart on the sheet. The title and the legend must not overlay the plot: Excel draws them over the data
    unless "overlay" is said to be false."""
    if ch.title is not None:
        ch.title.overlay = False
    if ch.legend is not None:
        ch.legend.overlay = False
    ws.add_chart(ch, anchor)


def _title_wrap(text: str, width: int = 70) -> str:
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def build(defn: dict, rows: list[dict], tz: ZoneInfo) -> bytes:
    R = summarize(defn, rows, tz)
    wb = Workbook()
    ws = wb.active
    ws.title = "Итоги"
    ws.sheet_view.showGridLines = False
    ws.sheet_properties.tabColor = GOLD
    for col, w in {"A": 4, "B": 52, "C": 12, "D": 12, "E": 12, "F": 12, "G": 12, "H": 12, "I": 12}.items():
        ws.column_dimensions[col].width = w

    _put(ws, 1, 2, defn["title"], font=_f(size=18, bold=True, color=INK))
    _put(ws, 2, 2, f"{defn.get('subtitle', '')} · выгрузка {datetime.now(tz):%d.%m.%Y %H:%M}", font=_f(size=10, color=MUTED))
    for c in range(2, 10):
        ws.cell(row=3, column=c).border = Border(top=Side(style="medium", color=GOLD))

    # ---- key figures
    r = 5
    _put(ws, r, 2, "Ключевые показатели", font=_f(size=13, bold=True, color=INK)); r += 1
    _head(ws, r, ["Показатель", "Значение"]); r += 1
    kpi_rows = [("Ответов получено", R["count"], "0"), ("Первый ответ", R["first"] or "—", None), ("Последний ответ", R["last"] or "—", None)]
    for label, val, fmt in kpi_rows:
        _put(ws, r, 2, label, font=_f(), border=BOX)
        _put(ws, r, 3, val, font=_f(bold=True), border=BOX, align=Alignment(horizontal="right"), fmt=fmt)
        if isinstance(val, str):
            ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=4)       # a date does not fit in one column
        r += 1
    k_first = r
    for k in R["kpis"]:
        _put(ws, r, 2, f"{k['label']} (среднее, из {k['max']})", font=_f(), border=BOX)
        _put(ws, r, 3, k["avg"] if k["avg"] is not None else "—", font=_f(bold=True), border=BOX, align=Alignment(horizontal="right"), fmt="0.00"); r += 1
    k_last = r - 1
    if R["kpis"] and R["count"]:
        ch = BarChart()
        ch.type, ch.style, ch.title = "bar", 10, "Средние оценки по вопросам 1–3 (из 5)"
        ch.add_data(Reference(ws, min_col=3, min_row=k_first, max_row=k_last), titles_from_data=False)
        ch.set_categories(Reference(ws, min_col=2, min_row=k_first, max_row=k_last))
        ch.series[0].graphicalProperties.solidFill = GOLD
        ch.gapWidth = 60
        _labels(ch, False); ch.dataLabels.numFmt = "0.00"
        _axes(ch, pct=False)
        ch.y_axis.scaling.min, ch.y_axis.scaling.max = 0, R["kpis"][0]["max"]
        ch.width, ch.height = 17, 6
        _add(ws, ch, "F5")
    r = max(r + 1, 19)

    # ---- answers per day
    if rows:
        per_day = Counter()
        for x in rows:
            try:
                per_day[datetime.fromisoformat(x["at"]).astimezone(tz).strftime("%d.%m.%Y")] += 1
            except ValueError:
                pass
        days = sorted(per_day, key=lambda d: datetime.strptime(d, "%d.%m.%Y"))
        _put(ws, r, 2, "Ответы по дням", font=_f(size=13, bold=True, color=INK)); r += 1
        _head(ws, r, ["Дата", "Ответов"]); r += 1
        d_first = r
        for d in days:
            _put(ws, r, 2, d, font=_f(), border=BOX)
            _put(ws, r, 3, per_day[d], font=_f(), border=BOX, align=Alignment(horizontal="right")); r += 1
        d_last = r - 1
        ch = BarChart()
        ch.type, ch.style, ch.title = "col", 10, "Ответы по дням"
        ch.add_data(Reference(ws, min_col=3, min_row=d_first, max_row=d_last), titles_from_data=False)
        ch.set_categories(Reference(ws, min_col=2, min_row=d_first, max_row=d_last))
        ch.series[0].graphicalProperties.solidFill = GOLD
        _labels(ch, False)
        _axes(ch, pct=False, horizontal=False)
        ch.y_axis.number_format = "0"
        ch.width, ch.height = 17, 6.5
        _add(ws, ch, f"F{d_first - 2}")
        r = max(r + 1, d_first - 2 + 14)

    if not R["count"]:
        _put(ws, r + 1, 2, "Ответов пока нет.", font=_f(color=MUTED))
    # ---- a vote for colleagues: the leader of each nomination
    if R["count"] and R["winners"]:
        _put(ws, r, 2, "Лидеры по номинациям", font=_f(size=13, bold=True, color=INK)); r += 1
        _head(ws, r, ["Номинация", "Лидер", "", "", "Голосов у лидера", "Всего голосов"])
        ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=5); r += 1
        for w in R["winners"]:
            names = ", ".join(w["names"]) + (" (поровну)" if len(w["names"]) > 1 else "") if w["names"] else "—"
            _put(ws, r, 2, f"{w['num']}. {w['label']}", font=_f(), border=BOX, align=WRAP)
            _put(ws, r, 3, names, font=_f(bold=True, color=INK), border=BOX, align=WRAP)
            ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=5)
            _put(ws, r, 6, w["votes"] or "—", font=_f(bold=True), border=BOX, align=Alignment(horizontal="center"))
            _put(ws, r, 7, w["n"], font=_f(), border=BOX, align=Alignment(horizontal="center"))
            if len(names) > 40:
                ws.row_dimensions[r].height = 30
            r += 1
        r += 1
    # ---- the questions, section by section
    for sec in R["sections"] if R["count"] else []:
        r += 1
        _put(ws, r, 2, f"{sec['n']}. {sec['title']}", font=_f(size=14, bold=True, color=INK))
        for c in range(2, 10):
            ws.cell(row=r, column=c).border = Border(bottom=Side(style="medium", color=GOLD))
        r += 1
        if sec["intro"]:
            _put(ws, r, 2, sec["intro"], font=_f(size=10, italic=True, color=MUTED), align=WRAP)
            ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=9); ws.row_dimensions[r].height = 30; r += 1
        for x in sec["qs"]:
            r += 1
            q = x["q"]
            _put(ws, r, 2, f"{x['num']}. {q['text']}", font=_f(size=11, bold=True, color=INK), align=WRAP)
            ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=9)
            ws.row_dimensions[r].height = 18 if len(q["text"]) < 105 else 34
            r += 1
            if q.get("note"):
                _put(ws, r, 2, q["note"], font=_f(size=9, color=MUTED), align=WRAP)
                ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=9); r += 1
            top = r
            kind = x["kind"]
            if kind in ("scale", "choice", "multi"):
                _head(ws, r, ["Вариант ответа", "Ответов", "Доля"]); r += 1
                first = r
                for b in x["bars"]:
                    _put(ws, r, 2, b["label"], font=_f(), border=BOX, align=WRAP)
                    _put(ws, r, 3, b["n"], font=_f(), border=BOX, align=Alignment(horizontal="center"))
                    _put(ws, r, 4, b["pct"] / 100, font=_f(bold=True), border=BOX, fmt="0%", align=Alignment(horizontal="center")); r += 1
                if not x["bars"]:                                       # a nomination nobody voted in yet: no rows, no range
                    _put(ws, r, 2, "Голосов пока нет.", font=_f(color=MUTED), border=BOX); r += 1
                last = r - 1
                if x["bars"]:
                    ws.conditional_formatting.add(f"D{first}:D{last}", DataBarRule(start_type="num", start_value=0, end_type="num", end_value=1, color=GOLD, showValue=True))
                base = "ответивших" if kind != "multi" else "ответивших (можно было выбрать несколько вариантов, доли считаются от числа ответивших)"
                _put(ws, r, 2, f"Всего {base}:", font=_f(size=9, color=MUTED), align=WRAP)
                _put(ws, r, 3, x["n"], font=_f(size=9, bold=True, color=MUTED), align=Alignment(horizontal="center"))
                if kind == "scale" and x["avg"] is not None:
                    r += 1
                    _put(ws, r, 2, "Среднее / медиана:", font=_f(size=9, color=MUTED))
                    _put(ws, r, 3, x["avg"], font=_f(size=9, bold=True, color=MUTED), fmt="0.00", align=Alignment(horizontal="center"))
                    _put(ws, r, 4, x["median"], font=_f(size=9, bold=True, color=MUTED), fmt="0.#", align=Alignment(horizontal="center"))
                r += 1
                rows_needed = BAR_ROWS
                if x["n"] and x["bars"]:
                    ch = _bar_chart(ws, _title_wrap(f"В{x['num']}. {q.get('short', '')}"), first, last, [TONE[b["tone"]] for b in x["bars"]])
                    if len(x["bars"]) > 8:                                  # a long list (a vote for colleagues): a taller chart
                        ch.height = 2.5 + 0.55 * len(x["bars"])
                        rows_needed = int(ch.height / 0.5) + 2
                    _add(ws, ch, f"F{top}")
                r = max(r, top + rows_needed)
                if x.get("others"):
                    _put(ws, r, 2, f"Свои варианты («другое»): {len(x['others'])} — на листе «Комментарии».", font=_f(size=9, color=MUTED)); r += 1
            elif kind == "matrix":
                heads = ["Строка"] + [c["label"] for c in x["cols"]] + (["Часто"] if x["has_hot"] else []) + ["Ответов"]
                _head(ws, r, heads); ws.row_dimensions[r].height = 42; r += 1
                first = r
                nc = len(x["cols"])
                for row in x["rows"]:
                    _put(ws, r, 2, row["label"], font=_f(), border=BOX, align=WRAP)
                    for i, c in enumerate(row["cells"]):
                        _put(ws, r, 3 + i, c["pct"] / 100, font=_f(), border=BOX, fmt="0%", align=Alignment(horizontal="center"))
                    col = 3 + nc
                    if x["has_hot"]:
                        _put(ws, r, col, row["hot_pct"] / 100, font=_f(bold=True), border=BOX, fmt="0%", align=Alignment(horizontal="center")); col += 1
                    _put(ws, r, col, row["n"], font=_f(color=MUTED), border=BOX, align=Alignment(horizontal="center")); r += 1
                last = r - 1
                hot_n = sum(1 for c in x["cols"] if c["hot"])
                for i, c in enumerate(x["cols"]):
                    L = get_column_letter(3 + i)
                    hi = "E57368" if c["hot"] else GOLD
                    ws.conditional_formatting.add(f"{L}{first}:{L}{last}", ColorScaleRule(start_type="num", start_value=0, start_color="FFFFFF", end_type="num", end_value=1, end_color=hi))
                if x["has_hot"]:
                    L = get_column_letter(3 + nc)
                    ws.conditional_formatting.add(f"{L}{first}:{L}{last}", DataBarRule(start_type="num", start_value=0, end_type="num", end_value=1, color="E57368", showValue=True))
                _put(ws, r, 2, f"Всего ответивших: {x['n']}. Доли считаются по каждой строке отдельно." + (" «Часто» = " + " + ".join(c["label"].lower() for c in x["cols"][:hot_n]) + "." if hot_n else ""), font=_f(size=9, color=MUTED), align=WRAP)
                ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=9); r += 2
                if x["n"]:
                    ch = BarChart()
                    ch.type, ch.grouping, ch.overlap, ch.style = "bar", "percentStacked", 100, 10
                    ch.title = _title_wrap(f"В{x['num']}. {q.get('short', '')}")
                    ch.add_data(Reference(ws, min_col=3, max_col=2 + nc, min_row=first - 1, max_row=last), titles_from_data=True)
                    ch.set_categories(Reference(ws, min_col=2, min_row=first, max_row=last))
                    pal = FREQ if (x["has_hot"] and nc == 5) else PAIR
                    for i, s in enumerate(ch.series):
                        s.graphicalProperties.solidFill = pal[i % len(pal)]
                    ch.gapWidth = 40
                    _axes(ch)
                    ch.y_axis.number_format = "0%"
                    ch.legend = Legend(); ch.legend.position = "b"
                    ch.width, ch.height = 25, max(7.0, 0.9 * len(x["rows"]) + 3.5)
                    _add(ws, ch, f"B{r}")
                    r += int(ch.height / 0.53) + 2
            else:                                              # text
                _put(ws, r, 2, f"Открытых ответов: {x['n']} — на листе «Комментарии».", font=_f(size=10, color=MUTED)); r += 1
            if kind != "text" and x["texts"]:
                _put(ws, r, 2, f"Уточнений: {len(x['texts'])} — на листе «Комментарии».", font=_f(size=9, color=MUTED)); r += 1
    ws.freeze_panes = "A4"
    ws.page_setup.orientation, ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = "landscape", 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    # ---- the answers
    wa = wb.create_sheet("Ответы")
    cols = columns(defn)
    wa.sheet_properties.tabColor = DARK
    _put(wa, 1, 1, "№", font=_f(bold=True, color="FFFFFF", size=10), fill=DARK, align=CENTER, border=BOX)
    _put(wa, 1, 2, "Дата (время офиса)", font=_f(bold=True, color="FFFFFF", size=10), fill=DARK, align=CENTER, border=BOX)
    for i, (h, _) in enumerate(cols):
        _put(wa, 1, 3 + i, h, font=_f(bold=True, color="FFFFFF", size=10), fill=DARK, align=CENTER, border=BOX)
    wa.row_dimensions[1].height = 64
    for n, x in enumerate(rows, 1):
        try:
            at = datetime.fromisoformat(x["at"]).astimezone(tz).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            at = x["at"]
        _put(wa, n + 1, 1, n, font=_f(color=MUTED), align=Alignment(vertical="top"))
        _put(wa, n + 1, 2, at, font=_f(), align=Alignment(vertical="top"))
        for i, (_, fn) in enumerate(cols):
            v = fn(x)
            _put(wa, n + 1, 3 + i, v if v != "" else None, font=_f(), align=WRAP)
    wa.column_dimensions["A"].width = 5
    wa.column_dimensions["B"].width = 17
    for i, (h, _) in enumerate(cols):
        wa.column_dimensions[get_column_letter(3 + i)].width = 18 if ("Частота" in h or "оценка" in h.lower()) else 34
    wa.freeze_panes = "C2"
    if rows:
        wa.auto_filter.ref = f"A1:{get_column_letter(2 + len(cols))}{len(rows) + 1}"

    # ---- the free texts
    wc = wb.create_sheet("Комментарии")
    wc.sheet_properties.tabColor = GOLD
    for i, (h, w) in enumerate([("№", 6), ("Вопрос", 38), ("Вид", 16), ("Дата", 17), ("Текст", 100)], 1):
        _put(wc, 1, i, h, font=_f(bold=True, color="FFFFFF", size=10), fill=DARK, align=CENTER, border=BOX)
        wc.column_dimensions[get_column_letter(i)].width = w
    n = 1
    for sec in R["sections"]:
        for x in sec["qs"]:
            q = x["q"]
            items = [("Ответ" if x["kind"] == "text" else "Уточнение", t) for t in x["texts"]] + [("Другое", t) for t in x.get("others", [])]
            for kind, t in items:
                n += 1
                _put(wc, n, 1, x["num"], font=_f(color=MUTED), align=Alignment(vertical="top", horizontal="center"))
                _put(wc, n, 2, q.get("short", q["text"]), font=_f(), align=WRAP)
                _put(wc, n, 3, kind, font=_f(color=MUTED), align=WRAP)
                _put(wc, n, 4, t["at"], font=_f(color=MUTED), align=WRAP)
                _put(wc, n, 5, t["text"], font=_f(), align=WRAP)
    wc.freeze_panes = "A2"
    if n > 1:
        wc.auto_filter.ref = f"A1:E{n}"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

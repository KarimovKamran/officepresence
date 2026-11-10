"""
The page "Наша команда" as a PDF file — the look of the presentation "Команда White Square": a slide-sized page (10.83 x 7.5 in) per section
(a long section goes on to the next page under the same title), the title of the section, the italic note "Только для внутреннего
использования", the logo, then the cards in ROWS (the lines of the page), centred: photo, name, position, practice, e-mail, phones, city.

Only what is on the published page goes into the file (build_view(public=True)): hidden cards and "only for HR" people are not there.
It needs the package reportlab (pip install reportlab); without it the buttons are not shown (available() is False).
The fonts (Cormorant Garamond for the titles, Liberation Sans for the cards) and the logo are in the program folder: nothing is downloaded.
"""
from __future__ import annotations

import hashlib
import io
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).parent
FONTS = HERE / "fonts"
LOGO = HERE / "static" / "logo_pdf.png"

PAGE_W, PAGE_H = 780.0, 540.0            # the slide of the presentation (9 906 000 x 6 858 000 EMU)
MARGIN_X = 40.0
HEAD_H = 74.0                            # title + the line under it
FOOT_H = 26.0
PER_ROW = 6
GAP_X = 12.0
GAP_Y = 13.0
CARD_W = (PAGE_W - 2 * MARGIN_X - (PER_ROW - 1) * GAP_X) / PER_ROW
PHOTO_W, PHOTO_H = 36.0, 45.0
INK = (0.043, 0.043, 0.043)
DIM = (0.40, 0.40, 0.40)
LINE = (0.80, 0.80, 0.80)


def available() -> bool:
    try:
        import reportlab  # noqa: F401
        return True
    except ImportError:
        return False


def signature(tree: list, day: str) -> str:
    """What the file depends on: every shown card (its fields, photo version, row) and the day written in the footer."""
    h = hashlib.sha1(day.encode())
    for block in tree:
        for part in [block] + block["children"]:
            h.update(part["section"].name.encode())
            for row in part["lines"]:
                h.update(b"|")
                for it in row:
                    m = it["m"]
                    h.update(repr((m.id, m.full_name, m.note, m.job_title, m.description, m.email, m.phone, m.messenger, it["city"], m.photo_ver)).encode())
    return h.hexdigest()


_CACHE: dict = {}          # {signature: bytes} - the last file only: the key changes with every edit and every day


def pdf_response(team, tree: list, tz_name: str = "Europe/Moscow"):
    """The Flask response with the file (cached while nothing on the page changes). Raises RuntimeError when reportlab is missing."""
    from flask import Response
    from zoneinfo import ZoneInfo
    if not available():
        raise RuntimeError("reportlab")
    try:
        now = datetime.now(ZoneInfo(tz_name))
    except Exception:
        now = datetime.now()
    sig = signature(tree, now.strftime("%Y-%m-%d"))
    data = _CACHE.get(sig)
    if data is None:
        def photo(member_id: int):
            got = team.get_photo(member_id)
            return got[0] if got else None
        data = build_team_pdf(tree, photo, now)
        _CACHE.clear()
        _CACHE[sig] = data
    resp = Response(data, mimetype="application/pdf")
    resp.headers["Content-Disposition"] = f'attachment; filename="WSP-team-{now.strftime("%Y-%m-%d")}.pdf"'
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _register_fonts() -> None:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    if "WSP-Serif" in pdfmetrics.getRegisteredFontNames():
        return
    pdfmetrics.registerFont(TTFont("WSP-Serif", str(FONTS / "CormorantGaramond-Medium.ttf")))
    pdfmetrics.registerFont(TTFont("WSP-SerifItalic", str(FONTS / "CormorantGaramond-MediumItalic.ttf")))
    pdfmetrics.registerFont(TTFont("WSP-Sans", str(FONTS / "LiberationSans-Regular.ttf")))
    pdfmetrics.registerFont(TTFont("WSP-SansBold", str(FONTS / "LiberationSans-Bold.ttf")))
    pdfmetrics.registerFontFamily("WSP-Sans", normal="WSP-Sans", bold="WSP-SansBold", italic="WSP-Sans", boldItalic="WSP-SansBold")


def _photo(blob: Optional[bytes]):
    """A reportlab image (cropped to the shape of the frame, top of the picture kept) or None."""
    if not blob:
        return None
    try:
        from PIL import Image
        from reportlab.lib.utils import ImageReader
        im = Image.open(io.BytesIO(blob))
        im.load()
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            back = Image.new("RGB", im.size, (255, 255, 255))
            back.paste(im, mask=im.split()[-1])
            im = back
        else:
            im = im.convert("RGB")
        w, h = im.size
        want = PHOTO_W / PHOTO_H
        if w / h > want:                                   # too wide: cut the sides
            nw = int(h * want)
            im = im.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
        else:                                              # too tall: keep the top (the face)
            im = im.crop((0, 0, w, int(w / want)))
        im.thumbnail((240, 300))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=86)
        out.seek(0)
        return ImageReader(out)
    except Exception:
        return None


class _Card:
    """One card: measured first (height), drawn later at a place."""

    def __init__(self, it: dict, photo, styles):
        from reportlab.platypus import Paragraph
        from xml.sax.saxutils import escape
        m = it["m"]
        self.it, self.photo = it, photo
        tw = CARD_W - PHOTO_W - 6
        name = escape(m.full_name) + (f' <font name="WSP-Sans" size="5.6" color="#666666">— {escape(m.note)}</font>' if m.note else "")
        self.name = Paragraph(name, styles["name"])
        self.title = Paragraph(escape(m.job_title), styles["title"]) if m.job_title else None
        self.desc = Paragraph(escape(m.description), styles["desc"]) if m.description else None
        contacts = []
        if m.email:
            contacts.append(f'<link href="mailto:{escape(m.email)}">{escape(m.email)}</link>')
        contacts += [escape(p) for p in m.phones]
        if m.messenger:
            contacts.append(escape(m.messenger))
        if it["city"]:
            contacts.append(escape(it["city"]))
        self.contacts = Paragraph("<br/>".join(contacts), styles["contacts"]) if contacts else None
        self.tw = tw
        self.wh = []                                       # heights of the parts
        self.h_name = self.name.wrap(tw, 1000)[1]
        self.h_title = self.title.wrap(tw, 1000)[1] if self.title else 0
        top = max(PHOTO_H, self.h_name + (2 + self.h_title if self.title else 0))
        self.top_h = top
        self.h_desc = self.desc.wrap(CARD_W, 1000)[1] if self.desc else 0
        self.h_contacts = self.contacts.wrap(CARD_W, 1000)[1] if self.contacts else 0
        self.height = 4 + top + (5 + self.h_desc if self.desc else 0) + (5 + self.h_contacts if self.contacts else 0)

    def draw(self, c, x: float, y_top: float) -> None:
        c.saveState()
        c.setStrokeColorRGB(*LINE)
        c.setLineWidth(0.6)
        c.line(x, y_top, x + CARD_W, y_top)                # the thin line over the card (as the corner mark of the slide)
        y = y_top - 4
        if self.photo is not None:
            c.drawImage(self.photo, x, y - PHOTO_H, PHOTO_W, PHOTO_H, mask=None)
        else:
            c.setFillColorRGB(0.93, 0.93, 0.93)
            c.rect(x, y - PHOTO_H, PHOTO_W, PHOTO_H, stroke=0, fill=1)
        tx = x + PHOTO_W + 6
        self.name.drawOn(c, tx, y - self.h_name)
        if self.title:
            self.title.drawOn(c, tx, y - self.h_name - 2 - self.h_title)
        y -= self.top_h
        if self.desc:
            y -= 5
            self.desc.drawOn(c, x, y - self.h_desc)
            y -= self.h_desc
        if self.contacts:
            y -= 5
            self.contacts.drawOn(c, x, y - self.h_contacts)
        c.restoreState()


def build_team_pdf(tree: list, get_photo: Callable[[int], Optional[bytes]], when: datetime, internal_note: str = "Только для внутреннего использования",
                   footer_note: str = "White Square Partners", date_label: str = "Актуально на", tag_for_loose: str = "Команда") -> bytes:
    """tree = build_view(..., public=True); get_photo(member_id) -> the stored picture or None."""
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas as rl_canvas

    _register_fonts()
    styles = {
        "name": ParagraphStyle("name", fontName="WSP-SansBold", fontSize=7.2, leading=8.4, textColor=INK),
        "title": ParagraphStyle("title", fontName="WSP-Sans", fontSize=6.2, leading=7.4, textColor=DIM),
        "desc": ParagraphStyle("desc", fontName="WSP-Sans", fontSize=5.6, leading=6.7, textColor=INK),
        "contacts": ParagraphStyle("contacts", fontName="WSP-Sans", fontSize=5.6, leading=6.8, textColor=DIM),
    }
    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=(PAGE_W, PAGE_H), pageCompression=1)
    c.setTitle("Наша команда — White Square Partners")
    c.setAuthor("White Square Partners")
    c.setSubject(internal_note)
    logo = ImageReader(str(LOGO)) if LOGO.is_file() else None
    state = {"page": 0, "y": 0.0, "title": ""}
    stamp = f"{footer_note} · {date_label} {when.strftime('%d.%m.%Y')}"

    def gradient_line(y: float, x0: float, x1: float, thick: float = 2.2) -> None:
        c.saveState()
        p = c.beginPath()
        p.rect(x0, y - thick / 2, x1 - x0, thick)
        c.clipPath(p, stroke=0, fill=0)
        from reportlab.lib.colors import Color
        c.linearGradient(x0, y, x1, y, (Color(0.54, 0.54, 0.54), Color(0.85, 0.85, 0.85), Color(1, 1, 1)), (0, 0.6, 1), extend=False)
        c.restoreState()

    def new_page(title: str) -> None:
        if state["page"]:
            c.showPage()
        state["page"] += 1
        state["title"] = title
        c.setFillColorRGB(*INK)
        c.setFont("WSP-Serif", 30)
        c.drawString(MARGIN_X, PAGE_H - 52, title)
        c.setFont("WSP-SerifItalic", 14)
        c.setFillColorRGB(*DIM)
        c.drawRightString(PAGE_W - MARGIN_X, PAGE_H - 56, internal_note)
        if logo is not None:
            lh = 30.0
            lw = lh * 1059 / 1080
            c.drawImage(logo, PAGE_W - MARGIN_X - lw, PAGE_H - 8 - lh, lw, lh, mask="auto")
        gradient_line(PAGE_H - 62, MARGIN_X, PAGE_W - MARGIN_X)
        c.setFont("WSP-Sans", 6)
        c.setFillColorRGB(*DIM)
        c.drawString(MARGIN_X, 14, stamp)
        c.drawRightString(PAGE_W - MARGIN_X, 14, str(state["page"]))
        state["y"] = PAGE_H - HEAD_H - 12

    def room(h: float) -> bool:
        return state["y"] - h >= FOOT_H

    def sub_heading(text: str) -> float:
        """A heading of a sub-section ("Sales", "HR") inside the page; returns its height."""
        y = state["y"]
        c.setFont("WSP-Serif", 20)
        c.setFillColorRGB(*INK)
        c.drawString(MARGIN_X, y - 18, text)
        gradient_line(y - 25, MARGIN_X, PAGE_W - MARGIN_X, 1.6)
        return 34.0

    def draw_part(part: dict, top_title: str, heading: Optional[str]) -> None:
        cards_rows = []
        for row in part["lines"]:
            for i in range(0, len(row), PER_ROW):          # a row longer than the page holds goes on in a second one
                cards_rows.append([_Card(it, _photo(get_photo(it["m"].id)), styles) for it in row[i:i + PER_ROW]])
        headed = heading is None                            # the heading of a sub-section is drawn once, before its first row
        for cards in cards_rows:
            h = max(cd.height for cd in cards)
            if not room(h + (0 if headed else 38)):
                new_page(top_title)
            if not headed:
                if state["y"] < PAGE_H - HEAD_H - 20:         # not at the top of a page: a little air above the heading
                    state["y"] -= 8
                state["y"] -= sub_heading(heading) + 4
                headed = True
            total_w = len(cards) * CARD_W + (len(cards) - 1) * GAP_X
            x = (PAGE_W - total_w) / 2
            for cd in cards:
                cd.draw(c, x, state["y"])
                x += CARD_W + GAP_X
            state["y"] -= h + GAP_Y

    for block in tree:
        title = block["section"].name or tag_for_loose
        new_page(title)
        if block["lines"]:
            draw_part(block, title, None)
        for child in block["children"]:
            if not child["lines"]:
                continue
            draw_part(child, title, child["section"].name)
    if not state["page"]:
        new_page(tag_for_loose)
    c.showPage()
    c.save()
    return buf.getvalue()

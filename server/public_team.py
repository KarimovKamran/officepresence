"""
/public/team — the published "Наша команда" page: photo, name, position, practice and contacts of every card the editors
(admin, HR, assistant of all offices — see server/team.py) left switched on. It needs NO login (config "public_team",
"enabled": false switches the page off: 404), it is GET only and nothing on it can change data.

It is live: it reads the same tables as the editor on every request. A card is NOT sent when it is switched off
("Показывать на опубликованной странице"), or when it is linked to a person of the employee list who is hidden / deleted.
The page says "Только для внутреннего использования" and asks search engines not to index it.

/public/team/contacts.vcf — the same cards as ONE vCard file (every person who is on the published page and has an e-mail or a
phone); the QR code in the page header (server/qr.py, no extra package) opens it, so a phone can add the whole team at once.
Optional config: "public_team": {"base_url": "https://office.example.com"} — the address put into the QR code (default: the
address the page was opened by).
"""
from __future__ import annotations

from flask import Response, abort, make_response, render_template, request

from server.qr import qr_svg
from server.team import TeamStore, build_view

COMPANY = "White Square Partners"


def _esc(value: str) -> str:
    """vCard 3.0 text escaping."""
    return (value.replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
            .replace(",", "\\,").replace(";", "\\;"))


def _fold(line: str) -> str:
    """RFC 6350/2425 line folding: at most 75 bytes per line, continuation lines start with a space, UTF-8 is never cut."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts, cur, size, limit = [], "", 0, 75
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > limit:
            parts.append(cur)
            cur, size, limit = "", 0, 74
        cur += ch
        size += n
    parts.append(cur)
    return "\r\n ".join(parts)


def build_vcards(tree: list[dict]) -> tuple[str, int]:
    """(the text of the .vcf file, how many people are in it) for the published-page tree of build_view(public=True)."""
    out: list[str] = []
    count = 0
    seen: set = set()
    groups = []
    for block in tree:
        groups.append((block["section"].name, block["members"]))
        for child in block["children"]:
            groups.append((child["section"].name, child["members"]))
    for dep, items in groups:
        for it in items:
            m = it["m"]
            phones = m.phones
            if m.id in seen or not (m.email or phones or m.messenger):
                continue
            seen.add(m.id)
            words = m.full_name.split()
            family, given = (words[-1], " ".join(words[:-1])) if len(words) > 1 else (m.full_name, "")
            lines = ["BEGIN:VCARD", "VERSION:3.0", f"UID:urn:wsp-team:{m.id}",
                     f"N:{_esc(family)};{_esc(given)};;;", f"FN:{_esc(m.full_name)}",
                     f"ORG:{_esc(COMPANY)}" + (f";{_esc(dep)}" if dep else "")]
            if m.job_title:
                lines.append(f"TITLE:{_esc(m.job_title)}")
            for p in phones:
                lines.append(f"TEL;TYPE=WORK,VOICE:{_esc(p)}")
            if m.email:
                lines.append(f"EMAIL;TYPE=INTERNET,WORK:{_esc(m.email)}")
            if it["city"]:
                lines.append(f"ADR;TYPE=WORK:;;;{_esc(it['city'])};;;")
            note = " | ".join(x for x in (m.description, m.messenger) if x)
            if note:
                lines.append(f"NOTE:{_esc(note)}")
            lines.append("END:VCARD")
            out.extend(_fold(x) for x in lines)
            count += 1
    return "".join(x + "\r\n" for x in out), count


def register_public_team(app, *, settings, store, team: TeamStore) -> None:
    cfg = getattr(settings, "public_team", None) or {"enabled": True}
    if not cfg["enabled"]:
        return  # the routes do not exist (404)

    def emp_map() -> dict:
        return {e.id: e for e in store.list_employees(include_inactive=True, include_hr_only=True)}

    @app.get("/public/team")
    def public_team():
        tree = build_view(team, emp_map(), public=True)
        base = (cfg.get("base_url") or request.host_url).rstrip("/")
        vcf_url = base + "/public/team/contacts.vcf"
        _text, contacts = build_vcards(tree)
        resp = make_response(render_template("public_team.html", tree=tree, total=sum(
            len(b["members"]) + sum(len(c["members"]) for c in b["children"]) for b in tree),
            qr_svg=qr_svg(vcf_url), contacts=contacts, vcf_url=vcf_url))
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    @app.get("/public/team/contacts.vcf")
    def public_team_vcf():
        text, _count = build_vcards(build_view(team, emp_map(), public=True))
        resp = Response(text.encode("utf-8"), mimetype="text/vcard")
        resp.headers["Content-Type"] = "text/vcard; charset=utf-8"
        resp.headers["Content-Disposition"] = 'attachment; filename="WSP-team-contacts.vcf"'
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    @app.get("/public/team/photo/<int:member_id>")
    def public_team_photo(member_id: int):
        # only the photo of a card that is on the published page
        m = team.get_member(member_id)
        if m is None or not (m.locked or m.show_public):
            abort(404)
        if m.employee_id and not m.locked:
            emp = emp_map().get(m.employee_id)
            if emp is not None and emp.hr_only:
                abort(404)
        photo = team.get_photo(member_id)
        if photo is None:
            abort(404)
        blob, mime, _ver = photo
        resp = Response(blob, mimetype=mime)
        resp.headers["Cache-Control"] = "public, max-age=86400"   # the URL carries ?v=<photo version>
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

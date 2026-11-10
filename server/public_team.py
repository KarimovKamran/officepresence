"""
/public/team — the published "Наша команда" page: photo, name, position, practice and contacts of every card the editors
(admin, HR, assistant of all offices — see server/team.py) left switched on. It needs NO login (config "public_team",
"enabled": false switches the page off: 404), it is GET only and nothing on it can change data.

It is live: it reads the same tables as the editor on every request. A card is NOT sent when it is switched off
("Показывать на опубликованной странице"), or when it is linked to a person of the employee list who is hidden / deleted.
The page says "Только для внутреннего использования" and asks search engines not to index it.

/public/team/contacts.vcf — the same cards as ONE vCard file (every person who is on the published page and has an e-mail or a
phone); the QR code in the page header (server/qr.py, no extra package) opens it, so a phone can add the whole team at once.
Optional config: "public_team": {"base_url": "http://10.77.3.55:8080"} — the address put into the QR code. Phones in this network
cannot resolve the server NAME (DNS), so the QR must carry an IP: without "base_url" the server resolves the name the page was opened
by into its IP itself (loopback / unresolvable names are left as they are); an explicit "base_url" always wins.

/public/team/qr/<id>.svg — the personal QR of one card (shown at the bottom of the enlarged card): a vCard of that person with
everything inside the code, so scanning it works without any network at all.
"""
from __future__ import annotations

import hashlib
import ipaddress
import socket
import time

from flask import Response, abort, make_response, render_template, request

from server.qr import qr_svg
from server.team import TeamStore, build_view
from server.team_pdf import available as pdf_available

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


def member_vcard(m) -> str:
    """The vCard of ONE card for its personal QR code: compact (a short code is easier to scan from a screen) — name, company, job
    title, phones, e-mail. "" when the card has no e-mail and no phone."""
    phones = m.phones
    if not (m.email or phones):
        return ""
    words = m.full_name.split()
    family, given = (words[-1], " ".join(words[:-1])) if len(words) > 1 else (m.full_name, "")
    lines = ["BEGIN:VCARD", "VERSION:3.0", f"N:{_esc(family)};{_esc(given)};;;", f"FN:{_esc(m.full_name)}", f"ORG:{_esc(COMPANY)}"]
    if m.job_title:
        lines.append(f"TITLE:{_esc(m.job_title)}")
    lines += [f"TEL;TYPE=WORK:{_esc(p)}" for p in phones]
    if m.email:
        lines.append(f"EMAIL:{_esc(m.email)}")
    lines.append("END:VCARD")
    return "\n".join(lines)


_ip_cache: dict = {}
_IP_TTL = 600.0


def qr_base_url(cfg: dict, req) -> str:
    """The address the QR code of the page points to (no trailing slash): "base_url" of the config; else the address of the request
    with the host NAME replaced by its IP (mobile devices of the network cannot resolve the server name)."""
    if cfg.get("base_url"):
        return cfg["base_url"]
    host = req.host
    if host.startswith("["):                                   # an IPv6 literal: leave it
        return req.host_url.rstrip("/")
    name, _, port = host.partition(":")
    try:
        ipaddress.ip_address(name)
        return req.host_url.rstrip("/")                        # already an IP
    except ValueError:
        pass
    now = time.monotonic()
    hit = _ip_cache.get(name)
    if hit is None or now - hit[0] > _IP_TTL:
        try:
            ip = socket.gethostbyname(name)
            addr = ipaddress.ip_address(ip)
            if addr.is_loopback or addr.is_unspecified or addr.is_link_local:
                ip = ""
        except (OSError, ValueError):
            ip = ""
        hit = _ip_cache[name] = (now, ip)
    if not hit[1]:
        return req.host_url.rstrip("/")
    return f"{req.scheme}://{hit[1]}" + (f":{port}" if port else "")


def register_public_team(app, *, settings, store, team: TeamStore) -> None:
    cfg = getattr(settings, "public_team", None) or {"enabled": True}
    if not cfg["enabled"]:
        return  # the routes do not exist (404)

    def emp_map() -> dict:
        return {e.id: e for e in store.list_employees(include_inactive=True, include_hr_only=True)}

    @app.get("/public/team")
    def public_team():
        tree = build_view(team, emp_map(), public=True)
        vcf_url = qr_base_url(cfg, request).rstrip("/") + "/public/team/contacts.vcf"
        _text, contacts = build_vcards(tree)
        items = [it for b in tree for it in b["members"] + [x for c in b["children"] for x in c["members"]]]
        qr_ver = {}                       # id -> version of the personal QR (changes with the card; goes into the image URL)
        for it in items:
            card = member_vcard(it["m"])
            if card:
                qr_ver[it["m"].id] = hashlib.sha1(card.encode("utf-8")).hexdigest()[:8]
        resp = make_response(render_template("public_team.html", tree=tree, total=len(items),
                                             qr_svg=qr_svg(vcf_url), contacts=contacts, vcf_url=vcf_url, qr_ver=qr_ver,
                                             pdf_ok=pdf_available()))
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    @app.get("/public/team/download.pdf")
    def public_team_pdf():
        from server import team_pdf as tp
        try:
            resp = tp.pdf_response(team, build_view(team, emp_map(), public=True), getattr(settings, "timezone", "Europe/Moscow"))
        except RuntimeError:
            abort(404)                       # no reportlab on the server: there is no file (the button is not shown either)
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

    def published_member(member_id: int):
        """The card, if it is on the published page (else 404): the same rule as build_view(public=True)."""
        m = team.get_member(member_id)
        if m is None or not (m.locked or m.show_public):
            abort(404)
        if m.employee_id and not m.locked:
            emp = emp_map().get(m.employee_id)
            if emp is not None and emp.hr_only:
                abort(404)
        return m

    @app.get("/public/team/qr/<int:member_id>.svg")
    def public_team_qr(member_id: int):
        card = member_vcard(published_member(member_id))
        if not card:
            abort(404)
        resp = Response(qr_svg(card, border=1, error="l", encoding="utf-8"), mimetype="image/svg+xml")
        resp.headers["Cache-Control"] = "public, max-age=86400"   # the URL carries ?v=<hash of the vCard>
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

    @app.get("/public/team/photo/<int:member_id>")
    def public_team_photo(member_id: int):
        # only the photo of a card that is on the published page
        published_member(member_id)
        photo = team.get_photo(member_id)
        if photo is None:
            abort(404)
        blob, mime, _ver = photo
        resp = Response(blob, mimetype=mime)
        resp.headers["Cache-Control"] = "public, max-age=86400"   # the URL carries ?v=<photo version>
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

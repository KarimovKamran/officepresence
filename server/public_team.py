"""
/public/team — the published "Наша команда" page: photo, name, position, practice and contacts of every card the editors
(admin, HR, assistant of all offices — see server/team.py) left switched on. It needs NO login (config "public_team",
"enabled": false switches the page off: 404), it is GET only and nothing on it can change data.

It is live: it reads the same tables as the editor on every request. A card is NOT sent when it is switched off
("Показывать на опубликованной странице"), or when it is linked to a person of the employee list who is hidden / deleted.
The page says "Только для внутреннего использования" and asks search engines not to index it.
"""
from __future__ import annotations

from flask import Response, abort, make_response, render_template

from server.team import TeamStore, build_view


def register_public_team(app, *, settings, store, team: TeamStore) -> None:
    cfg = getattr(settings, "public_team", None) or {"enabled": True}
    if not cfg["enabled"]:
        return  # the routes do not exist (404)

    def emp_map() -> dict:
        return {e.id: e for e in store.list_employees(include_inactive=True, include_hr_only=True)}

    @app.get("/public/team")
    def public_team():
        tree = build_view(team, emp_map(), public=True)
        resp = make_response(render_template("public_team.html", tree=tree, total=sum(
            len(b["members"]) + sum(len(c["members"]) for c in b["children"]) for b in tree)))
        resp.headers["Cache-Control"] = "no-store"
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

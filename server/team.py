"""
"Наша команда" — the team directory (photo, name, position, practice description, contacts) of the firm.

Two faces:
  /team             the EDITOR (login): admin, the HR role, an assistant of ALL offices and an assistant limited only to the
                    offices of config public_team.editor_offices (default Москва) can see and change it;
                    an assistant of any other office cannot open it at all (403, no menu link);
  /public/team      the published page for everybody who reaches the web port (no login), see server/public_team.py.
                    It is live: whatever the editors save is there at once, a card with "show on the published page"
                    switched off is not sent to it.

The data lives in the same SQLite file as everything else (tables team_sections / team_members; the photos are
stored in the database too, so a backup of the database is a backup of the team page). The very first start can be filled
from the presentation "Команда White Square 23.10.2026" (server/team_seed/): the button "Загрузить из презентации".

A card may be linked to a person of the "Сотрудники" list (attendance). A linked card shows the OFFICE of that person as its
city and disappears from the published page when the person is hidden / deleted / "HR only" there (a person who left).
"""
from __future__ import annotations

import io
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from flask import Response, abort, current_app, flash, redirect, render_template, request, session, url_for

from server.i18n import t

SEED_DIR = Path(__file__).with_name("team_seed")
MAX_PHOTO_UPLOAD = 8 * 1024 * 1024      # what a browser may send
MAX_PHOTO_RAW = 1536 * 1024             # stored as it is (no Pillow on the server) up to this size
REQUIRED_MEMBER = "Михаил Суворов"        # locked in the first filling and in older databases
PHOTO_SIDE = 480                        # a photo is shrunk to this many pixels (needs Pillow)
_FIELD_LIMITS = {"full_name": 120, "note": 60, "job_title": 160, "description": 1200, "email": 120, "phone": 160, "messenger": 80, "city": 60}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class TeamError(Exception):
    """A user mistake; .code is turned into a translated message by the web layer."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Section:
    id: int
    name: str
    parent_id: Optional[int]
    sort_order: int


_TWO_NUMBERS = re.compile(r"^(\d{3} \d{2} \d{3} \d{2} \d{2}) (7 \d{3} \d{3} \d{2} \d{2})$")   # two numbers glued into one line (found in the presentation)


def normalize_phones(text: str) -> str:
    """One number per line, a "+" before every number written in international form (the line starts with a digit):
    "971 50 107 00 48" -> "+971 50 107 00 48". Lines that start with anything else ("+7 ...", "(495) ...", an extension note) are left as they are."""
    out = []
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        m = _TWO_NUMBERS.match(line)
        for part in (m.groups() if m else (line,)):
            out.append("+" + part if part[0].isdigit() else part)
    return "\n".join(out)


@dataclass
class Member:
    id: int
    full_name: str
    note: str
    job_title: str
    description: str
    email: str
    phone: str
    messenger: str
    city: str
    section_id: Optional[int]
    sort_order: int
    show_public: bool
    employee_id: Optional[int]
    photo_ver: int
    has_photo: bool
    locked: bool = False   # an obligatory member: always on the published page, cannot be hidden or deleted

    @property
    def phones(self) -> list[str]:
        return normalize_phones(self.phone).splitlines()


def _name_key(name: str) -> frozenset:
    """"Иванов Иван" and "Иван Иванов (в декрете)" are the same person: the set of words, ё = е."""
    text = re.sub(r"\([^)]*\)", " ", (name or "").lower().replace("ё", "е"))
    return frozenset(w for w in re.split(r"[^\w]+", text) if w)


def _sniff_image(blob: bytes) -> Optional[str]:
    if blob[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return "image/webp"
    return None


def prepare_photo(blob: bytes) -> tuple[bytes, str]:
    """(bytes, mime) ready to be stored. With Pillow the picture is shrunk to PHOTO_SIDE and turned into WebP (keeps a
    transparent background); without it only a small JPEG/PNG/WebP is accepted as it is."""
    mime = _sniff_image(blob)
    if mime is None:
        raise TeamError("photo-format")
    try:
        from PIL import Image, ImageOps
    except ImportError:
        if len(blob) > MAX_PHOTO_RAW:
            raise TeamError("photo-big")
        return blob, mime
    try:
        im = Image.open(io.BytesIO(blob))
        im = ImageOps.exif_transpose(im)
        im.load()
    except Exception:
        raise TeamError("photo-format")
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA" if "A" in im.mode or "transparency" in im.info else "RGB")
    im.thumbnail((PHOTO_SIDE, PHOTO_SIDE))
    out = io.BytesIO()
    im.save(out, "WEBP", quality=82, method=4)
    return out.getvalue(), "image/webp"


class TeamStore:
    def __init__(self, db_path: str):
        self._db_path = db_path
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _ensure_schema(self) -> None:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS team_sections (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    name       TEXT    NOT NULL,
                    parent_id  INTEGER,
                    sort_order INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS team_members (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    full_name   TEXT    NOT NULL,
                    note        TEXT    NOT NULL DEFAULT '',
                    job_title   TEXT    NOT NULL DEFAULT '',
                    description TEXT    NOT NULL DEFAULT '',
                    email       TEXT    NOT NULL DEFAULT '',
                    phone       TEXT    NOT NULL DEFAULT '',
                    messenger   TEXT    NOT NULL DEFAULT '',
                    city        TEXT    NOT NULL DEFAULT '',
                    section_id  INTEGER,
                    sort_order  INTEGER NOT NULL DEFAULT 0,
                    show_public INTEGER NOT NULL DEFAULT 1,
                    employee_id INTEGER,
                    photo       BLOB,
                    photo_mime  TEXT    NOT NULL DEFAULT '',
                    photo_ver   INTEGER NOT NULL DEFAULT 0,
                    updated_by  TEXT    NOT NULL DEFAULT '',
                    updated_at  TEXT    NOT NULL DEFAULT ''
                );
                """
            )
            # v5.20.2: "locked" = an obligatory card (Михаил Суворов). Older databases get the column and the lock on him.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(team_members)")}
            if "locked" not in cols:
                conn.execute("ALTER TABLE team_members ADD COLUMN locked INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE team_members SET locked = 1, show_public = 1 WHERE full_name = ?", (REQUIRED_MEMBER,))
            # v5.23: every phone number starts with "+" (older databases are brought to it once; the editor does it on save)
            for r in conn.execute("SELECT id, phone FROM team_members").fetchall():
                fixed = normalize_phones(r["phone"])
                if fixed != r["phone"]:
                    conn.execute("UPDATE team_members SET phone = ? WHERE id = ?", (fixed, r["id"]))

    # ------------------------------------------------------------------ sections
    @staticmethod
    def _section(r) -> Section:
        return Section(r["id"], r["name"], r["parent_id"], r["sort_order"])

    def list_sections(self) -> list[Section]:
        with self._connect() as conn:
            return [self._section(r) for r in conn.execute("SELECT * FROM team_sections ORDER BY sort_order, id")]

    def section_tree(self) -> list[tuple[Section, list[Section]]]:
        """[(top-level section, [its sub-sections])] in order; a section whose parent is gone is shown as a top-level one."""
        sections = self.list_sections()
        ids = {s.id for s in sections}
        tops = [s for s in sections if s.parent_id is None or s.parent_id not in ids]
        return [(s, [c for c in sections if c.parent_id == s.id]) for s in tops]

    def get_section(self, section_id: int) -> Optional[Section]:
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM team_sections WHERE id = ?", (section_id,)).fetchone()
        return self._section(r) if r else None

    def add_section(self, name: str, parent_id: Optional[int] = None) -> int:
        name = " ".join((name or "").split())[:80]
        if not name:
            raise TeamError("section-name")
        if parent_id is not None:
            parent = self.get_section(parent_id)
            if parent is None:
                raise TeamError("section-missing")
            if parent.parent_id is not None:
                raise TeamError("section-depth")
        with self._connect() as conn:
            top = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM team_sections").fetchone()[0]
            cur = conn.execute("INSERT INTO team_sections (name, parent_id, sort_order) VALUES (?, ?, ?)", (name, parent_id, top + 10))
            return cur.lastrowid

    def update_section(self, section_id: int, name: str, parent_id: Optional[int], sort_order: int) -> None:
        name = " ".join((name or "").split())[:80]
        if not name:
            raise TeamError("section-name")
        sec = self.get_section(section_id)
        if sec is None:
            raise TeamError("section-missing")
        if parent_id is not None:
            parent = self.get_section(parent_id)
            if parent is None or parent_id == section_id:
                raise TeamError("section-missing")
            if parent.parent_id is not None or any(c.parent_id == section_id for c in self.list_sections()):
                raise TeamError("section-depth")
        with self._connect() as conn:
            conn.execute("UPDATE team_sections SET name = ?, parent_id = ?, sort_order = ? WHERE id = ?", (name, parent_id, sort_order, section_id))

    def delete_section(self, section_id: int) -> None:
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM team_members WHERE section_id = ? LIMIT 1", (section_id,)).fetchone() or conn.execute(
                "SELECT 1 FROM team_sections WHERE parent_id = ? LIMIT 1", (section_id,)
            ).fetchone():
                raise TeamError("section-busy")
            conn.execute("DELETE FROM team_sections WHERE id = ?", (section_id,))

    # ------------------------------------------------------------------ members
    @staticmethod
    def _member(r) -> Member:
        return Member(
            id=r["id"], full_name=r["full_name"], note=r["note"], job_title=r["job_title"], description=r["description"],
            email=r["email"], phone=r["phone"], messenger=r["messenger"], city=r["city"], section_id=r["section_id"],
            sort_order=r["sort_order"], show_public=bool(r["show_public"]), employee_id=r["employee_id"],
            photo_ver=r["photo_ver"], has_photo=bool(r["photo_mime"]), locked=bool(r["locked"]),
        )

    _COLS = "id, full_name, note, job_title, description, email, phone, messenger, city, section_id, sort_order, show_public, employee_id, photo_ver, photo_mime, locked"

    def list_members(self) -> list[Member]:
        with self._connect() as conn:
            return [self._member(r) for r in conn.execute(f"SELECT {self._COLS} FROM team_members ORDER BY sort_order, id")]

    def get_member(self, member_id: int) -> Optional[Member]:
        with self._connect() as conn:
            r = conn.execute(f"SELECT {self._COLS} FROM team_members WHERE id = ?", (member_id,)).fetchone()
        return self._member(r) if r else None

    def count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM team_members").fetchone()[0]

    @staticmethod
    def clean_fields(form: dict) -> dict:
        out = {}
        for key, limit in _FIELD_LIMITS.items():
            raw = str(form.get(key) or "")
            if key in ("description",):
                value = " ".join(raw.split())
            elif key == "phone":
                value = normalize_phones(raw)
            else:
                value = " ".join(raw.split())
            if len(value) > limit:
                raise TeamError("too-long")
            out[key] = value
        if not out["full_name"]:
            raise TeamError("name")
        if out["email"] and not _EMAIL.match(out["email"]):
            raise TeamError("email")
        return out

    def add_member(self, fields: dict, section_id: Optional[int], show_public: bool, employee_id: Optional[int], user: str) -> int:
        if section_id is not None and self.get_section(section_id) is None:
            raise TeamError("section-missing")
        with self._connect() as conn:
            top = conn.execute("SELECT COALESCE(MAX(sort_order), 0) FROM team_members").fetchone()[0]
            cur = conn.execute(
                "INSERT INTO team_members (full_name, note, job_title, description, email, phone, messenger, city, section_id, sort_order,"
                " show_public, employee_id, updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (fields["full_name"], fields["note"], fields["job_title"], fields["description"], fields["email"], fields["phone"],
                 fields["messenger"], fields["city"], section_id, top + 10, int(show_public), employee_id, user, _now()),
            )
            return cur.lastrowid

    def update_member(self, member_id: int, fields: dict, section_id: Optional[int], sort_order: int, show_public: bool,
                      employee_id: Optional[int], user: str) -> None:
        if section_id is not None and self.get_section(section_id) is None:
            raise TeamError("section-missing")
        with self._connect() as conn:
            conn.execute(
                "UPDATE team_members SET full_name = ?, note = ?, job_title = ?, description = ?, email = ?, phone = ?, messenger = ?, city = ?,"
                " section_id = ?, sort_order = ?, show_public = ?, employee_id = ?, updated_by = ?, updated_at = ? WHERE id = ?",
                (fields["full_name"], fields["note"], fields["job_title"], fields["description"], fields["email"], fields["phone"],
                 fields["messenger"], fields["city"], section_id, sort_order, int(show_public), employee_id, user, _now(), member_id),
            )

    def set_locked(self, member_id: int, locked: bool) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE team_members SET locked = ?, show_public = CASE WHEN ? THEN 1 ELSE show_public END WHERE id = ?",
                         (int(locked), int(locked), member_id))

    def delete_member(self, member_id: int) -> None:
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM team_members WHERE id = ? AND locked = 1", (member_id,)).fetchone():
                raise TeamError("locked")
            conn.execute("DELETE FROM team_members WHERE id = ?", (member_id,))

    def set_employee(self, member_id: int, employee_id: Optional[int]) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE team_members SET employee_id = ? WHERE id = ?", (employee_id, member_id))

    def move_member(self, member_id: int, direction: int) -> bool:
        """Swap the place with the neighbour of the same section (direction -1 = up / earlier, +1 = down)."""
        with self._connect() as conn:
            row = conn.execute("SELECT id, section_id FROM team_members WHERE id = ?", (member_id,)).fetchone()
            if row is None:
                return False
            peers = [r["id"] for r in conn.execute(
                "SELECT id FROM team_members WHERE section_id IS ? ORDER BY sort_order, id", (row["section_id"],))]
            i = peers.index(member_id)
            j = i + direction
            if j < 0 or j >= len(peers):
                return False
            peers[i], peers[j] = peers[j], peers[i]
            # renumber the whole section: equal sort_orders (a hand-typed order) must not break the swap
            base = conn.execute("SELECT MIN(sort_order) FROM team_members WHERE section_id IS ?", (row["section_id"],)).fetchone()[0] or 0
            for n, pid in enumerate(peers):
                conn.execute("UPDATE team_members SET sort_order = ? WHERE id = ?", (base + n * 10, pid))
        return True

    # ------------------------------------------------------------------ photos
    def set_photo(self, member_id: int, blob: bytes, mime: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE team_members SET photo = ?, photo_mime = ?, photo_ver = photo_ver + 1 WHERE id = ?", (blob, mime, member_id))

    def clear_photo(self, member_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE team_members SET photo = NULL, photo_mime = '', photo_ver = photo_ver + 1 WHERE id = ?", (member_id,))

    def get_photo(self, member_id: int) -> Optional[tuple[bytes, str, int]]:
        with self._connect() as conn:
            r = conn.execute("SELECT photo, photo_mime, photo_ver FROM team_members WHERE id = ?", (member_id,)).fetchone()
        if r is None or not r["photo"]:
            return None
        return bytes(r["photo"]), r["photo_mime"] or "image/webp", r["photo_ver"]

    # ------------------------------------------------------------------ the first filling
    def seed(self, directory: Path = SEED_DIR, user: str = "") -> int:
        """Fill an EMPTY directory from the presentation's data (team_seed.json + photos). Returns how many cards."""
        if self.count() or self.list_sections():
            return 0
        data = json.loads((directory / "team_seed.json").read_text(encoding="utf-8"))
        ids: dict[str, int] = {}
        for s in data["sections"]:
            parent = ids.get(s["parent"]) if s.get("parent") else None
            with self._connect() as conn:
                cur = conn.execute("INSERT INTO team_sections (name, parent_id, sort_order) VALUES (?, ?, ?)", (s["name"], parent, s["sort"]))
                ids[s["key"]] = cur.lastrowid
        n = 0
        for p in data["people"]:
            fields = {k: p.get(k, "") for k in _FIELD_LIMITS}
            fields["full_name"], fields["job_title"] = p["name"], p.get("title", "")
            fields["phone"] = normalize_phones(fields["phone"])
            blob = (directory / "photos" / p["photo"]).read_bytes() if p.get("photo") and (directory / "photos" / p["photo"]).is_file() else None
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO team_members (full_name, note, job_title, description, email, phone, messenger, city, section_id, sort_order,"
                    " show_public, photo, photo_mime, photo_ver, updated_by, updated_at, locked) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 1, ?, ?, ?)",
                    (fields["full_name"], fields["note"], fields["job_title"], fields["description"], fields["email"], fields["phone"],
                     fields["messenger"], fields["city"], ids.get(p["section"]), p["sort"], blob, "image/webp" if blob else "", user, _now(),
                     int(bool(p.get("locked")))),
                )
            n += 1
        return n

    def auto_link(self, employees) -> int:
        """Link the unlinked cards to the employees with the very same set of name words (only when it is unambiguous)."""
        by_key: dict = {}
        for e in employees:
            by_key.setdefault(_name_key(e.full_name), []).append(e)
        taken = {m.employee_id for m in self.list_members() if m.employee_id}
        done = 0
        for m in self.list_members():
            if m.employee_id:
                continue
            found = by_key.get(_name_key(m.full_name), [])
            if len(found) == 1 and found[0].id not in taken:
                self.set_employee(m.id, found[0].id)
                taken.add(found[0].id)
                done += 1
        return done


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------- what may be shown, and where
def build_view(team: TeamStore, employees_by_id: dict, *, public: bool) -> list[dict]:
    """[{section, children: [{section, members}], members}] — the page structure. For the published page (public=True)
    the cards switched off ("Показывать на опубликованной странице") and the cards of "only for HR" people are left out, and empty
    sections do not appear. A person who is merely hidden / deleted in the employee list is NOT a reason to hide the card:
    the checkbox of the card decides."""
    members = team.list_members()
    by_section: dict = {}
    for m in members:
        emp = employees_by_id.get(m.employee_id) if m.employee_id else None
        gone = bool(m.employee_id) and (emp is None or not emp.active)        # only a hint in the editor
        private = emp is not None and emp.hr_only and not m.locked                           # "only for HR" people are never published
        city = emp.office if emp is not None else m.city
        item = {"m": m, "city": city, "emp": emp, "gone": gone, "private": private}
        if public and not (m.locked or (m.show_public and not private)):
            continue
        by_section.setdefault(m.section_id, []).append(item)
    tree = []
    known = set()
    for top, kids in team.section_tree():
        known.add(top.id)
        block = {"section": top, "members": by_section.get(top.id, []), "children": []}
        for kid in kids:
            known.add(kid.id)
            block["children"].append({"section": kid, "members": by_section.get(kid.id, [])})
        tree.append(block)
    loose = [it for sid, items in by_section.items() if sid not in known for it in items]   # no / unknown section
    if loose:
        tree.append({"section": Section(0, "", None, 0), "members": loose, "children": []})
    if public:
        tree = [b for b in tree if b["members"] or any(c["members"] for c in b["children"])]
        for b in tree:
            b["children"] = [c for c in b["children"] if c["members"]]
    return tree


# ---------------------------------------------------------------------- the editor
_ERRORS = {
    "name": lambda: t("Укажите имя и фамилию."),
    "email": lambda: t("Укажите e-mail в виде name@domain.com."),
    "too-long": lambda: t("Одно из полей слишком длинное."),
    "locked": lambda: t("Это обязательная карточка: её нельзя удалить и скрыть с опубликованной страницы."),
    "photo-format": lambda: t("Фото должно быть файлом JPEG, PNG или WebP."),
    "photo-big": lambda: t("Фото больше 1,5 МБ. Уменьшите его (на сервере не установлена библиотека Pillow, которая делает это сама)."),
    "section-name": lambda: t("Укажите название раздела."),
    "section-missing": lambda: t("Такого раздела нет."),
    "section-depth": lambda: t("Раздел может быть только на два уровня: раздел и подраздел."),
    "section-busy": lambda: t("В разделе есть сотрудники или подразделы — сначала перенесите их."),
}


def _int(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def team_access() -> bool:
    """Who edits the page: the admin, the HR role, an assistant of ALL offices, and (v5.30) an assistant whose offices are all
    in config public_team.editor_offices (default: Москва). An assistant with any other office cannot open it."""
    role = session.get("role")
    if role in ("admin", "hr"):
        return True
    if role != "assistant":
        return False
    offices = session.get("offices")
    if not offices:
        return True
    allowed = {o.casefold() for o in current_app.config.get("TEAM_EDITOR_OFFICES", ["Москва"])}
    return all(str(o).casefold() in allowed for o in offices)


def register_team_routes(app, *, settings, repository, store, team: TeamStore, login_required) -> None:
    import functools

    app.config["TEAM_EDITOR_OFFICES"] = list((settings.public_team or {}).get("editor_offices", ["Москва"]))
    app.jinja_env.globals["can_edit_team"] = team_access           # the menu link (templates/base.html)

    def team_required(view):
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not session.get("logged_in"):
                return redirect(url_for("login", next=request.path))
            if not team_access():
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    def user() -> str:
        return session.get("username", "")

    def employees() -> list:
        return store.list_employees(include_inactive=True, include_hr_only=session.get("role") in ("admin", "hr"))

    def emp_map() -> dict:
        return {e.id: e for e in store.list_employees(include_inactive=True, include_hr_only=True)}

    def cities() -> list[str]:
        seen = list(repository.office_group_order() or [])
        for m in team.list_members():
            if m.city and m.city not in seen:
                seen.append(m.city)
        return seen

    def flash_error(exc: TeamError) -> None:
        flash(_ERRORS.get(exc.code, lambda: t("Не удалось сохранить."))())

    def public_url() -> str:
        return url_for("public_team", _external=False)

    @app.get("/team")
    @team_required
    def team_page():
        tree = build_view(team, emp_map(), public=False)
        return render_template(
            "team.html", tree=tree, total=team.count(), public_url=public_url(),
            public_on=bool((getattr(settings, "public_team", None) or {"enabled": True}).get("enabled")),
        )

    @app.post("/team/seed")
    @team_required
    def team_seed():
        n = team.seed(SEED_DIR, user())
        if n:
            linked = team.auto_link(employees())
            store.audit(user(), "team-seed", f"{n}")
            flash(t("Загружено из презентации: {n} чел.; привязано к сотрудникам: {k}.", n=n, k=linked))
        else:
            flash(t("Список уже заполнен — загрузка не нужна."))
        return redirect(url_for("team_page"))

    @app.post("/team/autolink")
    @team_required
    def team_autolink():
        linked = team.auto_link(employees())
        store.audit(user(), "team-link", f"auto: {linked}")
        flash(t("Привязано к сотрудникам: {k}.", k=linked))
        return redirect(url_for("team_page"))

    def _form_context(member: Optional[Member], section_id: Optional[int]):
        return dict(
            member=member, sections=team.section_tree(), employees=employees(), cities=cities(),
            section_id=(member.section_id if member else section_id), taken={m.employee_id: m.full_name for m in team.list_members()
                                                                            if m.employee_id and (member is None or m.id != member.id)},
        )

    @app.get("/team/new")
    @team_required
    def team_member_new():
        return render_template("team_member.html", **_form_context(None, _int(request.args.get("section"))))

    def _read_form():
        fields = team.clean_fields(request.form)
        section_id = _int(request.form.get("section_id"))
        employee_id = _int(request.form.get("employee_id"))
        if employee_id is not None and employee_id not in emp_map():
            employee_id = None
        return fields, section_id, employee_id, request.form.get("show_public") == "1"

    def _read_photo(member_id: int) -> None:
        file = request.files.get("photo")
        if request.form.get("remove_photo") == "1":
            team.clear_photo(member_id)
        if file is not None and file.filename:
            blob = file.read(MAX_PHOTO_UPLOAD + 1)
            if len(blob) > MAX_PHOTO_UPLOAD:
                raise TeamError("photo-big")
            data, mime = prepare_photo(blob)
            team.set_photo(member_id, data, mime)
            store.audit(user(), "team-photo", f"#{member_id}")

    @app.post("/team/new")
    @team_required
    def team_member_create():
        try:
            fields, section_id, employee_id, show = _read_form()
            file = request.files.get("photo")
            photo = prepare_photo(file.read(MAX_PHOTO_UPLOAD + 1)) if file is not None and file.filename else None
            mid = team.add_member(fields, section_id, show, employee_id, user())
            if photo:
                team.set_photo(mid, *photo)
        except TeamError as exc:
            flash_error(exc)
            return redirect(url_for("team_member_new", section=request.form.get("section_id") or ""))
        store.audit(user(), "team-add", fields["full_name"])
        flash(t("Сотрудник добавлен на страницу."))
        return redirect(url_for("team_page") + f"#m{mid}")

    def _require(member_id: int) -> Member:
        m = team.get_member(member_id)
        if m is None:
            abort(404)
        return m

    @app.get("/team/<int:member_id>")
    @team_required
    def team_member_edit(member_id: int):
        return render_template("team_member.html", **_form_context(_require(member_id), None))

    @app.post("/team/<int:member_id>")
    @team_required
    def team_member_save(member_id: int):
        _require(member_id)
        try:
            fields, section_id, employee_id, show = _read_form()
            order = _int(request.form.get("sort_order"))
            _read_photo(member_id)
            current = team.get_member(member_id)
            team.update_member(member_id, fields, section_id, order if order is not None else 0, show or current.locked, employee_id, user())
            if session.get("role") == "admin" and request.form.get("lock_field") == "1":   # only the admin decides which cards are obligatory
                team.set_locked(member_id, request.form.get("locked") == "1")
        except TeamError as exc:
            flash_error(exc)
            return redirect(url_for("team_member_edit", member_id=member_id))
        store.audit(user(), "team-edit", fields["full_name"])
        flash(t("Сохранено."))
        return redirect(url_for("team_page") + f"#m{member_id}")

    @app.post("/team/<int:member_id>/delete")
    @team_required
    def team_member_delete(member_id: int):
        m = _require(member_id)
        if m.locked:
            flash(_ERRORS["locked"]())
            return redirect(url_for("team_member_edit", member_id=member_id))
        if request.form.get("confirm") != "1":
            flash(t("Отметьте подтверждение удаления."))
            return redirect(url_for("team_member_edit", member_id=member_id))
        team.delete_member(member_id)
        store.audit(user(), "team-delete", m.full_name)
        flash(t("Карточка удалена."))
        return redirect(url_for("team_page"))

    @app.post("/team/<int:member_id>/move")
    @team_required
    def team_member_move(member_id: int):
        _require(member_id)
        team.move_member(member_id, -1 if request.form.get("dir") == "up" else 1)
        store.audit(user(), "team-move", f"#{member_id}")
        return redirect(url_for("team_page") + f"#m{member_id}")

    @app.get("/team/<int:member_id>/photo")
    @team_required
    def team_photo(member_id: int):
        photo = team.get_photo(member_id)
        if photo is None:
            abort(404)
        blob, mime, _ver = photo
        resp = Response(blob, mimetype=mime)
        resp.headers["Cache-Control"] = "private, max-age=86400"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.get("/team/sections")
    @team_required
    def team_sections():
        counts: dict = {}
        for m in team.list_members():
            counts[m.section_id] = counts.get(m.section_id, 0) + 1
        tree = team.section_tree()
        rows = [(sec, 0) if i == 0 else (sec, 1) for top, kids in tree for i, sec in enumerate([top] + kids)]
        return render_template("team_sections.html", tree=tree, rows=rows, counts=counts, has_kids={top.id for top, kids in tree if kids})

    @app.post("/team/sections")
    @team_required
    def team_sections_save():
        action = request.form.get("action", "")
        try:
            if action == "add":
                team.add_section(request.form.get("name", ""), _int(request.form.get("parent_id")))
                store.audit(user(), "team-section", f"+ {request.form.get('name', '').strip()}")
                flash(t("Раздел добавлен."))
            elif action == "save":
                sid = _int(request.form.get("id"))
                if sid is None:
                    abort(400)
                team.update_section(sid, request.form.get("name", ""), _int(request.form.get("parent_id")), _int(request.form.get("sort_order")) or 0)
                store.audit(user(), "team-section", f"{request.form.get('name', '').strip()}")
                flash(t("Сохранено."))
            elif action == "delete":
                sid = _int(request.form.get("id"))
                if sid is None:
                    abort(400)
                team.delete_section(sid)
                store.audit(user(), "team-section", f"- #{sid}")
                flash(t("Раздел удалён."))
            else:
                abort(400)
        except TeamError as exc:
            flash_error(exc)
        return redirect(url_for("team_sections"))

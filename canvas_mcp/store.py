"""SQLite storage for Canvas snapshots, and the queries the tools use."""
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

SECTIONS = ("assignments", "announcements", "modules", "events", "pages")
NO_ONLINE = {"none", "on_paper", "not_graded"}
STALE_AFTER = timedelta(hours=24)

SCHEMA = """
CREATE TABLE IF NOT EXISTS courses (
  id TEXT PRIMARY KEY, data TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS items (
  course_id TEXT NOT NULL, section TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY (course_id, section, id));
CREATE TABLE IF NOT EXISTS section_sync (
  course_id TEXT NOT NULL, section TEXT NOT NULL, synced_at TEXT, error TEXT,
  PRIMARY KEY (course_id, section));
CREATE TABLE IF NOT EXISTS files (
  course_id TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (course_id, id));
CREATE TABLE IF NOT EXISTS file_content (id TEXT PRIMARY KEY, version TEXT, pages INTEGER, error TEXT);
CREATE TABLE IF NOT EXISTS file_pages (
  id TEXT NOT NULL, page INTEGER NOT NULL, text TEXT NOT NULL, PRIMARY KEY (id, page));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class _Text(HTMLParser):
    BLOCK = {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table"}

    def __init__(self):
        super().__init__()
        self.out, self.skip, self.hrefs = [], 0, []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n- " if tag == "li" else "\n")
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag == "a":
            self.hrefs.append(dict(attrs).get("href") or "")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a" and self.hrefs:
            href = self.hrefs.pop()
            if href.startswith("http"):
                self.out.append(f" ({href})")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(re.sub(r"\s+", " ", data))


def html_to_text(html):
    if not html:
        return ""
    p = _Text()
    p.feed(html)
    p.close()
    text = re.sub(r"[ \t\xa0]+", " ", "".join(p.out))
    return re.sub(r"\s*\n\s*", "\n", text).strip()


def parse_time(value):
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def submission_status(a, now):
    """One plain word for where an assignment stands."""
    s = a.get("submission") or {}
    if s.get("excused"):
        return "excused"
    if s.get("submitted_at") or s.get("workflow_state") in ("submitted", "pending_review"):
        return "graded" if s.get("workflow_state") == "graded" else "submitted"
    if s.get("missing"):
        return "missing"
    if s.get("workflow_state") == "graded" and s.get("score") is not None:
        return "graded"
    if set(a.get("submission_types") or ["none"]) <= NO_ONLINE:
        return "no_online_submission"
    due = parse_time(a.get("due_at"))
    return "missing" if due and due < now else "not_submitted"


class Store:
    def __init__(self, path, tz="America/New_York", clock=None):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.tz = ZoneInfo(tz)
        self.now = clock or (lambda: datetime.now(timezone.utc))
        with self._db() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    # ---- writing -------------------------------------------------------

    def save_course_list(self, courses):
        """Replace the list of current courses. Courses that vanished are kept but marked past."""
        with self._db() as db:
            db.execute("UPDATE courses SET active = 0")
            for c in courses:
                db.execute(
                    "INSERT INTO courses (id, data, active) VALUES (?, ?, 1) "
                    "ON CONFLICT(id) DO UPDATE SET data = excluded.data, active = 1",
                    (str(c["id"]), json.dumps(c)),
                )

    def save_course(self, course_id, sections, errors):
        """Replace each section that was fetched. A failed section keeps its old data."""
        course_id, now = str(course_id), self.now().isoformat()
        with self._db() as db:
            for section in SECTIONS:
                rows = sections.get(section)
                if section not in sections and section not in errors:
                    continue  # an older extension that does not know this section
                if rows is None:
                    db.execute(
                        "INSERT INTO section_sync (course_id, section, error) VALUES (?, ?, ?) "
                        "ON CONFLICT(course_id, section) DO UPDATE SET error = excluded.error",
                        (course_id, section, str(errors.get(section) or "not sent")[:300]),
                    )
                    continue
                db.execute("DELETE FROM items WHERE course_id = ? AND section = ?", (course_id, section))
                db.executemany(
                    "INSERT OR REPLACE INTO items VALUES (?, ?, ?, ?)",
                    [(course_id, section, str(r["id"]), json.dumps(r)) for r in rows],
                )
                db.execute(
                    "INSERT OR REPLACE INTO section_sync VALUES (?, ?, ?, NULL)", (course_id, section, now)
                )

    def save_file_list(self, course_id, files, complete, note=None):
        """Record a course's files and return the ids whose contents we still need."""
        from .files import skip_reason, version

        course_id = str(course_id)
        for f in files:
            if not str(f["id"]).isdigit():
                raise ValueError("bad file id")
        with self._db() as db:
            if complete:
                db.execute("DELETE FROM files WHERE course_id = ?", (course_id,))
            db.executemany("INSERT OR REPLACE INTO files VALUES (?, ?, ?)",
                           [(course_id, str(f["id"]), json.dumps(f)) for f in files])
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"files_note:{course_id}", note or ""))
            have = dict(db.execute("SELECT id, version FROM file_content").fetchall())
        return [f["id"] for f in files if not skip_reason(f) and have.get(str(f["id"])) != version(f)]

    def file_path(self, file_id):
        if not str(file_id).isdigit():
            raise ValueError("bad file id")
        return Path(self.path).parent / "files" / str(file_id)

    def file_error(self, file_id, error):
        """A download failed. Any older text stays, and the file is asked for again next time."""
        with self._db() as db:
            db.execute("INSERT INTO file_content (id, error) VALUES (?, ?) "
                       "ON CONFLICT(id) DO UPDATE SET error = excluded.error, version = NULL",
                       (str(file_id), str(error)[:300]))

    def save_file(self, file_id, body):
        """Keep the original and store its text. Runs after the upload has been answered."""
        from .files import extension, extract, version

        file_id = str(file_id)
        with self._db() as db:
            row = db.execute("SELECT data FROM files WHERE id = ?", (file_id,)).fetchone()
        if not row:
            return
        meta = json.loads(row["data"])
        path = self.file_path(file_id)
        path.parent.mkdir(exist_ok=True)
        temp = path.with_suffix(".part")
        temp.write_bytes(body)
        temp.replace(path)
        try:
            pages, error = extract(body, extension(meta)), None
        except Exception as e:  # a damaged or password-protected file must not stop the rest
            pages, error = [], f"could not read it: {e}"[:300]
        with self._db() as db:
            db.execute("DELETE FROM file_pages WHERE id = ?", (file_id,))
            db.executemany("INSERT INTO file_pages VALUES (?, ?, ?)",
                           [(file_id, n, t) for n, t in enumerate(pages, 1)])
            db.execute("INSERT OR REPLACE INTO file_content VALUES (?, ?, ?, ?)",
                       (file_id, version(meta), len(pages), error))

    def finish_sync(self):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('last_sync', ?)", (self.now().isoformat(),))

    # ---- reading -------------------------------------------------------

    def local(self, value):
        dt = parse_time(value)
        return dt.astimezone(self.tz).strftime("%a %b %d %Y, %I:%M %p %Z") if dt else None

    def freshness(self):
        with self._db() as db:
            row = db.execute("SELECT value FROM meta WHERE key = 'last_sync'").fetchone()
            errors = db.execute(
                "SELECT s.*, c.data FROM section_sync s JOIN courses c ON c.id = s.course_id "
                "WHERE c.active = 1 AND s.error IS NOT NULL"
            ).fetchall()
        if not row:
            return {"last_synced": None, "warning": "Nothing has synced yet. Open the extension and press Sync now."}
        out = {"last_synced": self.local(row["value"]), "now": self.local(self.now().isoformat())}
        if self.now() - parse_time(row["value"]) > STALE_AFTER:
            out["warning"] = "This data is over a day old. Press Sync now in the extension to refresh it."
        if errors:
            out["not_refreshed"] = [
                f"{json.loads(e['data']).get('name')}: {e['section']} ({e['error']}; "
                + (f"last good sync {self.local(e['synced_at'])})" if e["synced_at"] else "never synced)")
                for e in errors
            ]
        return out

    def courses(self, query=None, include_past=False):
        with self._db() as db:
            rows = db.execute("SELECT data, active FROM courses").fetchall()
        found = [{**json.loads(r["data"]), "active": bool(r["active"])} for r in rows]
        if not include_past:
            found = [c for c in found if c["active"]]
        if query:
            words = query.lower().split()
            found = [
                c for c in found
                if str(c["id"]) == query.strip()
                or all(w in f"{c.get('name')} {c.get('course_code')}".lower() for w in words)
            ]
        return sorted(found, key=lambda c: c.get("name") or "")

    def items(self, section, courses):
        ids = [str(c["id"]) for c in courses]
        with self._db() as db:
            rows = db.execute(
                f"SELECT course_id, data FROM items WHERE section = ? AND course_id IN ({','.join('?' * len(ids))})",
                [section, *ids],
            ).fetchall()
        names = {str(c["id"]): c.get("name") for c in courses}
        return [{**json.loads(r["data"]), "course": names[r["course_id"]]} for r in rows]

    def files(self, courses):
        names = {str(c["id"]): c.get("name") for c in courses}
        with self._db() as db:
            rows = db.execute(
                "SELECT f.course_id, f.data, c.version, c.pages, c.error FROM files f "
                f"LEFT JOIN file_content c ON c.id = f.id WHERE f.course_id IN ({','.join('?' * len(names))})",
                list(names)).fetchall()
        return [{**json.loads(r["data"]), "course": names[r["course_id"]], "pages": r["pages"],
                 "error": r["error"]} for r in rows]

    def file_notes(self, courses):
        with self._db() as db:
            notes = dict(db.execute("SELECT key, value FROM meta WHERE key LIKE 'files_note:%'").fetchall())
        return [f"{c.get('name')}: {notes[k]}" for c in courses if notes.get(k := f"files_note:{c['id']}")]

    def file_text(self, file_id, start, limit):
        """Pages from `start` until about `limit` characters, always at least one."""
        out, size = [], 0
        with self._db() as db:
            for r in db.execute("SELECT page, text FROM file_pages WHERE id = ? AND page >= ? ORDER BY page",
                                (str(file_id), start)):
                if out and size + len(r["text"]) > limit:
                    break
                out.append({"page": r["page"], "text": r["text"][:limit]})
                size += len(r["text"])
        return out

    def search_files(self, words, courses):
        """The first matching page of each file that has all the words on one page."""
        names = {str(c["id"]): c.get("name") for c in courses}
        where = " AND ".join(["p.text LIKE ? ESCAPE '!'"] * len(words))
        like = ["%" + re.sub(r"([!%_])", r"!\1", w) + "%" for w in words]
        with self._db() as db:
            rows = db.execute(
                "SELECT f.course_id, f.data, f.id, MIN(p.page) AS page, p.text, COUNT(*) AS hits "
                f"FROM files f JOIN file_pages p ON p.id = f.id WHERE {where} "
                f"AND f.course_id IN ({','.join('?' * len(names))}) GROUP BY f.course_id, f.id", [*like, *names]
            ).fetchall() if words else []
        return [{**json.loads(r["data"]), "course": names[r["course_id"]], "page": r["page"],
                 "text": r["text"], "hits": r["hits"]} for r in rows]

    def assignment_rows(self, courses):
        now = self.now()
        rows = []
        for a in self.items("assignments", courses):
            s = a.get("submission") or {}
            rows.append({
                "id": str(a["id"]),
                "name": a.get("name"),
                "course": a["course"],
                "due": self.local(a.get("due_at")),
                "status": submission_status(a, now),
                "late": bool(s.get("late")),
                "score": s.get("score"),
                "points_possible": a.get("points_possible"),
                "locks": self.local(a.get("lock_at")),
                "url": a.get("html_url"),
                "_due": parse_time(a.get("due_at")),
            })
        return rows


def merge_copies(rows):
    """Fold together the same item posted in two copies of a course."""
    out = {}
    for r in rows:
        key = (re.sub(r"\W+", "", r["name"] or "").lower(), r["_due"], r["status"])
        if r["_due"] and key in out:
            if r["course"] != out[key]["course"]:
                out[key].setdefault("also_in", []).append(r["course"])
                continue
            key = (*key, r["id"])
        out[key if r["_due"] else (*key, r["id"], r["course"])] = r
    return list(out.values())


def clean(rows):
    return [{k: v for k, v in r.items() if not k.startswith("_") and v is not None} for r in rows]

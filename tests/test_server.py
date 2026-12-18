import base64
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from starlette.testclient import TestClient

from canvas_mcp.config import Config, load_config
from canvas_mcp.server import build_app
from canvas_mcp.store import Store, html_to_text, submission_status

NOW = datetime(2026, 12, 1, 17, tzinfo=timezone.utc)
at = lambda days: (NOW + timedelta(days=days)).isoformat().replace("+00:00", "Z")


def hw(id, name, days, **sub):
    return {"id": id, "name": name, "due_at": at(days) if days is not None else None,
            "submission_types": ["online_upload"], "points_possible": 10, "submission": sub or None}


@pytest.fixture
def client(tmp_path):
    cfg = Config("sync", "read", tmp_path / "c.db", port=1)
    with TestClient(build_app(cfg, Store(cfg.db_path, clock=lambda: NOW)), base_url="http://localhost:8787") as c:
        yield c


def push(client, payload, key="sync"):
    return client.post("/ingest", json=payload, headers={"Authorization": f"Bearer {key}"})


def call(client, tool, key="read", **args):
    r = client.post("/mcp", headers={"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    assert r.status_code == 200, r.text
    return r.json()["result"]


def data(client, tool, **args):
    r = call(client, tool, **args)
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


@pytest.fixture
def full(client):
    push(client, {"type": "courses", "courses": [
        {"id": 1, "name": "Real Analysis", "term": "Fall 2026", "current_score": 91.5, "syllabus_body": "<p>Final exam in Hill 114</p>"},
        {"id": 2, "name": "(COPY) Real Analysis", "term": "Fall 2026"}]})
    push(client, {"type": "course", "course_id": 1, "sections": {
        "assignments": [hw(10, "HW 1", 2), hw(11, "HW 2", 3, submitted_at=at(-1), workflow_state="submitted"),
                        hw(12, "HW 0", -3), hw(13, "Later", 40), hw(14, "Undated", None),
                        hw(15, "Quiz", -9, workflow_state="graded", score=8, submitted_at=at(-9))],
        "announcements": [{"id": 1, "title": "Midterm", "message": "<p>Bring <b>ID</b></p>", "posted_at": at(-1)}],
        "modules": [{"id": 1, "name": "Week 1", "position": 1, "items": [{"title": "Sequences"}]}],
        "events": [{"id": 1, "title": "Final exam", "start_at": at(10)}]}})
    push(client, {"type": "course", "course_id": 2, "sections": {
        "assignments": [hw(20, "HW 1", 2)], "announcements": [], "modules": [], "events": []}})
    push(client, {"type": "done"})
    return client


def test_upcoming_merges_copies_and_hides_submitted(full):
    d = data(full, "get_upcoming")
    assert [a["name"] for a in d["assignments"]] == ["HW 1"]
    assert "also_in" in d["assignments"][0]
    assert "EST" in d["assignments"][0]["due"]
    assert [e["title"] for e in d["events"]] == ["Final exam"]
    assert len(data(full, "get_upcoming", include_submitted=True)["assignments"]) == 2


def test_other_tools(full):
    assert [a["name"] for a in data(full, "get_missing")["missing"]] == ["HW 0"]
    grades = data(full, "get_grades", course="1")["grades"][0]
    assert grades["current_score"] == 91.5 and grades["scored"][0]["score"] == 8
    assert data(full, "list_announcements")["announcements"][0]["text"] == "Bring ID"
    assert data(full, "get_syllabus", course="1")["courses"][0]["modules"][0]["items"] == ["Sequences"]
    assert {r["kind"] for r in data(full, "search", query="exam final")["results"]} == {"syllabus", "event"}
    assert data(full, "get_assignment", assignment_id="12")["assignment"]["status"] == "missing"
    assert len(data(full, "list_assignments", course="1")["assignments"]) == 6
    assert len(data(full, "list_courses")["courses"]) == 2
    assert call(full, "get_grades", course="chemistry")["isError"]


def test_failed_section_keeps_old_data_and_says_so(full):
    push(full, {"type": "course", "course_id": 1, "sections": {"assignments": None}, "errors": {"assignments": "HTTP 500"}})
    d = data(full, "get_upcoming")
    assert d["assignments"]
    assert any("HTTP 500" in x for x in d["sync"]["not_refreshed"])


def test_dropped_course_becomes_past(full):
    push(full, {"type": "courses", "courses": [{"id": 1, "name": "Real Analysis"}]})
    assert len(data(full, "list_courses")["courses"]) == 1
    assert len(data(full, "list_courses", include_past=True)["courses"]) == 2


def test_keys_are_not_interchangeable(client):
    for key in ("read", "", "nope"):
        assert push(client, {"type": "ping"}, key).status_code == 401
    for key in ("sync", "", "nope"):
        assert client.post("/mcp", json={}, headers={"Authorization": f"Bearer {key}"}).status_code == 401
    assert client.get("/other").status_code == 401
    assert push(client, {"type": "ping"}).status_code == 200
    for bad in ({"type": "what"}, {"type": "courses"}, {"type": "course", "course_id": 1, "sections": 5}, []):
        assert push(client, bad).status_code == 400


def test_empty_database_explains_itself(client):
    assert "Nothing has synced" in data(client, "get_upcoming")["sync"]["warning"]


def test_status_words():
    s = lambda a: submission_status(a, NOW)
    assert s(hw(1, "a", 1)) == "not_submitted"
    assert s(hw(1, "a", -1, missing=True, workflow_state="graded", score=0)) == "missing"
    assert s(hw(1, "a", -1, excused=True)) == "excused"
    assert s({**hw(1, "a", -1), "submission_types": ["on_paper"]}) == "no_online_submission"


def test_html_to_text():
    assert html_to_text('<p>A&amp;B</p><script>x</script><ul><li><a href="https://x.y">link</a></li></ul>') == "A&B\n- link (https://x.y)"


def test_keys_are_generated_once(tmp_path, monkeypatch):
    for k in ("SYNC_KEY", "MCP_KEY"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text("PORT=9000")
    a = load_config(env)
    for k in ("SYNC_KEY", "MCP_KEY", "PORT"):
        monkeypatch.delenv(k, raising=False)
    b = load_config(env)
    assert a == b and a.port == 9000 and a.sync_key != a.mcp_key
    for k in ("SYNC_KEY", "MCP_KEY", "PORT"):
        monkeypatch.delenv(k, raising=False)


def test_forgiving_about_url_and_key_format_but_not_the_key(client):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    post = lambda path, auth: client.post(path, json=body, headers={
        "Authorization": auth, "Accept": "application/json, text/event-stream"}).status_code
    for path in ("/", "/mcp"):
        assert [post(path, a) for a in ("Bearer read", "read", "bearer read")] == [200] * 3
        assert [post(path, a) for a in ("Bearer sync", "sync", "Bearer ", "", "Bearer")] == [401] * 5
    assert client.get("/", headers={"Authorization": "Bearer read"}).status_code == 401


def make_pdf(*pages):
    """A tiny valid PDF with one line of text per page."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 18 Tf 40 700 Td ({text}) Tj ET"
        objs += [f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {len(objs) + 2} 0 R "
                 "/Resources << /Font << /F1 3 0 R >> >> >>", f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream"]
        kids.append(f"{len(objs) - 1} 0 R")
    objs[1] = f"<< /Type /Pages /Count {len(pages)} /Kids [{' '.join(kids)}] >>"
    out, offsets = "%PDF-1.4\n", []
    for n, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{o}\nendobj\n"
    start = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    return (out + f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF").encode()


def office(name, xml):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, xml)
    return buf.getvalue()


def meta(id, name, **more):
    return {"id": id, "display_name": name, "updated_at": at(-5), "size": 10, **more}


def upload(client, id, body, key="sync"):
    return client.post(f"/ingest/file?id={id}", content=body, headers={"Authorization": f"Bearer {key}"})


@pytest.fixture
def withfiles(full):
    files = [meta(1, "HW1.pdf"), meta(2, "notes.docx"), meta(3, "slides.pptx"), meta(4, "movie.mp4"),
             meta(5, "locked.pdf", locked_for_user=True), meta(6, "broken.pdf"), meta(7, "huge.pdf", size=10**9)]
    r = push(full, {"type": "files", "course_id": 1, "files": files, "complete": True, "note": "a note"})
    assert r.json()["need"] == [1, 2, 3, 6]
    W, A = "http://schemas.openxmlformats.org/wordprocessingml/2006/main", "http://schemas.openxmlformats.org/drawingml/2006/main"
    upload(full, 1, make_pdf("Prove the Cauchy criterion", "Second page compactness"))
    upload(full, 2, office("word/document.xml", f'<w:d xmlns:w="{W}"><w:p><w:t>Late work </w:t><w:t>policy</w:t></w:p></w:d>'))
    upload(full, 3, office("ppt/slides/slide1.xml", f'<a:d xmlns:a="{A}"><a:p><a:t>Bolzano</a:t></a:p></a:d>'))
    assert upload(full, 6, b"not a pdf").status_code == 200
    full.files = files
    return full


def test_files_are_read_searched_and_viewed(withfiles):
    c = withfiles
    d = data(c, "list_files", course="1")
    by = {f["name"]: f for f in d["files"]}
    assert d["notes"] == ["Real Analysis: a note"]
    assert by["HW1.pdf"]["pages"] == 2 and by["HW1.pdf"]["readable"]
    assert "could not read" in by["broken.pdf"]["problem"] and by["movie.mp4"]["problem"] == "not a readable type"
    assert "locked" in by["locked.pdf"]["problem"] and "40 MB" in by["huge.pdf"]["problem"]
    assert [p["page"] for p in data(c, "read_file", file_id="1", start_page=2)["pages"]] == [2]
    assert "Late work policy" in data(c, "read_file", file_id="2")["pages"][0]["text"]
    hit = data(c, "search", query="second COMPACTNESS")["results"][0]
    assert (hit["kind"], hit["id"], hit["page"]) == ("file", "1", 2)
    assert data(c, "search", query="100%")["total"] == 0
    img = call(c, "view_file_page", file_id="1", page=2)["content"][0]
    assert img["type"] == "image" and base64.b64decode(img["data"]).startswith(b"\x89PNG")
    for tool, args in (("view_file_page", {"file_id": "1", "page": 9}), ("view_file_page", {"file_id": "2"}),
                       ("read_file", {"file_id": "6"}), ("read_file", {"file_id": "../1"})):
        assert call(c, tool, **args)["isError"]


def test_files_are_only_fetched_again_when_changed_or_failed(withfiles):
    c, files = withfiles, withfiles.files
    send = lambda: push(c, {"type": "files", "course_id": 1, "files": files, "complete": True}).json()["need"]
    assert send() == []
    files[0]["updated_at"] = at(0)
    assert send() == [1]
    push(c, {"type": "file_error", "id": 1, "error": "HTTP 500"})
    assert send() == [1]
    assert data(c, "read_file", file_id="1")["pages"]  # older copy still readable


def test_assignment_lists_its_linked_files(withfiles):
    a = {**hw(10, "HW 1", 2), "description": '<a href="https://c.test/courses/1/files/1?wrap=1">HW1.pdf</a>'}
    push(withfiles, {"type": "course", "course_id": 1, "sections": {"assignments": [a]}})
    got = data(withfiles, "get_assignment", assignment_id="10")["assignment"]
    assert [f["id"] for f in got["files"]] == ["1"]


def test_file_uploads_need_the_sync_key(client):
    assert upload(client, 1, b"x", "read").status_code == 401
    assert upload(client, "../x", b"x").status_code == 400
    assert push(client, {"type": "files", "course_id": 1, "files": [meta("../x", "a.pdf")]}).status_code == 400


def test_old_database_upgrades(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "o.db")
    db.execute("CREATE TABLE courses (id TEXT PRIMARY KEY, data TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)")
    db.commit(), db.close()
    assert Store(tmp_path / "o.db").files([]) == []


def test_canvas_pages(withfiles):
    c = withfiles
    body = '<p>Office hours in Hill 5</p><a href="https://c.test/courses/1/files/1">HW</a>'
    push(c, {"type": "course", "course_id": 1, "sections": {"pages": [
        {"id": 50, "title": "Welcome", "body": body, "updated_at": at(-1)},
        {"id": 51, "title": "Long", "body": "x" * 50000}, {"id": 52, "title": "Shut", "locked_for_user": True}]}})
    rows = {f["id"]: f for f in data(c, "list_files", course="1")["files"]}
    assert rows["page-50"]["type"] == "Canvas Page" and rows["page-52"]["problem"] and rows["1"]["pages"] == 2
    got = data(c, "read_file", file_id="page-50")
    assert "Office hours in Hill 5" in got["pages"][0]["text"] and got["files"][0]["id"] == "1"
    hit = data(c, "search", query="office hill")["results"][0]
    assert (hit["kind"], hit["id"]) == ("page", "page-50")
    text, start = "", 1
    while start:
        part = data(c, "read_file", file_id="page-51", start_page=start)
        text, start = text + "".join(p["text"] for p in part["pages"]), part.get("next_page")
    assert len(text) == 50000
    for args in ({"file_id": "page-99"}, {"file_id": "page-50", "start_page": 9}):
        assert call(c, "read_file", **args)["isError"]
    assert call(c, "view_file_page", file_id="page-50")["isError"]
    assert "not_refreshed" not in data(c, "list_courses")["sync"]  # sections this payload left out are not errors

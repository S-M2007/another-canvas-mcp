// Runs the extension's real sync code against a fake Canvas.   node --test tests/sync.test.mjs
import assert from "node:assert/strict";
import { test } from "node:test";
import { LoginNeeded, nextLink, runSync } from "../extension/sync.js";

const base = "https://canvas.test";
const settings = { server: "http://localhost:1", key: "k" };
const json = (d, headers = {}, status = 200) => new Response("while(1);" + JSON.stringify(d), { status, headers });

function world(canvas, need = () => []) {
  const sent = [];
  const fetchFn = async (url, init) => {
    if (url.startsWith(settings.server)) {
      assert.equal(init.headers.Authorization, "Bearer k");
      assert.equal(init.credentials, "omit");
      if (url.includes("/ingest/file")) {
        sent.push({ type: "upload", id: new URL(url).searchParams.get("id"), text: await init.body.text() });
        return new Response("{}");
      }
      const p = JSON.parse(init.body);
      sent.push(p);
      return Response.json(p.type === "files" ? { need: need(p) } : {});
    }
    assert.ok(!init.method, "only GET goes to Canvas");
    assert.equal(init.headers?.Authorization, undefined);
    return canvas(new URL(url));
  };
  return { sent, run: (more) => runSync(settings, { base, fetchFn, now: 1.8e12, files: false, ...more }) };
}

test("reads all pages, keeps going when a section is blocked", async () => {
  const w = world((u) => {
    if (u.pathname === "/api/v1/courses")
      return json([
        { id: 1, name: "A", term: { name: "F" }, enrollments: [{ type: "student", computed_current_score: 90 }] },
        { id: 2, access_restricted_by_date: true },
      ]);
    if (u.pathname.endsWith("/assignments"))
      return u.searchParams.get("page") === "2"
        ? json([{ id: 11, name: "two" }])
        : json([{ id: 10, name: "one", submission: { score: 5, body: "private" } }], {
            link: `<${base}${u.pathname}?page=2>; rel="next", <${base}/x>; rel="last"`,
          });
    if (u.pathname.endsWith("/modules")) return json({}, {}, 404);
    return json([]);
  });
  assert.deepEqual(await w.run(), { courses: 1, problems: 1, files: null });
  assert.deepEqual(w.sent.map((p) => p.type), ["ping", "courses", "course", "done"]);
  assert.equal(w.sent[1].courses[0].current_score, 90);
  const c = w.sent[2];
  assert.deepEqual(c.sections.assignments.map((a) => a.id), [10, 11]);
  assert.equal(c.sections.assignments[0].submission.body, undefined);
  assert.equal(c.sections.modules, null);
  assert.equal(c.errors.modules, "HTTP 404");
});

test("signed out: says so and changes nothing on the server", async () => {
  for (const reply of [() => json({}, {}, 401), () => new Response("<html>login</html>")]) {
    const w = world(reply);
    await assert.rejects(w.run(), LoginNeeded);
    assert.deepEqual(w.sent.map((p) => p.type), ["ping"]);
  }
});

test("page links to another site are refused", async () => {
  const w = world(() => json([], { link: '<https://evil.test/a>; rel="next"' }));
  await assert.rejects(w.run(), /unexpected page link/);
});

test("nextLink", () => {
  assert.equal(nextLink('<a>; rel="current", <b>; rel="next"'), "b");
  assert.equal(nextLink(null), null);
});

const fileWorld = (blocked) =>
  world(
    (u) => {
      const p = u.pathname;
      if (p === "/api/v1/courses") return json([{ id: 1, name: "A", syllabus_body: '<a href="/courses/1/files/7?wrap=1">' }]);
      if (p.endsWith("/modules")) return json([{ id: 1, items: [{ type: "File", content_id: 8 }, { type: "Page", content_id: 99 }] }]);
      if (p === "/api/v1/announcements") return json([{ id: 1, attachments: [{ id: 9 }] }]);
      if (p === "/api/v1/courses/1/files") return blocked ? json({}, {}, 403) : json([{ id: 7, size: 5, url: `${base}/dl/7` }, { id: 6, size: 5, url: `${base}/dl/6` }]);
      if (p === "/api/v1/files/9") return json({}, {}, 404);
      const meta = p.match(/^\/api\/v1\/files\/(\d+)$/);
      if (meta) return json({ id: Number(meta[1]), size: 5, url: `${base}/dl/${meta[1]}`, uuid: "private" });
      if (p === "/dl/8") return new Response("<html>a login page</html>");
      if (p.startsWith("/dl/")) return new Response("hello");
      return json([]);
    },
    (p) => p.files.map((f) => f.id),
  );

test("copies listed and linked files, after everything else, and reports bad downloads", async () => {
  const w = fileWorld(false);
  assert.deepEqual((await w.run({ files: true })).files, { copied: 2, failed: 1, left: 0 });
  const types = w.sent.map((p) => p.type);
  assert.ok(types.indexOf("files") > types.indexOf("done"));
  const list = w.sent.find((p) => p.type === "files");
  assert.deepEqual(list.files.map((f) => f.id).sort(), [6, 7, 8]);
  assert.equal(list.complete, true);
  assert.equal(JSON.stringify(list).includes("/dl/"), false, "download links stay in the browser");
  assert.deepEqual(w.sent.filter((p) => p.type === "upload").map((p) => [p.id, p.text]).sort(), [["6", "hello"], ["7", "hello"]]);
  assert.equal(w.sent.find((p) => p.type === "file_error").id, 8);
});

test("a hidden Files page still gets linked files", async () => {
  const w = fileWorld(true);
  await w.run({ files: true });
  const list = w.sent.find((p) => p.type === "files");
  assert.deepEqual(list.files.map((f) => f.id).sort(), [7, 8]);
  assert.equal(list.complete, false);
  assert.match(list.note, /hides the Files page/);
});

test("stops at the time limit and says files are left", async () => {
  assert.ok((await fileWorld(false).run({ files: true, budget: -1 })).files.left > 0);
});

const pageWorld = (list) =>
  world((u) => {
    const p = u.pathname;
    if (p === "/api/v1/courses") return json([{ id: 1, name: "A" }]);
    if (p.endsWith("/modules")) return json([{ id: 1, items: [{ type: "Page", page_url: "week-1" }, { type: "Page", page_url: "gone" }] }]);
    if (p.endsWith("/pages")) return list();
    if (p.endsWith("/pages/week-1")) return json({ page_id: 5, url: "week-1", title: "Week 1", body: '<a href="/courses/1/files/77">' });
    if (p.endsWith("/pages/gone")) return json({}, {}, 404);
    if (p.endsWith("/files/77")) return json({ id: 77 });
    return json([]);
  });
const pagesSent = (w) => w.sent.find((p) => p.type === "course");

test("pages: listed ones, plus ones only modules link to, and the files they link", async () => {
  const w = pageWorld(() => json([{ page_id: 4, url: "home", title: "Home", body: "<p>hi</p>" }]));
  await w.run({ files: true });
  assert.deepEqual(pagesSent(w).sections.pages.map((p) => [p.id, p.title]), [[4, "Home"], [5, "Week 1"]]);
  assert.deepEqual(w.sent.find((p) => p.type === "files").files.map((f) => f.id), [77]);
});

test("pages: a hidden list is fine, a broken one is reported", async () => {
  const hidden = pageWorld(() => json({}, {}, 404));
  assert.equal((await hidden.run()).problems, 0);
  assert.deepEqual(pagesSent(hidden).sections.pages.map((p) => p.id), [5]);
  const broken = pageWorld(() => json({ not: "a list" }));
  assert.equal((await broken.run()).problems, 1);
  assert.equal(pagesSent(broken).sections.pages, null);
});

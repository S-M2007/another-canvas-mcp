// Reads Canvas with the browser's existing login and sends it to the user's server.
// Only GET requests go to Canvas. No cookies or passwords are read or sent anywhere.

const DAY = 86400000;
const MAX_PAGES = 50;

export class LoginNeeded extends Error {}

export function nextLink(header) {
  for (const part of (header || "").split(",")) {
    const m = part.match(/<([^>]+)>\s*;.*rel="next"/);
    if (m) return m[1];
  }
  return null;
}

async function getPage(url, fetchFn) {
  for (let attempt = 0; ; attempt++) {
    const res = await fetchFn(url, {
      credentials: "include",
      headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(25000),
    });
    const busy = res.status === 429 || res.status >= 500;
    if (busy && attempt < 2) {
      await new Promise((r) => setTimeout(r, 1500 * (attempt + 1)));
      continue;
    }
    if (!res.ok) throw Object.assign(new Error(`HTTP ${res.status}`), { status: res.status });
    const text = await res.text();
    try {
      // Canvas puts "while(1);" in front of JSON for cookie logins.
      return { data: JSON.parse(text.replace(/^while\(1\);/, "")), next: nextLink(res.headers.get("link")) };
    } catch {
      throw new LoginNeeded("Canvas sent a login page");
    }
  }
}

async function getAll(base, path, fetchFn) {
  const origin = new URL(base).origin;
  const rows = [];
  let url = base + path;
  for (let page = 0; url; page++) {
    if (page >= MAX_PAGES) throw new Error("too many pages");
    const { data, next } = await getPage(url, fetchFn);
    if (!Array.isArray(data)) throw new Error("unexpected reply from Canvas");
    rows.push(...data);
    if (next && new URL(next).origin !== origin) throw new Error("unexpected page link");
    url = next;
  }
  return rows;
}

const take = (o, keys) => Object.fromEntries(keys.filter((k) => o?.[k] != null).map((k) => [k, o[k]]));

export function slimCourse(c) {
  const mine = (c.enrollments || []).find((e) => e.type === "student") || {};
  return {
    ...take(c, ["id", "name", "course_code", "syllabus_body"]),
    term: c.term?.name ?? null,
    current_score: mine.computed_current_score ?? null,
    current_grade: mine.computed_current_grade ?? null,
  };
}

export function slimAssignment(a) {
  const s = a.submission;
  return {
    ...take(a, ["id", "name", "description", "due_at", "lock_at", "points_possible", "submission_types", "html_url"]),
    submission: s
      ? {
          ...take(s, ["submitted_at", "workflow_state", "score", "grade", "late", "missing", "excused"]),
          submission_comments: (s.submission_comments || []).map((c) => take(c, ["author_name", "comment", "created_at"])),
        }
      : null,
  };
}

const slimAnnouncement = (a) => take(a, ["id", "title", "message", "posted_at", "html_url"]);
const slimEvent = (e) => take(e, ["id", "title", "description", "start_at", "end_at", "location_name", "html_url"]);
const slimModule = (m) => ({
  ...take(m, ["id", "name", "position"]),
  items: (m.items || []).map((i) => take(i, ["title", "type", "html_url", "content_id", "page_url"])),
});

const slimPage = (p) => ({ ...take(p, ["title", "body", "updated_at", "html_url", "locked_for_user"]), id: p.page_id });
const slimFile = (f) => ({
  ...take(f, ["id", "display_name", "filename", "size", "updated_at", "modified_at", "locked_for_user"]),
});

// Ids of files that assignments, announcements, the syllabus and modules point to.
export function linkedFileIds(course, rawSections) {
  const ids = new Set();
  const html = [course.syllabus_body];
  for (const p of rawSections.pages || []) html.push(p.body);
  for (const a of rawSections.assignments || []) html.push(a.description);
  for (const a of rawSections.announcements || []) {
    html.push(a.message);
    for (const f of a.attachments || []) ids.add(Number(f.id));
  }
  for (const m of rawSections.modules || []) {
    for (const i of m.items || []) if (i.type === "File" && i.content_id) ids.add(Number(i.content_id));
  }
  for (const h of html) for (const m of (h || "").matchAll(/\/files\/(\d+)/g)) ids.add(Number(m[1]));
  return ids;
}

async function inParallel(items, count, work) {
  const queue = [...items];
  await Promise.all(Array.from({ length: count }, async () => {
    while (queue.length) await work(queue.shift());
  }));
}

// The Pages list, plus pages that modules link to (the only way in when the list is hidden).
async function listPages(base, courseId, modules, fetchFn) {
  const path = `/api/v1/courses/${courseId}/pages`;
  const hidden = (e) => [401, 403, 404].includes(e.status);
  const pages = new Map();
  try {
    for (const p of await getAll(base, `${path}?include[]=body&per_page=100`, fetchFn)) pages.set(p.url, p);
  } catch (e) {
    if (!hidden(e)) throw e;
  }
  const wanted = new Set([...pages.values()].filter((p) => p.body === undefined && !p.locked_for_user).map((p) => p.url));
  for (const m of modules || []) {
    for (const i of m.items || []) if (i.type === "Page" && i.page_url && !pages.has(i.page_url)) wanted.add(i.page_url);
  }
  await inParallel(wanted, 4, async (slug) => {
    try {
      const { data } = await getPage(`${base}${path}/${encodeURIComponent(slug)}`, fetchFn);
      pages.set(data.url, data);
    } catch (e) {
      if (!hidden(e)) throw e;
    }
  });
  return [...pages.values()].filter((p) => p.page_id);
}

async function listFiles(base, courseId, linked, fetchFn) {
  const files = new Map();
  let complete = true;
  let note = null;
  try {
    for (const f of await getAll(base, `/api/v1/courses/${courseId}/files?per_page=100`, fetchFn)) files.set(Number(f.id), f);
  } catch (e) {
    complete = false;
    note = [401, 403, 404].includes(e.status)
      ? "The instructor hides the Files page, so only files linked from the course are here."
      : `The file list couldn't be read (${e.message}), so some files may be missing.`;
  }
  await inParallel([...linked].filter((id) => !files.has(id)), 4, async (id) => {
    try {
      const { data } = await getPage(`${base}/api/v1/files/${id}`, fetchFn);
      files.set(id, data);
    } catch (e) {
      if (![401, 403, 404].includes(e.status)) complete = false;
    }
  });
  return { files, complete, note };
}

async function download(file, fetchFn) {
  if (!file.url) throw new Error("Canvas gave no download link");
  const res = await fetchFn(file.url, { credentials: "include", signal: AbortSignal.timeout(28000) });
  if (!res.ok) throw new Error(`download failed: HTTP ${res.status}`);
  const blob = await res.blob();
  // A login page in place of the file would otherwise be stored as if it were the file.
  if (file.size && blob.size !== file.size) throw new Error("download was incomplete");
  return blob;
}

async function syncFiles(settings, base, found, { fetchFn, onProgress, deadline }) {
  let copied = 0;
  let failed = 0;
  let left = 0;
  for (const { course, linked } of found) {
    if (Date.now() > deadline) return { copied, failed, left: left + 1 };
    await onProgress(`Checking files: ${course.name}`);
    const { files, complete, note } = await listFiles(base, course.id, linked, fetchFn);
    const list = [...files.values()].map(slimFile);
    const { need } = await send(settings, { type: "files", course_id: course.id, files: list, complete, note }, fetchFn);
    let n = 0;
    await inParallel(need, 3, async (id) => {
      if (Date.now() > deadline) return void left++;
      const file = files.get(Number(id));
      await onProgress(`Copying file ${++n} of ${need.length}: ${course.name}`);
      try {
        await post(settings, `/ingest/file?id=${Number(id)}`, await download(file, fetchFn), "application/octet-stream", fetchFn);
        copied++;
      } catch (e) {
        failed++;
        await send(settings, { type: "file_error", id, error: e.message }, fetchFn);
      }
    });
  }
  return { copied, failed, left };
}

async function readCourse(base, course, now, fetchFn) {
  const id = course.id;
  const raw = {};
  const day = (offset) => new Date(now + offset * DAY).toISOString().slice(0, 10);
  const range = `start_date=${day(-200)}&end_date=${day(200)}`;
  const jobs = {
    assignments: [
      `/api/v1/courses/${id}/assignments?include[]=submission&include[]=submission_comments&per_page=100`,
      slimAssignment,
    ],
    announcements: [`/api/v1/announcements?context_codes[]=course_${id}&${range}&per_page=100`, slimAnnouncement],
    modules: [`/api/v1/courses/${id}/modules?include[]=items&per_page=100`, slimModule],
    events: [`/api/v1/calendar_events?type=event&context_codes[]=course_${id}&${range}&per_page=100`, slimEvent],
  };
  const sections = {};
  const errors = {};
  await Promise.all(
    Object.entries(jobs).map(async ([name, [path, slim]]) => {
      try {
        raw[name] = await getAll(base, path, fetchFn);
        sections[name] = raw[name].map(slim);
      } catch (e) {
        sections[name] = null; // the server keeps what it had
        errors[name] = e.message;
      }
    }),
  );
  try {
    raw.pages = await listPages(base, id, raw.modules, fetchFn);
    sections.pages = raw.pages.map(slimPage);
  } catch (e) {
    sections.pages = null;
    errors.pages = e.message;
  }
  return { sections, errors, linked: linkedFileIds(course, raw) };
}

export const send = (settings, payload, fetchFn = fetch) =>
  post(settings, "/ingest", JSON.stringify(payload), "application/json", fetchFn);

async function post(settings, path, body, type, fetchFn) {
  let res;
  try {
    res = await fetchFn(settings.server + path, {
      method: "POST",
      credentials: "omit",
      headers: { "Content-Type": type, Authorization: `Bearer ${settings.key}` },
      body,
      // Chrome stops an extension whose request goes 30 seconds without an answer.
      signal: AbortSignal.timeout(28000),
    });
  } catch (e) {
    if (e.name === "TimeoutError") throw new Error("Your server took too long to answer.");
    throw new Error("Can't reach your server. Is it running?");
  }
  if (res.status === 401) throw new Error("Your server rejected the sync key.");
  if (!res.ok) throw new Error(`Your server answered HTTP ${res.status}.`);
  return res.json();
}

export async function runSync(settings, { base = settings.canvas, fetchFn = fetch, now = Date.now(), onProgress = () => {}, files = true, budget = 240000 } = {}) {
  const deadline = Date.now() + budget;
  await send(settings, { type: "ping" }, fetchFn);
  let courses;
  try {
    const query = "enrollment_state=active&include[]=term&include[]=syllabus_body&include[]=total_scores&per_page=100";
    courses = await getAll(base, `/api/v1/courses?${query}`, fetchFn);
  } catch (e) {
    if (e instanceof LoginNeeded || e.status === 401) {
      throw new LoginNeeded("You're signed out of Canvas. Open Canvas, sign in, then sync again.");
    }
    throw new Error(`Couldn't read Canvas: ${e.message}`);
  }
  // Courses outside their dates come back with only an id.
  courses = courses.filter((c) => c.name && !c.access_restricted_by_date);
  await send(settings, { type: "courses", courses: courses.map(slimCourse) }, fetchFn);

  let problems = 0;
  const found = [];
  for (const [i, c] of courses.entries()) {
    await onProgress(`Reading ${i + 1} of ${courses.length}: ${c.name}`);
    const { sections, errors, linked } = await readCourse(base, c, now, fetchFn);
    found.push({ course: c, linked });
    problems += Object.keys(errors).length;
    await send(settings, { type: "course", course_id: c.id, sections, errors }, fetchFn);
  }
  await send(settings, { type: "done" }, fetchFn);
  // Files come last, so a slow download never holds up due dates and grades.
  const fileResult = files ? await syncFiles(settings, base, found, { fetchFn, onProgress, deadline }) : null;
  return { courses: courses.length, problems, files: fileResult };
}

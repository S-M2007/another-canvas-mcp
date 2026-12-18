import { LoginNeeded, runSync } from "./sync.js";

const EVERY_MINUTES = 30;
const FILES_EVERY = 6 * 3600000;
let running = null;

async function setStatus(status) {
  await chrome.storage.local.set({ status: { ...status, at: Date.now() } });
  await chrome.action.setBadgeText({ text: status.state === "error" ? "!" : "" });
}

async function sync(wantFiles) {
  const { settings, lastFiles = 0 } = await chrome.storage.local.get(["settings", "lastFiles"]);
  const files = wantFiles || Date.now() - lastFiles > FILES_EVERY;
  if (!settings?.server || !settings?.key) return;
  try {
    if (!settings.canvas) throw new Error("Add your school's Canvas address in Settings.");
    const origins = [settings.canvas, settings.server].map((o) => `${new URL(o).protocol}//${new URL(o).hostname}/*`);
    if (!(await chrome.permissions.contains({ origins }))) {
      throw new Error("Chrome needs your OK to use these addresses. Open Settings and press Save and sync.");
    }
    await setStatus({ state: "running", text: "Starting" });
    const r = await runSync(settings, { files, onProgress: (text) => setStatus({ state: "running", text }) });
    const note = r.problems ? ` ${r.problems} sections weren't available.` : "";
    const f = r.files;
    let fileNote = "";
    if (f?.copied) fileNote += ` Copied ${f.copied} files.`;
    if (f?.failed) fileNote += ` ${f.failed} files failed and will be retried.`;
    if (f?.left) fileNote += " More files are on the way in about a minute.";
    await setStatus({ state: "ok", text: `Synced ${r.courses} courses.${note}${fileNote}` });
    // Long copies are split into runs, because Chrome limits how long an extension may work at once.
    if (f?.left) await chrome.alarms.create("more", { delayInMinutes: 1 });
    else if (f) await chrome.storage.local.set({ lastFiles: Date.now() });
    await chrome.storage.local.set({ lastGood: Date.now() });
  } catch (e) {
    await setStatus({ state: "error", text: e.message, login: e instanceof LoginNeeded });
  }
}

function start(wantFiles = false) {
  running ??= sync(wantFiles).finally(() => (running = null));
  return running;
}

async function ensureAlarm() {
  if (!(await chrome.alarms.get("sync"))) {
    await chrome.alarms.create("sync", { delayInMinutes: 1, periodInMinutes: EVERY_MINUTES });
  }
}

ensureAlarm();
chrome.runtime.onInstalled.addListener(ensureAlarm);
chrome.runtime.onStartup.addListener(ensureAlarm);
chrome.alarms.onAlarm.addListener((a) => {
  if (a.name === "sync" || a.name === "more") return start(a.name === "more");
});
// Chrome may close the popup while it asks for access, so carry on from here once it is given.
chrome.permissions.onAdded.addListener(() => start(true));
chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg !== "sync") return;
  start(true).then(() => reply(true));
  return true;
});

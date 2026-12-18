const $ = (id) => document.getElementById(id);

async function render() {
  const { settings, status, lastGood } = await chrome.storage.local.get(["settings", "status", "lastGood"]);
  // A run that stopped without finishing (browser closed) shouldn't look busy forever.
  const busy = status?.state === "running" && Date.now() - status.at < 120000;
  $("sync").disabled = busy || !settings;
  $("sync").textContent = busy ? "Syncing…" : "Sync now";
  $("status").className = status?.state === "error" ? "error" : "";
  $("status").textContent = !settings
    ? "Add your Canvas address, server address and sync key to start."
    : status?.state === "running" && !busy
      ? "The last sync didn't finish."
      : status?.text || "Ready.";
  $("last").textContent = lastGood ? `Last full sync: ${new Date(lastGood).toLocaleString()}` : "";
  $("login").hidden = !(status?.login && settings?.canvas);
  if (settings?.canvas) $("canvas-link").href = settings.canvas;
  return settings;
}

$("sync").onclick = () => chrome.runtime.sendMessage("sync");

const isLocal = (url) => ["localhost", "127.0.0.1"].includes(url.hostname);

function readAddress(text) {
  try {
    const url = new URL(/^https?:\/\//i.test(text.trim()) ? text.trim() : `https://${text.trim()}`);
    if (url.protocol === "https:" || isLocal(url)) return url;
  } catch {
    // handled below
  }
  return null;
}

$("form").onsubmit = async (e) => {
  e.preventDefault();
  const canvas = readAddress($("canvas").value);
  const server = readAddress($("server").value);
  if (!canvas || !server) {
    $("status").className = "error";
    $("status").textContent = `Check the ${canvas ? "server" : "Canvas"} address. It should start with https://.`;
    return;
  }
  const origins = [canvas, server].filter((u) => !isLocal(u)).map((u) => `https://${u.hostname}/*`);
  // Ask first and save alongside: the click only counts for a moment, and the popup may close while Chrome asks.
  const allowed = origins.length ? chrome.permissions.request({ origins }) : true;
  const { settings: old } = await chrome.storage.local.get("settings");
  const key = $("key").value.trim() || old?.key;
  await chrome.storage.local.set({ settings: { canvas: canvas.origin, server: server.origin, key } });
  $("key").value = "";
  $("setup").open = false;
  await allowed;
  fill(await render());
  chrome.runtime.sendMessage("sync");
};

function fill(settings) {
  if (!settings) return;
  $("server").value = settings.server;
  $("canvas").value = settings.canvas || "";
  $("key").required = !settings.key;
  $("key").placeholder = settings.key ? "Saved. Leave blank to keep it." : "";
}

chrome.storage.onChanged.addListener(render);
const settings = await render();
$("setup").open = !settings?.canvas;
fill(settings);

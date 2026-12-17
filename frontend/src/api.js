// Client for the SMART SPACE backend. In the browser, requests go to /api/v1 on this origin and Vite proxies
// them to the backend. In the desktop app the shell says where the backend is (get_backend_info: a random port
// and token), so requests go straight to 127.0.0.1. Native actions (folder dialog, open, show in folder) are
// Tauri commands from frontend/src-tauri.

let BASE = "/api/v1";
let TOKEN = "dev";

export class ApiError extends Error {
  constructor(status, code, message, details) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details || {};
  }
}

const url = (path) => `${BASE}${path}`;
const headers = (json) => ({ Authorization: `Bearer ${TOKEN}`, ...(json ? { "Content-Type": "application/json" } : {}) });

async function toError(res) {
  let body = null;
  try {
    body = await res.json();
  } catch {
    /* not JSON */
  }
  const e = body?.error;
  return new ApiError(res.status, e?.code || `HTTP_${res.status}`, e?.message || res.statusText, e?.details);
}

export async function api(path, { method = "GET", body, signal } = {}) {
  let res;
  try {
    res = await fetch(url(path), { method, headers: headers(body !== undefined), body: body !== undefined ? JSON.stringify(body) : undefined, signal });
  } catch (err) {
    if (err.name === "AbortError") throw err;
    throw new ApiError(0, "OFFLINE", "Cannot reach the backend", {});
  }
  if (!res.ok) throw await toError(res);
  if (res.status === 204) return null;
  const text = await res.text();
  return text ? JSON.parse(text) : null;
}

export async function health() {
  const res = await fetch(url("/health"));
  if (!res.ok) throw new ApiError(res.status, "UNHEALTHY", "Backend not healthy");
  return res.json();
}

/** Server-Sent Events over fetch. Yields {event, data}. */
export async function* sse(path, { method = "GET", body, signal } = {}) {
  const res = await fetch(url(path), { method, headers: headers(body !== undefined), body: body !== undefined ? JSON.stringify(body) : undefined, signal });
  if (!res.ok) throw await toError(res);
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  let event = "message";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += value;
    let i;
    while ((i = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, i).replace(/\r$/, "");
      buf = buf.slice(i + 1);
      if (line.startsWith("event:")) event = line.slice(6).trim();
      else if (line.startsWith("data:")) {
        let data = line.slice(5).trim();
        try {
          data = JSON.parse(data);
        } catch {
          /* keep raw */
        }
        yield { event, data };
      } else if (line === "") event = "message";
    }
  }
}

/** Authenticated binary (preview image) as an object URL. */
export async function blobUrl(path, signal) {
  const res = await fetch(url(path), { headers: headers(false), signal });
  if (!res.ok) throw await toError(res);
  return URL.createObjectURL(await res.blob());
}

// ---- desktop shell (Tauri) ------------------------------------------------------------------------
export const isDesktop = () => typeof window !== "undefined" && !!window.__TAURI_INTERNALS__;

async function invoke(cmd, args) {
  const core = await import("@tauri-apps/api/core");
  return core.invoke(cmd, args);
}

/** Ask the shell where the backend runs when this is the desktop app. */
export async function initBackend() {
  if (!isDesktop()) return;
  try {
    const info = await invoke("get_backend_info");
    if (info?.port) BASE = `http://127.0.0.1:${info.port}/api/v1`;
    if (info?.token) TOKEN = info.token;
  } catch {
    /* keep the dev token */
  }
}

export const pickFolder = () => invoke("pick_folder");
export const openFile = (path) => invoke("open_file", { path });
export const revealFile = (path) => invoke("reveal_in_folder", { path });

// The shell (frontend/src-tauri) adds a tray, Start with Windows and a quick-search window on Alt+Space.
/** The quick-search window loads /quick from the same dev server. */
export const isQuickWindow = () => typeof window !== "undefined" && window.location.pathname.startsWith("/quick");
const ifDesktop = (cmd, args) => (isDesktop() ? invoke(cmd, args) : Promise.resolve(null));
export const hideQuick = () => ifDesktop("quick_hide");
export const resizeQuick = (height) => ifDesktop("quick_resize", { height });
export const quickShortcut = () => (isDesktop() ? invoke("quick_shortcut") : Promise.resolve("Alt+Space"));
export const showInApp = (fileId, relPath) => ifDesktop("show_in_app", { fileId, relPath });
export const getAutostart = () => invoke("get_autostart");
export const setAutostart = (enabled) => invoke("set_autostart", { enabled });

/** Listens to an event the shell sends to this window ("close-requested", "show-file"). Returns unsubscribe. */
export function onShellEvent(name, cb) {
  if (!isDesktop()) return () => {};
  const un = import("@tauri-apps/api/event").then((m) => m.listen(name, (e) => cb(e.payload)));
  return () => {
    un.then((off) => off());
  };
}

/** Runs cb whenever this window gains focus (the quick window is shown again). Returns unsubscribe. */
export function onFocus(cb) {
  const on = () => cb();
  window.addEventListener("focus", on);
  const un = isDesktop()
    ? import("@tauri-apps/api/window").then((m) => m.getCurrentWindow().onFocusChanged(({ payload }) => payload && cb()))
    : null;
  return () => {
    window.removeEventListener("focus", on);
    un?.then((off) => off());
  };
}

/** Absolute path of a file from the workspace root and its relative path. */
export const absPath = (root, rel) => (root && rel ? `${root.replace(/[\\/]+$/, "")}\\${rel.replace(/\//g, "\\")}` : null);

/** "NVIDIA GeForce RTX 5060 Ti" -> "GeForce RTX 5060 Ti" */
export const shortGpu = (name) => (name || "").replace(/^(NVIDIA|AMD|Intel\(R\)|Intel)\s+/i, "").trim();

export const catalogList = (d) => (Array.isArray(d) ? d : d?.items || []);

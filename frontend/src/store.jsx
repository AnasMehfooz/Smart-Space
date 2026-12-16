// App-wide state: hash routing, toasts, the file drawer, "AI is busy" (drives the orb), live events.
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { sse } from "./api";

// ---- routing: #/ask/12?q=rent ------------------------------------------------------------------
function parseHash() {
  const h = window.location.hash.replace(/^#/, "") || "/home";
  const [path, qs] = h.split("?");
  const parts = path.split("/").filter(Boolean);
  return { page: parts[0] || "home", param: parts[1] || null, query: new URLSearchParams(qs || "") };
}

export function useRoute() {
  const [route, setRoute] = useState(parseHash);
  useEffect(() => {
    const on = () => setRoute(parseHash());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

export function go(page, param, query) {
  const qs = query ? new URLSearchParams(Object.entries(query).filter(([, v]) => v)).toString() : "";
  window.location.hash = `/${page}${param ? `/${param}` : ""}${qs ? `?${qs}` : ""}`;
}

// ---- toasts ------------------------------------------------------------------------------------
const ToastCtx = createContext(null);
export const useToast = () => useContext(ToastCtx);

export function ToastProvider({ children }) {
  const [items, setItems] = useState([]);
  const push = useCallback((t) => {
    const id = Math.random().toString(36).slice(2);
    setItems((all) => [...all.slice(-2), { id, kind: "info", ...t }]);
    setTimeout(() => setItems((all) => all.filter((x) => x.id !== id)), t.ms || 4200);
  }, []);
  const value = useMemo(
    () => ({
      items,
      ok: (title) => push({ kind: "ok", title }),
      error: (e, title) => push({ kind: "error", title, body: e?.message || String(e), ms: 6500 }),
      dismiss: (id) => setItems((all) => all.filter((x) => x.id !== id)),
    }),
    [items, push],
  );
  return <ToastCtx.Provider value={value}>{children}</ToastCtx.Provider>;
}

// ---- file drawer -------------------------------------------------------------------------------
const DrawerCtx = createContext(null);
export const useDrawer = () => useContext(DrawerCtx);

export function DrawerProvider({ children }) {
  const [state, setState] = useState({ id: null, focus: null });
  const value = useMemo(
    () => ({
      ...state,
      open: (id, focus = null) => setState({ id, focus }),
      close: () => setState((s) => ({ ...s, id: null })),
    }),
    [state],
  );
  return <DrawerCtx.Provider value={value}>{children}</DrawerCtx.Provider>;
}

// ---- "the AI is working" (chat streaming) ------------------------------------------------------
const BusyCtx = createContext({ busy: false, setBusy: () => {} });
export const useBusy = () => useContext(BusyCtx);

export function BusyProvider({ children }) {
  const [busy, setBusy] = useState(false);
  const value = useMemo(() => ({ busy, setBusy }), [busy]);
  return <BusyCtx.Provider value={value}>{children}</BusyCtx.Provider>;
}

// ---- live index events -------------------------------------------------------------------------
const LiveCtx = createContext({ connected: false, current: null });
export const useLive = () => useContext(LiveCtx);

export function LiveProvider({ children }) {
  const qc = useQueryClient();
  const [connected, setConnected] = useState(false);
  const [current, setCurrent] = useState(null); // {file_id, rel_path} being read right now
  const timer = useRef(null);

  useEffect(() => {
    const ctrl = new AbortController();
    let stop = false;
    const refreshSoon = () => {
      if (timer.current) return;
      timer.current = setTimeout(() => {
        timer.current = null;
        for (const key of ["files", "stats", "workspace", "privacy", "search"]) qc.invalidateQueries({ queryKey: [key] });
      }, 700);
    };
    (async () => {
      let delay = 1000;
      while (!stop) {
        try {
          for await (const { event, data } of sse("/index/events", { signal: ctrl.signal })) {
            setConnected(true);
            delay = 1000;
            if (event === "progress" || event === "state_changed") {
              qc.setQueryData(["index-status"], (old) => ({ ...(old || {}), ...data }));
              if (event === "state_changed" && data.state === "idle") setCurrent(null);
            } else if (event === "file_processing") {
              setCurrent(data);
              refreshSoon();
            } else if (event.startsWith("file_") || event.startsWith("summary_")) {
              setCurrent((c) => (c && c.file_id === data.file_id && !event.startsWith("summary_") ? null : c));
              refreshSoon();
            }
          }
        } catch {
          if (ctrl.signal.aborted) return;
        }
        setConnected(false);
        await new Promise((r) => setTimeout(r, delay));
        delay = Math.min(delay * 2, 10000);
      }
    })();
    return () => {
      stop = true;
      ctrl.abort();
      clearTimeout(timer.current);
      timer.current = null;
    };
  }, [qc]);

  const value = useMemo(() => ({ connected, current }), [connected, current]);
  return <LiveCtx.Provider value={value}>{children}</LiveCtx.Provider>;
}

// ---- model download events (only while the Setup page is open) ---------------------------------
export function useDownloadEvents(onDone) {
  const qc = useQueryClient();
  const [progress, setProgress] = useState({}); // model_id -> {bytes_done, bytes_total, speed_bps, eta_s, source, queued}
  const done = useRef(onDone);
  done.current = onDone;

  useEffect(() => {
    const ctrl = new AbortController();
    let stop = false;
    const clear = (id) =>
      setProgress((p) => {
        const n = { ...p };
        delete n[id];
        return n;
      });
    (async () => {
      while (!stop) {
        try {
          for await (const { event, data } of sse("/models/downloads/events", { signal: ctrl.signal })) {
            if (event === "progress") setProgress((p) => ({ ...p, [data.model_id]: data }));
            else if (event === "queued") setProgress((p) => ({ ...p, [data.model_id]: { queued: true, position: data.position } }));
            else if (["completed", "failed", "cancelled"].includes(event)) {
              clear(data.model_id);
              const refresh = () => ["catalog", "recs", "llm"].forEach((k) => qc.invalidateQueries({ queryKey: [k] }));
              refresh();
              // The backend switches the first model of a role on right after "completed": look again.
              setTimeout(refresh, 1500);
              done.current?.(event, data);
            }
          }
        } catch {
          if (ctrl.signal.aborted) return;
        }
        await new Promise((r) => setTimeout(r, 2000));
      }
    })();
    return () => {
      stop = true;
      ctrl.abort();
    };
  }, [qc]);

  return progress;
}

// ---- small hooks -------------------------------------------------------------------------------
export function useDebounced(value, ms = 250) {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

export function useReducedMotion() {
  const [reduced, setReduced] = useState(
    () => typeof window !== "undefined" && window.matchMedia("(prefers-reduced-motion: reduce)").matches,
  );
  useEffect(() => {
    const m = window.matchMedia("(prefers-reduced-motion: reduce)");
    const on = () => setReduced(m.matches);
    m.addEventListener("change", on);
    return () => m.removeEventListener("change", on);
  }, []);
  return reduced;
}

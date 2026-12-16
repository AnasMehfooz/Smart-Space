// Quick search (MVP plan stretch goal 2): the shell's borderless Alt+Space window loads /quick.
// Type to see up to six files; Enter opens, Ctrl+Enter shows in folder, Shift+Enter shows it in Smart Space, Esc closes.
import { useEffect, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { CornerDownLeft } from "lucide-react";
import { absPath, api, hideQuick, onFocus, openFile, resizeQuick, revealFile, showInApp } from "../api";
import { useI18n } from "../i18n";
import { useDebounced } from "../store";
import { FileTile, MiniOrb } from "../components/ui";

export default function Quick() {
  const { t } = useI18n();
  const [q, setQ] = useState("");
  const [sel, setSel] = useState(0);
  const [error, setError] = useState(null);
  const input = useRef(null);
  const box = useRef(null);
  const dq = useDebounced(q.trim(), 120);
  const ws = useQuery({ queryKey: ["workspace"], queryFn: () => api("/workspace"), staleTime: 60000 });
  const res = useQuery({
    queryKey: ["quick", dq],
    queryFn: ({ signal }) => api("/search", { method: "POST", body: { query: dq, mode: "quick" }, signal }),
    enabled: dq.length >= 2,
    placeholderData: keepPreviousData,
  });
  const results = dq.length >= 2 ? (res.data?.results || []).slice(0, 6) : [];

  useEffect(() => {
    setSel(0);
    setError(null);
  }, [dq]);

  // The window is as tall as its content.
  useEffect(() => {
    const el = box.current;
    if (!el) return undefined;
    const ro = new ResizeObserver(() => resizeQuick(Math.ceil(el.getBoundingClientRect().height)).catch(() => {}));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Each Alt+Space: ready to type, previous text selected.
  useEffect(() => {
    input.current?.focus();
    return onFocus(() => {
      input.current?.focus();
      input.current?.select();
    });
  }, []);

  const act = async (r, how) => {
    if (!r) return;
    setError(null);
    try {
      if (how === "app") return await showInApp(r.file_id, r.rel_path);
      const path = absPath(ws.data?.root_path, r.rel_path);
      await (how === "reveal" ? revealFile(path) : openFile(path));
      await hideQuick();
    } catch (e) {
      setError(String(e?.message || e));
    }
  };

  const onKey = (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setSel((s) => Math.min(s + 1, Math.max(results.length - 1, 0)));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setSel((s) => Math.max(s - 1, 0));
    } else if (e.key === "Enter") {
      e.preventDefault();
      act(results[sel], e.ctrlKey ? "reveal" : e.shiftKey ? "app" : "open");
    } else if (e.key === "Escape") {
      e.preventDefault();
      if (q) setQ("");
      else hideQuick();
    }
  };

  return (
    <div className="quick-root" ref={box}>
      <div className="qbar">
        <MiniOrb size={22} busy={res.isFetching} />
        <input ref={input} value={q} onChange={(e) => setQ(e.target.value)} onKeyDown={onKey} placeholder={t("search.placeholder")} aria-label={t("nav.search")} spellCheck={false} />
        <kbd className="qkbd">Esc</kbd>
      </div>
      <AnimatePresence initial={false}>
        {results.length > 0 && (
          <motion.ul className="qlist" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }} transition={{ duration: 0.18 }}>
            {results.map((r, i) => (
              <li key={r.file_id}>
                <button className={`qrow ${i === sel ? "on" : ""}`} onMouseEnter={() => setSel(i)} onClick={(e) => act(r, e.ctrlKey ? "reveal" : e.shiftKey ? "app" : "open")}>
                  <FileTile ext={r.ext} size={30} />
                  <span className="min0 grow">
                    <span className="quick-name ellipsis">{r.name}</span>
                    {r.snippet?.text ? (
                      <span className="quick-snip ellipsis" dangerouslySetInnerHTML={{ __html: r.snippet.text }} />
                    ) : (
                      <span className="quick-snip ellipsis">{r.rel_path}</span>
                    )}
                  </span>
                  {i === sel && <CornerDownLeft size={15} className="muted" />}
                </button>
              </li>
            ))}
          </motion.ul>
        )}
      </AnimatePresence>
      {dq.length >= 2 && !res.isFetching && res.data && results.length === 0 && <div className="qempty">{t("search.none", { q: dq })}</div>}
      {error && <div className="qempty red">{error}</div>}
      {results.length > 0 && (
        <div className="qhints">
          <span>
            <kbd>↵</kbd> {t("act.open")}
          </span>
          <span>
            <kbd>Ctrl ↵</kbd> {t("act.reveal")}
          </span>
          <span>
            <kbd>Shift ↵</kbd> {t("quick.inApp")}
          </span>
        </div>
      )}
    </div>
  );
}

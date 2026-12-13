// App header on every page: brand, navigation, the search bar (live, query kept in the URL), status, language.
import { useEffect, useRef, useState } from "react";
import { motion } from "motion/react";
import { useQuery } from "@tanstack/react-query";
import { House, MessageCircle, Search, Share2, ShieldCheck } from "lucide-react";
import { api } from "../api";
import { useI18n } from "../i18n";
import { go } from "../store";
import { MiniOrb, Segmented, spring } from "./ui";

const ITEMS = [
  ["home", House],
  ["chat", MessageCircle],
  ["share", Share2],
  ["privacy", ShieldCheck],
];

export default function Header({ route }) {
  const { t, lang, setLang } = useI18n();
  return (
    <motion.header className="nav" initial={{ y: -24, opacity: 0 }} animate={{ y: 0, opacity: 1 }} transition={{ duration: 0.7, ease: [0.22, 1, 0.36, 1] }}>
      <a className="brand" href="#/home">
        <MiniOrb size={22} />
        <span>Smart Space</span>
      </a>
      <nav className="pill" aria-label="Main">
        {ITEMS.map(([id, Icon]) => (
          <a key={id} href={`#/${id}`} className={`pill-item ${route.page === id ? "on" : ""}`} aria-current={route.page === id ? "page" : undefined}>
            {route.page === id && <motion.span layoutId="nav-ind" className="pill-ind" transition={spring} />}
            <Icon size={15} />
            <span className="pill-text">{t(`nav.${id}`)}</span>
          </a>
        ))}
      </nav>
      <HeaderSearch route={route} />
      <div className="nav-right">
        <StatusPill />
        <Segmented id="lang" label={t("lang.label")} small value={lang} onChange={setLang} options={[["en", "EN"], ["de", "DE"]]} />
      </div>
    </motion.header>
  );
}

function HeaderSearch({ route }) {
  const { t } = useI18n();
  const onSearch = route.page === "search";
  const q = onSearch ? route.query.get("q") || "" : "";
  const [text, setText] = useState(q);
  const [focused, setFocused] = useState(false);
  const input = useRef(null);

  // Follow the URL (back / forward, example chips), but never fight the user's typing.
  useEffect(() => {
    if (document.activeElement !== input.current) setText(q);
  }, [q]);
  useEffect(() => {
    if (!onSearch) setText("");
  }, [onSearch]);

  useEffect(() => {
    const on = (e) => {
      const typing = ["INPUT", "TEXTAREA"].includes(document.activeElement?.tagName);
      if ((e.key === "k" && (e.ctrlKey || e.metaKey)) || (e.key === "/" && !typing)) {
        e.preventDefault();
        input.current?.focus();
        input.current?.select();
      }
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, []);

  const apply = (value) => {
    const params = new URLSearchParams(onSearch ? route.query : "");
    if (value) params.set("q", value);
    else params.delete("q");
    const hash = `#/search${params.toString() ? `?${params}` : ""}`;
    if (onSearch) {
      window.history.replaceState(null, "", hash);
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    } else if (value) window.location.hash = hash;
  };

  return (
    <div className={`hsearch ${focused ? "focus" : ""}`}>
      <Search size={16} className="hsearch-icon" />
      <input
        ref={input}
        value={text}
        placeholder={t("search.placeholder")}
        aria-label={t("nav.search")}
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        onChange={(e) => {
          setText(e.target.value);
          apply(e.target.value.trim());
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter") apply(text.trim());
          if (e.key === "Escape") {
            setText("");
            if (onSearch) apply("");
            e.currentTarget.blur();
          }
        }}
      />
      <kbd className="hsearch-kbd">Ctrl K</kbd>
    </div>
  );
}

function StatusPill() {
  const { t } = useI18n();
  const idx = useQuery({ queryKey: ["index-status"], queryFn: () => api("/index/status"), refetchInterval: 15000 });
  const s = idx.data || {};
  let tone = "green";
  let text = t("status.ready");
  let pct = null;
  if (s.state === "indexing") {
    tone = "blue";
    text = t("status.indexing", { done: s.indexed ?? 0, total: s.total ?? 0 });
    pct = s.total ? Math.round(((s.indexed || 0) / s.total) * 100) : 0;
  } else if (s.state === "scanning") {
    tone = "blue";
    text = t("status.scanning");
  } else if (s.state === "paused") {
    tone = "amber";
    text = t("status.paused");
  }
  return (
    <button className={`status ${tone}`} onClick={() => go("home")} title={text}>
      {pct != null ? (
        <svg width="14" height="14" viewBox="0 0 14 14" className="status-ring" aria-hidden="true">
          <circle cx="7" cy="7" r="5.5" fill="none" stroke="currentColor" strokeOpacity=".2" strokeWidth="2" />
          <motion.circle cx="7" cy="7" r="5.5" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" pathLength={1} initial={false} animate={{ pathLength: pct / 100 }} style={{ rotate: -90, transformOrigin: "center" }} />
        </svg>
      ) : (
        <span className="dot" />
      )}
      <span className="status-text">{text}</span>
    </button>
  );
}

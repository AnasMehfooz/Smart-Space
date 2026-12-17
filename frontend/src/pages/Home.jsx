// Home (MVP plan B3): every file in the folder with path, AI document type, live status, and the scan bar.
import { useState } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "motion/react";
import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Pause, Play, RotateCcw } from "lucide-react";
import { api } from "../api";
import { useI18n } from "../i18n";
import { useDrawer, useLive, useToast } from "../store";
import { StatusBadge } from "../components/FileActions";
import { Badge, Count, ease, FileTile, MiniOrb, Reveal, Segmented, Spinner } from "../components/ui";

const GROUPS = {
  all: () => true,
  ready: (s) => s === "indexed",
  working: (s) => s === "pending" || s === "processing",
  skipped: (s) => s === "skipped" || s === "error",
};

export default function Home() {
  const { t, f } = useI18n();
  const drawer = useDrawer();
  const ws = useQuery({ queryKey: ["workspace"], queryFn: () => api("/workspace") });
  const [limit, setLimit] = useState(100);
  const files = useQuery({ queryKey: ["files", "home", limit], queryFn: () => api(`/files?limit=${limit}&offset=0&sort=name`), placeholderData: keepPreviousData });
  const [group, setGroup] = useState("all");

  const items = files.data?.items || [];
  const total = files.data?.total ?? 0;
  const count = (g) => items.filter((it) => GROUPS[g](it.status)).length;
  const shown = items.filter((it) => GROUPS[group](it.status));
  const folder = ws.data?.root_path?.split(/[\\/]/).filter(Boolean).pop() || "–";
  const options = [
    ["all", `${t("home.f.all")} · ${total}`],
    ["ready", `${t("home.f.ready")} · ${count("ready")}`],
    ["working", `${t("home.f.working")} · ${count("working")}`],
    ["skipped", `${t("home.f.skipped")} · ${count("skipped")}`],
  ];

  return (
    <div className="page-wrap home-page">
      <header className="page-head row between wrap gap10">
        <div>
          <h1 className="display sm left">
            <Reveal text={t("home.title")} />
          </h1>
          <motion.p className="muted" initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: 0.3 }}>
            {t("home.sub", { n: f.number(total), folder })}
          </motion.p>
        </div>
        <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.2, duration: 0.6, ease }}>
          <Segmented id="home-group" value={group} onChange={setGroup} options={options} />
        </motion.div>
      </header>

      {ws.data?.exists === false && (
        <div className="note amber">{t("home.missing", { path: ws.data.root_path })}</div>
      )}

      {files.isLoading ? (
        <div className="center pad">
          <Spinner size={20} />
        </div>
      ) : (
        <motion.div className="filelist" layout>
          <AnimatePresence mode="popLayout" initial={true}>
            {shown.map((it, i) => (
              <motion.button
                key={it.id}
                layout
                className={`filerow st-${it.status}`}
                initial={{ opacity: 0, y: 10 }}
                animate={{ opacity: 1, y: 0, transition: { duration: 0.45, delay: Math.min(i, 14) * 0.03, ease } }}
                exit={{ opacity: 0, transition: { duration: 0.15 } }}
                onClick={() => drawer.open(it.id)}
              >
                <FileTile ext={it.ext} size={36} />
                <span className="filerow-main min0">
                  <span className="filerow-name ellipsis">{it.name}</span>
                  <span className="filerow-path ellipsis">{it.rel_path}</span>
                </span>
                <span className="filerow-summary ellipsis">{it.summary_short || (it.status === "skipped" ? f.skip(it.skip_reason) : "")}</span>
                <span className="filerow-type">{it.doc_type && <Badge>{f.docType(it.doc_type)}</Badge>}</span>
                <span className="filerow-status">
                  <StatusBadge status={it.status} reason={it.skip_reason} message={it.error_message} />
                </span>
              </motion.button>
            ))}
          </AnimatePresence>
          {shown.length === 0 && <div className="empty">{t("home.none")}</div>}
        </motion.div>
      )}
      {total > items.length && (
        <div className="center" style={{ marginTop: 16 }}>
          <button className="btn" onClick={() => setLimit((l) => l + 100)}>
            {t("home.more")}
          </button>
        </div>
      )}
      <ScanBar />
    </div>
  );
}

function ScanBar() {
  const { t, f } = useI18n();
  const qc = useQueryClient();
  const toast = useToast();
  const live = useLive();
  const idx = useQuery({ queryKey: ["index-status"], queryFn: () => api("/index/status") });
  const s = idx.data || {};
  const active = s.state === "indexing" || s.state === "scanning";
  const done = (s.indexed || 0) + (s.skipped || 0) + (s.errors || 0);
  const pct = s.total ? Math.min(100, Math.round((done / s.total) * 100)) : 0;
  const run = async (what) => {
    try {
      await api(`/index/${what}`, { method: "POST" });
      if (what === "retry-failed") qc.invalidateQueries({ queryKey: ["files"] });
      qc.invalidateQueries({ queryKey: ["index-status"] });
    } catch (e) {
      toast.error(e, t("error"));
    }
  };
  // Rendered on <body>: the page transition's filter would otherwise pin this "fixed" bar to the page, not the window.
  return createPortal(
    <motion.div className={`scanbar ${active ? "active" : ""}`} initial={{ y: 40, opacity: 0 }} animate={{ y: 0, opacity: 1 }} transition={{ delay: 0.3, duration: 0.6, ease }}>
      <span className="scan-icon">{active ? <MiniOrb size={22} busy /> : s.state === "paused" ? <Pause size={15} /> : <Check size={15} />}</span>
      <div className="min0 grow">
        <div className="row between gap10">
          <span className="strong small">{t(`scan.${s.state || "idle"}`)}</span>
          <span className="muted tiny">
            <Count value={pct} />%
          </span>
        </div>
        <div className="bar thin">
          <motion.span className={active ? "moving" : ""} initial={false} animate={{ width: `${pct}%` }} transition={{ duration: 0.6, ease }} />
        </div>
        <div className="muted tiny ellipsis" style={{ marginTop: 5 }}>
          {live.current && active ? (
            <>
              {t("scan.now")}: <span className="mono">{live.current.rel_path}</span>
            </>
          ) : (
            t("scan.counts", { i: f.number(s.indexed ?? 0), t: f.number(s.total ?? 0), s: f.number(s.summaries_done ?? 0) })
          )}
        </div>
      </div>
      {s.state === "paused" ? (
        <button className="btn sm" onClick={() => run("resume")}>
          <Play size={14} /> {t("scan.resume")}
        </button>
      ) : active ? (
        <button className="btn sm" onClick={() => run("pause")}>
          <Pause size={14} /> {t("scan.pause")}
        </button>
      ) : s.errors > 0 ? (
        <button className="btn sm" onClick={() => run("retry-failed")}>
          <RotateCcw size={14} /> {t("scan.retry", { n: f.number(s.errors) })}
        </button>
      ) : null}
    </motion.div>,
    document.body,
  );
}

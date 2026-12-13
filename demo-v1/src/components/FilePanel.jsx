// File detail side panel: preview, AI summary, tags, cited passage or text preview, details, and actions
// (Open, Show in folder, Copy path, Remove from Smart Space / Add back, Ask about it).
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { MessageCircle, RotateCcw, Trash2, X } from "lucide-react";
import { api, blobUrl } from "../api";
import { useI18n } from "../i18n";
import { go, useDrawer, useToast } from "../store";
import { FileActions, StatusBadge } from "./FileActions";
import { Badge, ease, FileTile, Spinner } from "./ui";

/** Numbers from a chat answer ("2.850,00", "950.00"), in both decimal styles, to mark in the cited passage. */
function numberTerms(answer) {
  if (!answer) return [];
  const out = new Set();
  for (const n of answer.match(/\d[\d.,]*\d|\d{2,}/g) || []) {
    if (n.replace(/\D/g, "").length < 2) continue;
    out.add(n);
    out.add(n.replace(/[.,]/g, (c) => (c === "." ? "," : ".")));
  }
  return [...out].sort((a, b) => b.length - a.length);
}
const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
function Highlight({ text, terms }) {
  if (!terms.length) return text;
  const re = new RegExp(`(${terms.map(esc).join("|")})`, "g");
  return text.split(re).map((p, i) => (terms.includes(p) ? <mark key={i}>{p}</mark> : <Fragment key={i}>{p}</Fragment>));
}

export default function FilePanel() {
  const drawer = useDrawer();
  useEffect(() => {
    const on = (e) => e.key === "Escape" && drawer.close();
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [drawer]);
  return (
    <AnimatePresence>
      {drawer.id != null && (
        <>
          <motion.div className="scrim" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} onClick={drawer.close} />
          <motion.aside className="drawer" role="dialog" aria-modal="true" initial={{ x: "104%" }} animate={{ x: 0 }} exit={{ x: "104%" }} transition={{ type: "spring", stiffness: 300, damping: 34 }}>
            <Body key={drawer.id} id={drawer.id} focus={drawer.focus} onClose={drawer.close} />
          </motion.aside>
        </>
      )}
    </AnimatePresence>
  );
}

function Body({ id, focus, onClose }) {
  const { t, f } = useI18n();
  const toast = useToast();
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["file", id], queryFn: () => api(`/files/${id}`) });
  const d = q.data;
  const page = focus?.page || 1;
  const canPreview = d && (d.kind === "image" || d.ext === "pdf");
  const [img, setImg] = useState(null);
  const [confirm, setConfirm] = useState(false);

  useEffect(() => {
    if (!canPreview) return undefined;
    const ctrl = new AbortController();
    let made = null;
    blobUrl(`/files/${id}/preview?page=${page}`, ctrl.signal)
      .then((u) => {
        made = u;
        setImg(u);
      })
      .catch(() => {});
    return () => {
      ctrl.abort();
      if (made) URL.revokeObjectURL(made);
    };
  }, [id, page, canPreview]);

  const chunks = useQuery({ queryKey: ["chunks", id], queryFn: () => api(`/files/${id}/chunks?limit=50`), enabled: !!d && d.status === "indexed" });
  const items = chunks.data?.items || [];
  const hit = focus?.chunk_id ? items.find((c) => c.id === focus.chunk_id) : null;
  const cited = hit && hit.source !== "summary" ? hit : null;
  const preview = !cited ? items.find((c) => c.source !== "summary") : null;
  const terms = useMemo(() => numberTerms(focus?.answer), [focus?.answer]);
  const scroller = useRef(null);
  const quote = useRef(null);
  useEffect(() => {
    const box = scroller.current;
    const mark = quote.current?.querySelector("mark");
    if (!box || !mark) return undefined;
    const tm = setTimeout(() => {
      const r = mark.getBoundingClientRect();
      const b = box.getBoundingClientRect();
      box.scrollTo({ top: box.scrollTop + r.top - b.top - b.height / 2, behavior: "smooth" });
    }, 450);
    return () => clearTimeout(tm);
  }, [cited]);

  useEffect(() => {
    if (!confirm) return undefined;
    const tm = setTimeout(() => setConfirm(false), 4000);
    return () => clearTimeout(tm);
  }, [confirm]);

  const refresh = () => ["file", "files", "search", "stats", "privacy", "workspace"].forEach((k) => qc.invalidateQueries({ queryKey: [k] }));
  const remove = async () => {
    if (!confirm) return setConfirm(true);
    try {
      await api(`/files/${id}/index`, { method: "DELETE" });
      toast.ok(t("drawer.removed"));
      setConfirm(false);
      refresh();
    } catch (e) {
      toast.error(e, t("error"));
    }
  };
  const addBack = async () => {
    try {
      await api(`/files/${id}/reindex`, { method: "POST" });
      toast.ok(t("drawer.addedBack"));
      refresh();
    } catch (e) {
      toast.error(e, t("error"));
    }
  };

  const stagger = { show: { transition: { staggerChildren: 0.06, delayChildren: 0.12 } } };
  const item = { hidden: { opacity: 0, y: 12 }, show: { opacity: 1, y: 0, transition: { duration: 0.5, ease } } };
  const removed = d?.status === "skipped" && d?.skip_reason === "excluded";

  return (
    <div className="drawer-inner">
      <div className="drawer-head">
        {d ? <FileTile ext={d.ext} size={44} /> : <span className="tile skeleton" style={{ width: 44, height: 44 }} />}
        <div className="grow min0">
          <div className="drawer-title ellipsis">{d?.name || " "}</div>
          <div className="muted small ellipsis">{d?.rel_path}</div>
        </div>
        <button className="icon-btn" onClick={onClose} aria-label={t("drawer.close")}>
          <X size={18} />
        </button>
      </div>

      {!d ? (
        <div className="center pad">
          <Spinner size={18} />
        </div>
      ) : (
        <motion.div ref={scroller} className="drawer-scroll" initial="hidden" animate="show" variants={stagger}>
          <motion.div variants={item}>
            <FileActions path={d.abs_path} fileId={d.id} details={false} />
          </motion.div>

          {canPreview && (
            <motion.div variants={item} className="preview">
              {img ? <img src={img} alt="" /> : <div className="preview-ph skeleton" />}
              {focus?.page ? <span className="preview-page">{t("drawer.page", { n: focus.page })}</span> : null}
            </motion.div>
          )}

          {cited && (
            <motion.section variants={item} className="cited">
              <div className="eyebrow iri-text">{t("drawer.cited")}</div>
              <p ref={quote}>
                <Highlight text={cited.text} terms={terms} />
              </p>
            </motion.section>
          )}

          <motion.section variants={item}>
            <div className="eyebrow">{t("drawer.summary")}</div>
            {d.summary?.text ? <p className="summary">{d.summary.text}</p> : <p className="muted">{t("drawer.noSummary")}</p>}
            <div className="row wrap gap6" style={{ marginTop: 10 }}>
              {d.summary?.doc_type && <Badge tone="ink">{f.docType(d.summary.doc_type)}</Badge>}
              <StatusBadge status={d.status} reason={d.skip_reason} message={d.error_message} />
            </div>
          </motion.section>

          {d.tags?.length > 0 && (
            <motion.section variants={item}>
              <div className="eyebrow">{t("drawer.tags")}</div>
              <div className="row wrap gap6">
                {d.tags.map((tg) => (
                  <span key={`${tg.source}-${tg.name}`} className={`tag ${tg.source}`}>
                    #{tg.name}
                  </span>
                ))}
              </div>
            </motion.section>
          )}

          {preview && (
            <motion.section variants={item}>
              <div className="eyebrow">{t("drawer.preview")}</div>
              <p className="text-preview">{preview.text.length > 700 ? `${preview.text.slice(0, 700)}…` : preview.text}</p>
            </motion.section>
          )}

          <motion.section variants={item}>
            <div className="eyebrow">{t("drawer.details")}</div>
            <dl className="details">
              <dt>{t("drawer.path")}</dt>
              <dd className="mono">{d.abs_path}</dd>
              <dt>{t("drawer.size")}</dt>
              <dd>{f.bytes(d.size_bytes)}</dd>
              <dt>{t("drawer.modified")}</dt>
              <dd>{f.date(d.mtime)}</dd>
              {d.language && (
                <>
                  <dt>{t("drawer.language")}</dt>
                  <dd>{d.language.toUpperCase()}</dd>
                </>
              )}
              {d.page_count != null && (
                <>
                  <dt>{t("drawer.pages")}</dt>
                  <dd>{f.number(d.page_count)}</dd>
                </>
              )}
              {d.indexed_at && (
                <>
                  <dt>{t("drawer.indexed")}</dt>
                  <dd>{f.ago(d.indexed_at)}</dd>
                </>
              )}
              {d.chunk_count != null && (
                <>
                  <dt>{t("drawer.passages")}</dt>
                  <dd>{f.number(d.chunk_count)}</dd>
                </>
              )}
              {d.summary?.model_id && (
                <>
                  <dt>{t("drawer.model")}</dt>
                  <dd>{d.summary.model_id}</dd>
                </>
              )}
            </dl>
          </motion.section>
        </motion.div>
      )}

      {d && (
        <div className="drawer-foot">
          {d.status === "indexed" && (
            <button
              className="btn primary grow"
              onClick={() => {
                onClose();
                go("chat", "new", { q: t("drawer.askQ", { name: d.name }) });
              }}
            >
              <MessageCircle size={16} /> {t("drawer.ask")}
            </button>
          )}
          {removed ? (
            <button className="btn grow" onClick={addBack}>
              <RotateCcw size={15} /> {t("drawer.addBack")}
            </button>
          ) : (
            <button className={`btn danger-soft ${confirm ? "armed" : ""}`} onClick={remove} title={t("drawer.remove")}>
              <Trash2 size={15} /> {confirm ? t("drawer.removeConfirm") : t("drawer.remove")}
            </button>
          )}
        </div>
      )}
    </div>
  );
}

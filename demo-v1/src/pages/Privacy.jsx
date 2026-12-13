// Privacy (MVP plan B3): what is stored, purge the index with a typed DELETE, read the folder again.
import { useState } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "motion/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CloudOff, Cpu, Database, RotateCcw, ShieldCheck, Trash2 } from "lucide-react";
import { api } from "../api";
import { useI18n } from "../i18n";
import { go, useToast } from "../store";
import { Count, ease, InView, Reveal, Spinner } from "../components/ui";

export default function Privacy() {
  const { t, f } = useI18n();
  const qc = useQueryClient();
  const toast = useToast();
  const ov = useQuery({ queryKey: ["privacy"], queryFn: () => api("/privacy/overview") });
  const [dialog, setDialog] = useState(false);
  const [result, setResult] = useState(null);
  const o = ov.data;

  const reindex = async () => {
    try {
      await api("/index/start", { method: "POST" });
      toast.ok(t("privacy.reindexed"));
      qc.invalidateQueries();
      go("home");
    } catch (e) {
      toast.error(e, t("error"));
    }
  };

  const counts = o
    ? [
        ["privacy.files", o.files_indexed, `/ ${f.number(o.files_total)}`],
        ["privacy.chunks", o.chunks],
        ["privacy.vectors", o.vectors],
        ["privacy.summaries", o.summaries],
        ["privacy.tags", o.tags],
        ["privacy.chats", o.chat_messages],
      ]
    : [];
  const sizes = o
    ? [
        ["privacy.db", o.db_size_bytes],
        ["privacy.vecSize", o.vectors_size_bytes],
        ["privacy.models", o.models_size_bytes],
        ["privacy.logs", o.logs_size_bytes],
      ]
    : [];

  return (
    <div className="page-wrap">
      <header className="page-head">
        <h1 className="display sm left">
          <Reveal text={t("privacy.title1")} /> <Reveal text={t("privacy.title2")} className="serif iri-text" delay={0.15} />
        </h1>
        <motion.p className="muted" initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: 0.3 }}>
          {t("privacy.sub")}
        </motion.p>
      </header>

      <motion.div className="promises row3" initial="hidden" animate="show" variants={{ show: { transition: { staggerChildren: 0.08, delayChildren: 0.2 } } }}>
        {[
          [Cpu, "ob.p1", "ob.p1b"],
          [CloudOff, "ob.p2", "ob.p2b"],
          [ShieldCheck, "ob.p3", "privacy.untouched"],
        ].map(([Icon, a, b]) => (
          <motion.div key={a} className="promise" variants={{ hidden: { opacity: 0, y: 12 }, show: { opacity: 1, y: 0, transition: { duration: 0.5, ease } } }}>
            <span className="promise-icon">
              <Icon size={18} />
            </span>
            <div>
              <div className="h3">{t(a)}</div>
              <div className="muted small">{t(b)}</div>
            </div>
          </motion.div>
        ))}
      </motion.div>

      <section className="section">
        <InView className="section-head">
          <h2 className="h2">{t("privacy.stored")}</h2>
        </InView>
        {!o ? (
          <Spinner />
        ) : (
          <>
            <div className="stats six">
              {counts.map(([k, v, extra], i) => (
                <InView key={k} className="stat" delay={i * 0.05}>
                  <div className="stat-value">
                    <Count value={v} format={f.number} />
                    {extra ? <span className="stat-extra"> {extra}</span> : null}
                  </div>
                  <div className="stat-label">{t(k)}</div>
                </InView>
              ))}
            </div>
            <InView className="disk">
              <div className="disk-head">
                <Database size={15} /> {t("privacy.sizes")}
              </div>
              <div className="disk-grid">
                {sizes.map(([k, v]) => (
                  <div key={k}>
                    <div className="disk-v">{f.bytes(v)}</div>
                    <div className="muted tiny">{t(k)}</div>
                  </div>
                ))}
              </div>
              <dl className="details compact">
                <dt>{t("privacy.dataDir")}</dt>
                <dd className="mono">{o.data_dir}</dd>
                <dt>{t("privacy.lastPurge")}</dt>
                <dd>{o.last_purge_at ? f.ago(o.last_purge_at) : t("privacy.never")}</dd>
              </dl>
            </InView>
          </>
        )}
      </section>

      <AnimatePresence>
        {result && (
          <motion.div className="note green-note" initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }}>
            <ShieldCheck size={15} /> {t("privacy.done", { n: f.number(result.items_deleted), b: f.bytes(result.bytes_freed || 0) })}
          </motion.div>
        )}
      </AnimatePresence>

      <section className="section actions2">
        <InView className="action-card danger">
          <div className="min0">
            <h3 className="h3">{t("privacy.purge")}</h3>
            <p className="muted small">{t("privacy.purgeSub")}</p>
          </div>
          <button className="btn danger" onClick={() => setDialog(true)}>
            <Trash2 size={15} /> {t("privacy.purge")}
          </button>
        </InView>
        <InView className="action-card" delay={0.06}>
          <div className="min0">
            <h3 className="h3">{t("privacy.reindex")}</h3>
            <p className="muted small">{t("privacy.reindexSub")}</p>
          </div>
          <button className="btn" onClick={reindex}>
            <RotateCcw size={15} /> {t("privacy.reindex")}
          </button>
        </InView>
      </section>

      <PurgeDialog
        open={dialog}
        onClose={() => setDialog(false)}
        onDone={(r) => {
          setResult(r);
          setDialog(false);
          qc.invalidateQueries();
        }}
      />
    </div>
  );
}

function PurgeDialog({ open, onClose, onDone }) {
  const { t } = useI18n();
  const toast = useToast();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const ok = text.trim() === "DELETE";
  const purge = async () => {
    if (!ok) return;
    setBusy(true);
    try {
      const r = await api("/privacy/purge", { method: "POST", body: { scope: "index", confirm: true } });
      setText("");
      onDone(r);
    } catch (e) {
      toast.error(e, t("error"));
    } finally {
      setBusy(false);
    }
  };
  return createPortal(
    <AnimatePresence>
      {open && (
        <>
          <motion.div className="scrim" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} onClick={onClose} />
          <motion.div className="modal" role="alertdialog" aria-modal="true" initial={{ opacity: 0, scale: 0.94, y: 12 }} animate={{ opacity: 1, scale: 1, y: 0 }} exit={{ opacity: 0, scale: 0.96, y: 8 }} transition={{ type: "spring", stiffness: 340, damping: 28 }}>
            <span className="modal-icon">
              <Trash2 size={20} />
            </span>
            <h2 className="h2">{t("privacy.dialogTitle")}</h2>
            <p className="muted">{t("privacy.purgeSub")}</p>
            <p className="small">{t("privacy.dialogBody")}</p>
            <label className={`field wide ${ok ? "valid" : ""}`}>
              <input autoFocus value={text} onChange={(e) => setText(e.target.value)} placeholder={t("privacy.typeHere")} onKeyDown={(e) => e.key === "Enter" && purge()} aria-label={t("privacy.typeHere")} />
            </label>
            <div className="row gap10 modal-actions">
              <button className="btn ghost" onClick={onClose}>
                {t("privacy.cancel")}
              </button>
              <button className="btn danger" onClick={purge} disabled={!ok || busy}>
                {busy ? <Spinner size={14} /> : <Trash2 size={15} />} {t("privacy.confirm")}
              </button>
            </div>
          </motion.div>
        </>
      )}
    </AnimatePresence>,
    document.body,
  );
}

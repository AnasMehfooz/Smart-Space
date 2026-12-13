// Share and Receive on the same Wi-Fi (backend BE-70): send files to a phone or another PC, or receive files from
// it, through a browser page on that device. The PC allows every device and every offer before anything moves.
import { useEffect, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import QRCode from "qrcode";
import { ArrowDownToLine, ArrowUpFromLine, Check, Copy, Download, Smartphone, Square, Trash2, Wifi, WifiOff, X } from "lucide-react";
import { api, sse } from "../api";
import { useI18n } from "../i18n";
import { useToast } from "../store";
import { ease, FileTile, InView, Reveal, Segmented, Spinner } from "../components/ui";

const KEY = "ss.shares"; // ids of the shares this window started (the API has no list endpoint)
const loadIds = () => {
  try {
    return JSON.parse(sessionStorage.getItem(KEY)) || [];
  } catch {
    return [];
  }
};
const extOf = (name) => (name.includes(".") ? name.split(".").pop() : "");

export default function Share() {
  const { t } = useI18n();
  const toast = useToast();
  const qc = useQueryClient();
  const net = useQuery({ queryKey: ["share-network"], queryFn: () => api("/share/network"), refetchInterval: 10000 });
  const [ids, setIds] = useState(loadIds);
  const [picking, setPicking] = useState(false);
  const [offers, setOffers] = useState({}); // peer_id -> offer event data
  const [live, setLive] = useState({}); // transfer_id -> {file_name, size_bytes, bytes_done, status, direction, peer_label, session_id}

  useEffect(() => sessionStorage.setItem(KEY, JSON.stringify(ids)), [ids]);
  const say = useRef(null); // the toast and t change often; the event stream must not restart for that
  say.current = () => toast.error({ message: t("share.locked") }, t("share.title1"));

  // One event stream for every share: refresh the session on changes, keep offers and running transfers.
  useEffect(() => {
    const ctrl = new AbortController();
    (async () => {
      while (!ctrl.signal.aborted) {
        try {
          for await (const { event, data } of sse("/share/events", { signal: ctrl.signal })) {
            if (!data || typeof data !== "object") continue;
            if (data.session_id) qc.invalidateQueries({ queryKey: ["share", data.session_id] });
            if (event === "offer") setOffers((o) => ({ ...o, [data.peer_id]: data }));
            if (event === "transfer_started") setLive((l) => ({ ...l, [data.transfer_id]: { ...data, bytes_done: 0, status: "running" } }));
            if (event === "transfer_progress" || event === "transfer_paused")
              setLive((l) => (l[data.transfer_id] ? { ...l, [data.transfer_id]: { ...l[data.transfer_id], bytes_done: data.bytes_done, status: event === "transfer_paused" ? "paused" : "running" } } : l));
            if (event === "transfer_done" || event === "transfer_failed") {
              setLive((l) => (l[data.transfer_id] ? { ...l, [data.transfer_id]: { ...l[data.transfer_id], status: event === "transfer_done" ? "done" : "failed", saved: data.saved_rel_path, bytes_done: event === "transfer_done" ? l[data.transfer_id].size_bytes : l[data.transfer_id].bytes_done } } : l));
              qc.invalidateQueries({ queryKey: ["share-history"] });
              if (event === "transfer_done" && data.saved_rel_path) qc.invalidateQueries({ queryKey: ["files"] });
            }
            if (event === "code_locked") say.current();
          }
        } catch (e) {
          if (ctrl.signal.aborted) return;
        }
        await new Promise((r) => setTimeout(r, 2000));
      }
    })();
    return () => ctrl.abort();
  }, [qc]);

  const start = async (direction, fileIds) => {
    try {
      const s = await api("/share/sessions", { method: "POST", body: { mode: "lan", direction, ...(fileIds ? { file_ids: fileIds } : {}) } });
      qc.setQueryData(["share", s.id], s);
      setIds((x) => [s.id, ...x]);
      setPicking(false);
    } catch (e) {
      toast.error(e, t("error"));
    }
  };

  const n = net.data;
  return (
    <div className="page-wrap share-page">
      <header className="page-head">
        <h1 className="display sm left">
          <Reveal text={t("share.title1")} /> <Reveal text={t("share.title2")} className="serif iri-text" delay={0.15} />
        </h1>
        <motion.p className="muted" initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: 0.3 }}>
          {t("share.sub")}
        </motion.p>
      </header>

      {n && (
        <motion.div className={`note ${n.connected ? "" : "amber"}`} initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }}>
          {n.connected ? <Wifi size={15} /> : <WifiOff size={15} />}
          {n.connected ? t("share.net", { pc: n.pc_name, ip: n.preferred }) : t("share.noNet")}
          {n.connected && <span className="muted small"> · {t("share.trust")}</span>}
        </motion.div>
      )}

      <section className="section actions2">
        <InView className="action-card">
          <div className="min0">
            <h3 className="h3">{t("share.send")}</h3>
            <p className="muted small">{t("share.sendSub")}</p>
          </div>
          <button className="btn primary" disabled={!n?.connected} onClick={() => setPicking(true)}>
            <ArrowUpFromLine size={15} /> {t("share.pick")}
          </button>
        </InView>
        <InView className="action-card" delay={0.06}>
          <div className="min0">
            <h3 className="h3">{t("share.receive")}</h3>
            <p className="muted small">{t("share.receiveSub")}</p>
          </div>
          <button className="btn" disabled={!n?.connected} onClick={() => start("receive")}>
            <ArrowDownToLine size={15} /> {t("share.receiveBtn")}
          </button>
        </InView>
      </section>

      <AnimatePresence>{picking && <FilePicker key="pick" onCancel={() => setPicking(false)} onShare={(fids) => start("send", fids)} />}</AnimatePresence>

      <AnimatePresence initial={false}>
        {ids.map((id) => (
          <Session key={id} id={id} offers={offers} live={live} onGone={() => setIds((x) => x.filter((y) => y !== id))} />
        ))}
      </AnimatePresence>

      <History />
    </div>
  );
}

function FilePicker({ onCancel, onShare }) {
  const { t, f } = useI18n();
  const files = useQuery({ queryKey: ["files", "share"], queryFn: () => api("/files?limit=200&offset=0&sort=name") });
  const [q, setQ] = useState("");
  const [sel, setSel] = useState(() => new Set());
  const items = (files.data?.items || []).filter((it) => it.status !== "skipped" && it.status !== "error");
  const shown = items.filter((it) => !q || `${it.name} ${it.rel_path}`.toLowerCase().includes(q.toLowerCase()));
  const toggle = (id) =>
    setSel((s) => {
      const n = new Set(s);
      n.has(id) ? n.delete(id) : n.add(id);
      return n;
    });
  const size = items.filter((it) => sel.has(it.id)).reduce((a, it) => a + (it.size_bytes || 0), 0);
  return (
    <motion.section className="share-card" initial={{ opacity: 0, y: 14 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }} transition={{ duration: 0.4, ease }}>
      <div className="row between gap10 wrap">
        <h2 className="h2">{t("share.pickTitle")}</h2>
        <label className="field">
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder={t("share.filter")} aria-label={t("share.filter")} />
        </label>
      </div>
      {files.isLoading ? (
        <Spinner />
      ) : (
        <div className="share-pick">
          {shown.map((it) => (
            <label key={it.id} className={`share-pick-row ${sel.has(it.id) ? "on" : ""}`}>
              <input type="checkbox" checked={sel.has(it.id)} onChange={() => toggle(it.id)} />
              <FileTile ext={it.ext} size={30} />
              <span className="min0">
                <span className="ellipsis block">{it.name}</span>
                <span className="muted tiny ellipsis block">{it.rel_path}</span>
              </span>
              <span className="muted tiny">{f.bytes(it.size_bytes)}</span>
            </label>
          ))}
          {shown.length === 0 && <div className="empty">{t("home.none")}</div>}
        </div>
      )}
      <div className="row between gap10 share-pick-foot">
        <span className="muted small">{sel.size ? t("share.selected", { n: sel.size, b: f.bytes(size) }) : t("share.selectSome")}</span>
        <div className="row gap10">
          <button className="btn ghost" onClick={onCancel}>
            {t("privacy.cancel")}
          </button>
          <button className="btn primary" disabled={!sel.size || sel.size > 500} onClick={() => onShare([...sel])}>
            {t("share.makeLink")}
          </button>
        </div>
      </div>
    </motion.section>
  );
}

function Session({ id, offers, live, onGone }) {
  const { t, f } = useI18n();
  const toast = useToast();
  const qc = useQueryClient();
  const s = useQuery({ queryKey: ["share", id], queryFn: () => api(`/share/sessions/${id}`), refetchInterval: 5000, retry: false });
  const [qr, setQr] = useState(null);
  const [copied, setCopied] = useState(false);
  const d = s.data;
  const gone = s.isError && (s.error?.status === 404 || s.error?.status === 410);
  const ended = gone || (d && (d.status === "closed" || d.status === "expired" || d.status === "locked"));

  useEffect(() => {
    if (d?.qr_url) QRCode.toDataURL(d.qr_url, { margin: 1, width: 360, color: { dark: "#111114", light: "#ffffff" } }).then(setQr);
  }, [d?.qr_url]);

  const act = async (path, body) => {
    try {
      await api(`/share/sessions/${id}${path}`, { method: "POST", ...(body ? { body } : {}) });
      qc.invalidateQueries({ queryKey: ["share", id] });
    } catch (e) {
      toast.error(e, t("error"));
    }
  };
  const stop = async () => {
    try {
      await api(`/share/sessions/${id}`, { method: "DELETE" });
    } catch {
      /* already over */
    }
    onGone();
  };
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(d.url);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* no clipboard */
    }
  };

  if (!d && !gone) return null;
  const transfers = Object.entries(live).filter(([, x]) => x.session_id === id);
  const send = d?.direction === "send";
  return (
    <motion.section layout className={`share-card share-session ${ended ? "ended" : ""}`} initial={{ opacity: 0, y: 14 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, scale: 0.98 }} transition={{ duration: 0.45, ease }}>
      <div className="row between gap10 wrap">
        <div className="row gap10">
          <span className="promise-icon">{send ? <ArrowUpFromLine size={17} /> : <ArrowDownToLine size={17} />}</span>
          <div>
            <h2 className="h2">{send ? t("share.sending", { n: d?.files.length ?? 0 }) : t("share.receiving")}</h2>
            <div className="muted small">{ended ? t(`share.st.${gone ? "closed" : d.status}`) : d.peers.some((p) => p.status === "allowed") ? t("share.st.connected") : t("share.expires", { when: f.ago(d.expires_at) })}</div>
          </div>
        </div>
        <button className="btn sm" onClick={stop}>
          {ended ? <X size={14} /> : <Square size={13} />} {ended ? t("share.dismiss") : t("share.stop")}
        </button>
      </div>

      {!ended && (
        <div className="share-body">
          <div className="share-qr">{qr ? <img src={qr} alt={t("share.qrAlt")} width={180} height={180} /> : <Spinner />}</div>
          <div className="min0 share-how">
            <div className="muted small">{t("share.how")}</div>
            <div className="share-code" aria-label={t("share.code")}>
              {d.code.split("").map((c, i) => (
                <span key={i}>{c}</span>
              ))}
            </div>
            <button className="share-url mono" onClick={copy} title={t("share.copy")}>
              {copied ? <Check size={13} /> : <Copy size={13} />} {d.url}
            </button>
            {send && (
              <div className="share-files">
                {d.files.map((x) => (
                  <span key={x.file_id} className="chip">
                    <FileTile ext={extOf(x.name)} size={18} /> {x.name} <span className="muted">· {f.bytes(x.size_bytes)}</span>
                  </span>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {!ended &&
        d.peers.map((p) => {
          const offer = !send && offers[p.id];
          const waiting = p.status === "waiting_approval" && (send || offer);
          return (
            <motion.div layout key={p.id} className={`share-peer ${p.status}`} initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }}>
              <Smartphone size={16} />
              <div className="min0 grow">
                <div className="h3">
                  {waiting ? (send ? t("share.wantsDownload", { who: p.label, n: d.files.length }) : t("share.wantsSend", { who: p.label, n: offer.files.length, b: f.bytes(offer.total_bytes) })) : `${p.label} · ${t(`share.peer.${p.status}`)}`}
                </div>
                {offer && waiting && <div className="muted tiny ellipsis">{offer.files.map((x) => x.name).join(", ")}</div>}
                {!send && p.status === "waiting_approval" && !offer && <div className="muted tiny">{t("share.choosing")}</div>}
              </div>
              {waiting && (
                <div className="row gap6">
                  <button className="btn sm ghost" onClick={() => act(`/peers/${p.id}/deny`, offer ? { offer_id: offer.offer_id } : undefined)}>
                    {t("share.deny")}
                  </button>
                  <button className="btn sm primary" onClick={() => act(`/peers/${p.id}/allow`, offer ? { offer_id: offer.offer_id } : undefined)}>
                    {t("share.allow")}
                  </button>
                </div>
              )}
            </motion.div>
          );
        })}

      {transfers.length > 0 && (
        <div className="share-transfers">
          {transfers.map(([tid, x]) => (
            <div key={tid} className={`share-tr ${x.status}`}>
              <FileTile ext={extOf(x.file_name)} size={26} />
              <div className="min0 grow">
                <div className="row between gap10">
                  <span className="ellipsis small">{x.file_name}</span>
                  <span className="muted tiny">
                    {x.status === "done" ? (x.saved ? x.saved : t("share.sent")) : x.status === "failed" ? t("share.failed") : x.status === "paused" ? t("share.paused") : `${f.bytes(x.bytes_done)} / ${f.bytes(x.size_bytes)}`}
                  </span>
                </div>
                <div className="bar">
                  <motion.span animate={{ width: `${x.size_bytes ? Math.round((x.bytes_done / x.size_bytes) * 100) : 100}%` }} transition={{ duration: 0.3 }} />
                </div>
              </div>
            </div>
          ))}
        </div>
      )}
    </motion.section>
  );
}

function History() {
  const { t, f } = useI18n();
  const qc = useQueryClient();
  const [dir, setDir] = useState("all");
  const h = useQuery({ queryKey: ["share-history", dir], queryFn: () => api(`/share/transfers?limit=30${dir === "all" ? "" : `&direction=${dir}`}`), refetchInterval: 15000 });
  const items = h.data?.items || [];
  const clear = async () => {
    await api("/share/transfers", { method: "DELETE" });
    qc.invalidateQueries({ queryKey: ["share-history"] });
  };
  return (
    <section className="section">
      <InView className="section-head row between wrap gap10">
        <h2 className="h2">{t("share.history")}</h2>
        <div className="row gap10">
          <Segmented id="share-dir" small value={dir} onChange={setDir} options={[["all", t("home.f.all")], ["send", t("share.sentDir")], ["receive", t("share.receivedDir")]]} />
          {items.length > 0 && (
            <button className="btn sm ghost" onClick={clear}>
              <Trash2 size={14} /> {t("share.clear")}
            </button>
          )}
        </div>
      </InView>
      {items.length === 0 ? (
        <div className="empty">{t("share.noHistory")}</div>
      ) : (
        <div className="share-hist">
          {items.map((x) => (
            <div key={x.id} className="share-hist-row">
              {x.direction === "send" ? <ArrowUpFromLine size={14} /> : <Download size={14} />}
              <FileTile ext={extOf(x.file_name)} size={24} />
              <span className="ellipsis min0 grow small">{x.file_name}</span>
              <span className="muted tiny">{x.peer_label}</span>
              <span className="muted tiny">{f.bytes(x.size_bytes)}</span>
              <span className={`badge ${x.status === "done" ? "green" : x.status === "in_progress" ? "blue" : "red"}`}>{t(`share.h.${x.status}`)}</span>
              <span className="muted tiny">{f.ago(x.started_at)}</span>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

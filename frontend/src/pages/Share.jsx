// Share: send files to a phone or another PC, or receive files from it, through a page in that device's browser.
// End-to-end encrypted for both "Same Wi-Fi" (the PC's own listener) and "Anywhere" (a Cloudflare quick tunnel); the
// files go over a WebRTC data channel. Sharing stays off until the user turns it on. A link lives only while its card
// is shown here: the card keeps it alive every 25 s and ends it when it closes. Send: the PC allows the device.
// Receive: the PC accepts each set of files, and accepting the first one lets the device in.
import { useCallback, useEffect, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import QRCode from "qrcode";
import { ArrowDownToLine, ArrowUpFromLine, Check, Copy, Download, Globe, Lock, RotateCw, ShieldCheck, Smartphone, Square, Trash2, Wifi, WifiOff, X } from "lucide-react";
import { api, sse } from "../api";
import { useI18n } from "../i18n";
import { useToast } from "../store";
import { ease, FileTile, InView, Reveal, Segmented, Spinner } from "../components/ui";

const NET_KEY = "ss.shareNetwork"; // "local" (Same Wi-Fi) or "internet" (Anywhere)
const KEEPALIVE_MS = 25000; // the backend ends a held share 90 s after the last keepalive
const extOf = (name) => (name && name.includes(".") ? name.split(".").pop() : "");

export default function Share() {
  const { t } = useI18n();
  const toast = useToast();
  const qc = useQueryClient();
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api("/settings") });
  const on = settings.data?.sharing_enabled === true;
  const net = useQuery({ queryKey: ["share-network"], queryFn: () => api("/share/network"), refetchInterval: 10000, enabled: on });
  const [network, setNetwork] = useState(() => (localStorage.getItem(NET_KEY) === "internet" ? "internet" : "local"));
  const [picking, setPicking] = useState(false);
  const [live, setLive] = useState(null); // {direction, fileIds, n}: the share whose card is open

  const setSharing = async (enabled) => {
    try {
      const s = await api("/settings", { method: "PUT", body: { sharing_enabled: enabled } });
      qc.setQueryData(["settings"], s);
      if (!enabled) {
        setLive(null);
        setPicking(false);
      }
    } catch (e) {
      toast.error(e, t("error"));
    }
  };
  const chooseNetwork = (v) => {
    setNetwork(v);
    localStorage.setItem(NET_KEY, v);
  };
  const start = (direction, fileIds) => {
    setPicking(false);
    setLive((l) => ({ direction, fileIds, n: (l?.n || 0) + 1 }));
  };

  const n = net.data;
  const ready = network === "local" ? !!n?.connected : !!n?.anywhere?.available;
  const blocked = n && !ready;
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

      {settings.isLoading ? (
        <Spinner />
      ) : !on ? (
        <OptIn onOn={() => setSharing(true)} />
      ) : (
        <>
          <section className="section share-net">
            <Segmented id="share-net" label={t("share.who")} value={network} onChange={chooseNetwork} options={[["local", t("share.netLocal")], ["internet", t("share.netAnywhere")]]} />
            {n && (
              <motion.div key={network} className={`note ${blocked ? "amber" : ""}`} initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }}>
                {network === "local" ? n.connected ? <Wifi size={15} /> : <WifiOff size={15} /> : <Globe size={15} />}
                {network === "local"
                  ? n.connected
                    ? t("share.noteLocal", { pc: n.pc_name })
                    : t("share.noNet")
                  : n.anywhere?.available
                    ? t("share.noteAnywhere")
                    : t(`share.un.${n.anywhere?.reason}`, {}, t("share.un.server"))}
              </motion.div>
            )}
            <div className="muted small share-e2e">
              <Lock size={13} /> {t("share.e2e")}
            </div>
          </section>

          <section className="section actions2">
            <InView className="action-card">
              <div className="min0">
                <h3 className="h3">{t("share.send")}</h3>
                <p className="muted small">{t("share.sendSub")}</p>
              </div>
              <button className="btn primary" disabled={!ready} onClick={() => setPicking(true)}>
                <ArrowUpFromLine size={15} /> {t("share.pick")}
              </button>
            </InView>
            <InView className="action-card" delay={0.06}>
              <div className="min0">
                <h3 className="h3">{t("share.receive")}</h3>
                <p className="muted small">{t("share.receiveSub")}</p>
              </div>
              <button className="btn" disabled={!ready} onClick={() => start("receive")}>
                <ArrowDownToLine size={15} /> {t("share.receiveBtn")}
              </button>
            </InView>
          </section>

          <AnimatePresence>{picking && <FilePicker key="pick" onCancel={() => setPicking(false)} onShare={(fids) => start("send", fids)} />}</AnimatePresence>

          <AnimatePresence initial={false}>
            {live && <LiveCard key={`${live.n}-${network}`} direction={live.direction} fileIds={live.fileIds} network={network} onClose={() => setLive(null)} onRetry={() => start(live.direction, live.fileIds)} />}
          </AnimatePresence>

          <History />

          <section className="section share-off">
            <button className="btn sm ghost" onClick={() => setSharing(false)}>
              {t("share.turnOff")}
            </button>
          </section>
        </>
      )}
    </div>
  );
}

function OptIn({ onOn }) {
  const { t } = useI18n();
  return (
    <InView className="share-card share-optin">
      <div className="row gap10">
        <span className="promise-icon">
          <ShieldCheck size={18} />
        </span>
        <h2 className="h2">{t("share.off.title")}</h2>
      </div>
      <p className="muted">{t("share.off.body")}</p>
      <p className="muted small">{t("share.off.cf")}</p>
      <div className="row gap10">
        <button className="btn primary" onClick={onOn}>
          {t("share.off.on")}
        </button>
      </div>
    </InView>
  );
}

/**
 * One share, alive exactly while its card is shown: created on mount, kept alive every 25 s, ended on unmount.
 * Its events (devices, offers, transfers, the end) come from /share/events.
 */
function useLiveShare({ direction, fileIds, network }) {
  const qc = useQueryClient();
  const [st, setSt] = useState(initial);
  const idRef = useRef(null);
  const fileKey = (fileIds || []).join(",");

  const refresh = useCallback(async () => {
    const id = idRef.current;
    if (!id) return;
    try {
      const s = await api(`/share/sessions/${id}`);
      if (idRef.current === id) setSt((x) => ({ ...x, session: s }));
    } catch {
      /* ended: session_closed / session_expired says why */
    }
  }, []);

  useEffect(() => {
    let gone = false;
    let id = null;
    const ids = fileKey ? fileKey.split(",").map(Number) : null;
    api("/share/sessions", { method: "POST", body: { direction, network, hold: true, ...(ids ? { file_ids: ids } : {}) } })
      .then((s) => {
        id = s.id;
        if (gone) {
          api(`/share/sessions/${id}`, { method: "DELETE" }).catch(() => {});
          return;
        }
        idRef.current = id;
        setSt((x) => ({ ...x, phase: "open", session: s }));
      })
      .catch((error) => !gone && setSt((x) => ({ ...x, phase: "error", error })));
    return () => {
      gone = true;
      if (idRef.current === id) idRef.current = null;
      if (id) api(`/share/sessions/${id}`, { method: "DELETE" }).catch(() => {});
      qc.invalidateQueries({ queryKey: ["share-history"] });
    };
  }, [direction, fileKey, network, qc]);

  const sid = st.session?.id;
  useEffect(() => {
    if (st.phase !== "open" || !sid) return;
    const timer = setInterval(() => api(`/share/sessions/${sid}/keepalive`, { method: "POST" }).catch(() => {}), KEEPALIVE_MS);
    return () => clearInterval(timer);
  }, [st.phase, sid]);

  useEffect(() => {
    const ctrl = new AbortController();
    (async () => {
      while (!ctrl.signal.aborted) {
        try {
          for await (const { event, data } of sse("/share/events", { signal: ctrl.signal })) {
            if (!data || typeof data !== "object" || data.session_id !== idRef.current) continue;
            setSt((x) => reduce(x, event, data));
            if (REFRESH_ON.has(event)) refresh();
            if (event === "transfer_done" || event === "transfer_failed") {
              qc.invalidateQueries({ queryKey: ["share-history"] });
              if (event === "transfer_done" && data.saved_rel_path) qc.invalidateQueries({ queryKey: ["files"] });
            }
          }
        } catch {
          /* dropped */
        }
        if (ctrl.signal.aborted) return;
        refresh();
        await new Promise((r) => setTimeout(r, 2000));
      }
    })();
    return () => ctrl.abort();
  }, [refresh, qc]);

  const decide = (verb) => async (peerId, offerId) => {
    const id = idRef.current;
    if (!id) return;
    if (offerId) setSt((x) => ({ ...x, offers: without(x.offers, offerId) }));
    try {
      await api(`/share/sessions/${id}/peers/${peerId}/${verb}`, { method: "POST", ...(offerId ? { body: { offer_id: offerId } } : {}) });
    } catch {
      /* the device left; refresh shows it */
    }
    refresh();
  };
  return { ...st, allow: decide("allow"), deny: decide("deny") };
}

const initial = () => ({ phase: "starting", session: null, error: null, end: null, warning: null, offers: {}, transfers: {} });
const REFRESH_ON = new Set(["peer_joined", "peer_connection", "peer_offline", "offer", "link_ready", "code_locked", "anywhere_down", "transfer_done"]);
const without = (obj, key) => {
  const next = { ...obj };
  delete next[key];
  return next;
};

function reduce(st, event, d) {
  const tr = (id, patch) => ({ ...st, transfers: { ...st.transfers, [id]: { ...st.transfers[id], ...patch } } });
  switch (event) {
    case "offer":
      return { ...st, offers: { ...st.offers, [d.offer_id]: { peerId: d.peer_id, files: d.files || [], total: d.total_bytes } } };
    case "transfer_started":
      return tr(d.transfer_id, { name: d.file_name, size: d.size_bytes, done: 0, status: "running" });
    case "transfer_progress":
      return tr(d.transfer_id, { done: d.bytes_done, size: d.size_bytes ?? st.transfers[d.transfer_id]?.size, status: "running" });
    case "transfer_paused":
      return tr(d.transfer_id, { done: d.bytes_done, status: "paused" });
    case "transfer_done":
      return tr(d.transfer_id, { done: st.transfers[d.transfer_id]?.size ?? 0, status: "done", saved: d.saved_rel_path });
    case "transfer_failed":
      return tr(d.transfer_id, { status: "failed" });
    case "link_ready":
      return { ...st, warning: null };
    case "anywhere_down":
      return { ...st, warning: "down" };
    case "session_closed":
    case "session_expired":
      return { ...st, phase: "ended", end: { reason: d.reason || (event === "session_expired" ? "link_expired" : "") } };
    default:
      return st;
  }
}

function LiveCard({ direction, fileIds, network, onClose, onRetry }) {
  const { t, f } = useI18n();
  const share = useLiveShare({ direction, fileIds, network });
  const s = share.session;
  const send = direction === "send";
  const ended = share.phase === "ended";
  const transfers = Object.entries(share.transfers);
  const busy = transfers.some(([, x]) => x.status === "running" || x.status === "paused");
  const peers = s?.peers || [];
  const offers = Object.entries(share.offers);
  const label = (peerId) => peers.find((p) => p.id === peerId)?.label || t("share.device");
  const waiting = peers.filter((p) => p.status === "waiting_approval" && (send || !offers.some(([, o]) => o.peerId === p.id)));
  const allowed = peers.filter((p) => p.status === "allowed");

  const close = () => {
    if (busy && !window.confirm(t("share.stopAsk"))) return;
    onClose();
  };

  return (
    <motion.section layout className={`share-card share-session ${ended || share.phase === "error" ? "ended" : ""}`} initial={{ opacity: 0, y: 14 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, scale: 0.98 }} transition={{ duration: 0.45, ease }}>
      <div className="row between gap10 wrap">
        <div className="row gap10">
          <span className="promise-icon">{send ? <ArrowUpFromLine size={17} /> : <ArrowDownToLine size={17} />}</span>
          <div>
            <h2 className="h2">{send ? (fileIds?.length === 1 ? t("share.sending1") : t("share.sending", { n: fileIds?.length ?? 0 })) : t("share.receiving")}</h2>
            <div className="muted small">
              {network === "local" ? t("share.netLocal") : t("share.netAnywhere")} · {ended ? t("share.endedTitle") : allowed.length ? t("share.st.connected") : t("share.alive")}
            </div>
          </div>
        </div>
        <button className="btn sm" onClick={ended || share.phase === "error" ? onClose : close}>
          {ended || share.phase === "error" ? <X size={14} /> : <Square size={13} />} {ended || share.phase === "error" ? t("share.dismiss") : t("share.stop")}
        </button>
      </div>

      {share.phase === "starting" && <Waiting text={t("share.starting")} />}

      {share.phase === "error" && (
        <div className="share-msg">
          <div className="note amber">{share.error?.code === "ANYWHERE_UNAVAILABLE" ? t(`share.un.${share.error.details?.reason}`, {}, t("share.un.tunnel_failed")) : share.error?.message || t("error")}</div>
          <button className="btn sm" onClick={onRetry}>
            <RotateCw size={13} /> {t("share.retry")}
          </button>
        </div>
      )}

      {ended && (
        <div className="share-msg">
          <div className="muted small">{t(`share.end.${share.end?.reason}`, {}, t("share.end.other"))}</div>
          <button className="btn sm" onClick={onRetry}>
            <RotateCw size={13} /> {t("share.retry")}
          </button>
        </div>
      )}

      {share.phase === "open" && s && (
        <>
          {!s.link_ready ? <Waiting text={t("share.preparing")} note={t("share.preparingNote")} /> : <LinkBox url={s.url} />}

          {share.warning === "down" && <div className="note amber share-warn">{t("share.down")}</div>}

          {waiting.map((p) => (
            <motion.div layout key={p.id} className="share-peer waiting_approval" initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }}>
              <Smartphone size={16} />
              <div className="min0 grow">
                <div className="h3">{t("share.opened", { who: p.label })}</div>
                <div className="muted tiny">{send ? t("share.askDownload") : t("share.choosing")}</div>
              </div>
              <div className="row gap6">
                <button className="btn sm ghost" onClick={() => share.deny(p.id)}>
                  {t("share.deny")}
                </button>
                {send && (
                  <button className="btn sm primary" onClick={() => share.allow(p.id)}>
                    {t("share.allow")}
                  </button>
                )}
              </div>
            </motion.div>
          ))}

          {offers.map(([offerId, o]) => (
            <motion.div layout key={offerId} className="share-peer waiting_approval" initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }}>
              <Smartphone size={16} />
              <div className="min0 grow">
                <div className="h3">{t(o.files.length === 1 ? "share.wantsSend1" : "share.wantsSend", { who: label(o.peerId), n: o.files.length, b: f.bytes(o.total) })}</div>
                <div className="muted tiny ellipsis">{o.files.map((x) => x.name).join(", ")}</div>
              </div>
              <div className="row gap6">
                <button className="btn sm ghost" onClick={() => share.deny(o.peerId, offerId)}>
                  {t("share.deny")}
                </button>
                <button className="btn sm primary" onClick={() => share.allow(o.peerId, offerId)}>
                  {t("share.accept")}
                </button>
              </div>
            </motion.div>
          ))}

          {allowed.map((p) => (
            <div key={p.id} className="share-peer allowed">
              <Smartphone size={16} />
              <div className="min0 grow small">
                {p.connection === "direct" ? t("share.connDirect", { who: p.label }) : p.connection === "relay" ? t("share.connRelay", { who: p.label }) : t("share.conn", { who: p.label })}
              </div>
              <Lock size={14} className="muted" />
            </div>
          ))}

          {send && transfers.length === 0 && s.files?.length > 0 && (
            <div className="share-files">
              {s.files.map((x) => (
                <span key={x.file_id} className="chip">
                  <FileTile ext={extOf(x.name)} size={18} /> {x.name} <span className="muted">· {f.bytes(x.size_bytes)}</span>
                </span>
              ))}
            </div>
          )}

          {transfers.length > 0 && (
            <div className="share-transfers">
              {transfers.map(([tid, x]) => (
                <div key={tid} className={`share-tr ${x.status}`}>
                  <FileTile ext={extOf(x.name)} size={26} />
                  <div className="min0 grow">
                    <div className="row between gap10">
                      <span className="ellipsis small">{x.name}</span>
                      <span className="muted tiny">
                        {x.status === "done" ? (x.saved ? t("share.savedAs", { path: x.saved }) : t("share.sent")) : x.status === "failed" ? t("share.failed") : x.status === "paused" ? t("share.paused") : `${f.bytes(x.done || 0)} / ${f.bytes(x.size || 0)}`}
                      </span>
                    </div>
                    <div className="bar">
                      <motion.span animate={{ width: `${x.size ? Math.round(((x.done || 0) / x.size) * 100) : 100}%` }} transition={{ duration: 0.3 }} />
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}

          {!send && s.save_folder && <div className="muted tiny share-save">{t("share.savedIn", { folder: s.save_folder })}</div>}
        </>
      )}
    </motion.section>
  );
}

function Waiting({ text, note }) {
  return (
    <div className="share-wait">
      <Spinner />
      <div>
        <div className="small">{text}</div>
        {note && <div className="muted tiny">{note}</div>}
      </div>
    </div>
  );
}

function LinkBox({ url }) {
  const { t } = useI18n();
  const [qr, setQr] = useState(null);
  const [copied, setCopied] = useState(false);
  // every share has its own code in the link (the address stays the same while the app runs)
  const code = url?.split("/s/")[1]?.split(/[#?]/)[0];
  useEffect(() => {
    if (url) QRCode.toDataURL(url, { margin: 1, width: 360, color: { dark: "#111114", light: "#ffffff" } }).then(setQr);
  }, [url]);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* no clipboard */
    }
  };
  return (
    <div className="share-body">
      <div className="share-qr">{qr ? <img src={qr} alt={t("share.qrAlt")} width={180} height={180} /> : <Spinner />}</div>
      <div className="min0 share-how">
        <div className="muted small">{t("share.how")}</div>
        <button className="share-url mono" onClick={copy} title={t("share.copy")}>
          {copied ? <Check size={13} /> : <Copy size={13} />} <span className="ellipsis">{url}</span>
        </button>
        {code && (
          <div className="share-pass">
            <span className="muted small">{t("share.code")}</span> <span className="mono">{code}</span>
          </div>
        )}
      </div>
    </div>
  );
}

function FilePicker({ onCancel, onShare }) {
  const { t, f } = useI18n();
  const files = useQuery({ queryKey: ["files", "share"], queryFn: () => api("/files?limit=200&offset=0&sort=name") });
  const [q, setQ] = useState("");
  const [sel, setSel] = useState(() => new Set());
  const items = files.data?.items || []; // any file can be shared, also ones Smart Space cannot read (zip, bin)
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

import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUp, Plus, Square, Trash2, TriangleAlert } from "lucide-react";
import { api, sse } from "../api";
import { useI18n } from "../i18n";
import { parseAnswer } from "../answerFormat";
import { go, useBusy, useDrawer, useToast } from "../store";
import OrbStage from "../components/OrbStage";
import { ease, FileTile, MiniOrb, Reveal, spring } from "../components/ui";

const fromServer = (m) => ({ key: `s${m.id}`, role: m.role, content: m.content, citations: m.citations || [], files: [], streaming: false });

export default function Ask({ route }) {
  const { t } = useI18n();
  const qc = useQueryClient();
  const toast = useToast();
  const { setBusy } = useBusy();
  const sessionId = route.param && route.param !== "new" ? Number(route.param) : null;
  const sessions = useQuery({ queryKey: ["sessions"], queryFn: () => api("/chat/sessions?limit=100") });
  const detail = useQuery({ queryKey: ["session", sessionId], queryFn: () => api(`/chat/sessions/${sessionId}`), enabled: !!sessionId, staleTime: 0 });

  const [messages, setMessages] = useState([]);
  const [generating, setGenerating] = useState(false);
  const owned = useRef(null); // session whose messages already live here (a stream we ran)
  const live = useRef(null); // session of the running stream
  const scroller = useRef(null);
  const asked = useRef(null);

  useEffect(() => {
    if (!sessionId) {
      if (!generating) {
        setMessages([]);
        owned.current = null;
      }
      return;
    }
    if (owned.current === sessionId) return;
    if (detail.data?.id === sessionId) {
      setMessages(detail.data.messages.map(fromServer));
      owned.current = sessionId;
    }
  }, [sessionId, detail.data]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const el = scroller.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }, [messages]);

  useEffect(() => () => setBusy(false), [setBusy]);

  async function send(text) {
    const content = text.trim();
    if (!content || generating) return;
    let id = sessionId;
    try {
      if (!id) {
        id = (await api("/chat/sessions", { method: "POST", body: {} })).id;
        owned.current = id;
        window.history.replaceState(null, "", `#/chat/${id}`);
        window.dispatchEvent(new HashChangeEvent("hashchange"));
      }
    } catch (e) {
      toast.error(e, t("error"));
      return;
    }
    owned.current = id;
    live.current = id;
    const ai = { key: `a${Date.now()}`, role: "assistant", content: "", citations: [], files: [], phase: "search", streaming: true };
    setMessages((m) => [...m, { key: `u${Date.now()}`, role: "user", content }, ai]);
    setGenerating(true);
    setBusy(true);
    const patch = (fn) => setMessages((m) => m.map((x) => (x.key === ai.key ? { ...x, ...fn(x) } : x)));
    try {
      for await (const { event, data } of sse(`/chat/sessions/${id}/messages`, { method: "POST", body: { content } })) {
        if (event === "meta") patch(() => ({ searchOnly: data.search_only, model: data.model_id }));
        else if (event === "files") patch(() => ({ files: data.results || [], phase: "read" }));
        else if (event === "token") patch((x) => ({ content: x.content + data.t, phase: "write" }));
        else if (event === "sources") patch(() => ({ citations: data.citations || [] }));
        else if (event === "error") patch(() => ({ error: data.message || data.code }));
        else if (event === "done") patch(() => ({ streaming: false, stopped: data.stopped, stats: data }));
      }
    } catch (e) {
      patch(() => ({ error: e.message }));
    } finally {
      patch(() => ({ streaming: false }));
      setGenerating(false);
      setBusy(false);
      qc.invalidateQueries({ queryKey: ["sessions"] });
      qc.invalidateQueries({ queryKey: ["llm"] });
    }
  }

  // #/chat/new?q=... (from Home, a suggestion or a file)
  useEffect(() => {
    const q = route.query.get("q");
    if (route.param === "new" && q && asked.current !== q) {
      asked.current = q;
      send(q);
    }
    if (route.param !== "new") asked.current = null;
  }, [route.param, route.query]); // eslint-disable-line react-hooks/exhaustive-deps

  const stop = () => live.current && api(`/chat/sessions/${live.current}/stop`, { method: "POST" }).catch(() => {});

  const remove = async (id) => {
    try {
      await api(`/chat/sessions/${id}`, { method: "DELETE" });
      qc.invalidateQueries({ queryKey: ["sessions"] });
      if (id === sessionId) go("chat");
    } catch (e) {
      toast.error(e, t("error"));
    }
  };

  const list = sessions.data?.items || [];

  return (
    <div className="ask">
      <aside className="ask-side">
        <button className="btn primary block" onClick={() => go("chat")}>
          <Plus size={16} /> {t("ask.new")}
        </button>
        <div className="eyebrow" style={{ margin: "22px 10px 8px" }}>
          {t("ask.history")}
        </div>
        {list.length === 0 && <div className="muted small" style={{ padding: "0 10px" }}>{t("ask.noHistory")}</div>}
        <div className="ask-list">
          <AnimatePresence initial={false}>
            {list.map((s) => (
              <motion.div
                key={s.id}
                layout
                initial={{ opacity: 0, x: -10 }}
                animate={{ opacity: 1, x: 0 }}
                exit={{ opacity: 0, height: 0, marginTop: 0 }}
                className={`session ${s.id === sessionId ? "on" : ""}`}
                onClick={() => go("chat", s.id)}
              >
                {s.id === sessionId && <motion.span layoutId="session-ind" className="session-ind" transition={spring} />}
                <span className="ellipsis grow">{s.title || t("ask.untitled")}</span>
                <button
                  className="icon-btn sm del"
                  aria-label={t("ask.delete")}
                  onClick={(e) => {
                    e.stopPropagation();
                    remove(s.id);
                  }}
                >
                  <Trash2 size={13} />
                </button>
              </motion.div>
            ))}
          </AnimatePresence>
        </div>
      </aside>

      <div className="ask-main">
        <div className="ask-scroll" ref={scroller}>
          <div className="ask-col">
            {messages.length === 0 ? (
              <Welcome onPick={send} />
            ) : (
              <div className="thread">
                {messages.map((m) => (m.role === "user" ? <UserMsg key={m.key} m={m} /> : <AiMsg key={m.key} m={m} />))}
              </div>
            )}
          </div>
        </div>
        <Composer onSend={send} onStop={stop} generating={generating} />
      </div>
    </div>
  );
}

function Welcome({ onPick }) {
  const { t } = useI18n();
  const items = ["ask.s1", "ask.s2", "ask.s3", "ask.s4"].map((k) => t(k));
  return (
    <div className="welcome">
      <OrbStage files={8} height={250} className="small" />
      <h1 className="display sm">
        <Reveal text={t("ask.title1")} /> <Reveal text={t("ask.title2")} className="serif iri-text" delay={0.15} />
      </h1>
      <p className="lead">{t("ask.sub")}</p>
      <motion.div className="welcome-grid" key={items[0]} initial="hidden" animate="show" variants={{ show: { transition: { staggerChildren: 0.06, delayChildren: 0.3 } } }}>
        {items.map((s) => (
          <motion.button key={s} className="card prompt" variants={{ hidden: { opacity: 0, y: 12 }, show: { opacity: 1, y: 0, transition: { duration: 0.5, ease } } }} whileHover={{ y: -3 }} whileTap={{ scale: 0.98 }} onClick={() => onPick(s)}>
            {s}
          </motion.button>
        ))}
      </motion.div>
    </div>
  );
}

const UserMsg = memo(function UserMsg({ m }) {
  return (
    <motion.div className="msg-user" initial={{ opacity: 0, y: 14, scale: 0.97 }} animate={{ opacity: 1, y: 0, scale: 1 }} transition={spring}>
      {m.content}
    </motion.div>
  );
});

const CodeBlock = memo(function CodeBlock({ lang, code }) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);
  const copy = () => {
    navigator.clipboard?.writeText(code).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1400);
    }, () => {});
  };
  return (
    <div className="code-block">
      <div className="code-head">
        <span>{lang || "code"}</span>
        <button type="button" className="code-copy" onClick={copy}>{copied ? t("ask.copiedCode") : t("ask.copyCode")}</button>
      </div>
      <pre><code>{code}</code></pre>
    </div>
  );
});

const AiMsg = memo(function AiMsg({ m }) {
  const { t, f } = useI18n();
  const drawer = useDrawer();
  const [hot, setHot] = useState(null);
  const byN = Object.fromEntries((m.citations || []).map((c) => [c.n, c]));
  const cites = (m.citations || []).filter((c, i, all) => all.findIndex((x) => x.n === c.n) === i);
  const blocks = useMemo(() => parseAnswer(m.content), [m.content]);
  const phase = { search: t("ask.searching"), read: t("ask.reading") }[m.phase];
  const openCite = (c) => c && drawer.open(c.file_id, { chunk_id: c.chunk_id, page: c.page, answer: m.content });
  const related = !m.streaming && !m.error && cites.length === 0 && m.files?.length > 0;

  return (
    <motion.div className="msg-ai" initial={{ opacity: 0, y: 14 }} animate={{ opacity: 1, y: 0 }} transition={spring}>
      <MiniOrb size={28} busy={m.streaming} className="ai-avatar" />
      <div className="min0 grow">
        <AnimatePresence>
          {m.streaming && m.files?.length > 0 && (
            <motion.div className="looked" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }}>
              <div className="eyebrow">{t("ask.lookedAt")}</div>
              <motion.div className="row gap6 scroll-x" initial="hidden" animate="show" variants={{ show: { transition: { staggerChildren: 0.05 } } }}>
                {m.files.map((x) => (
                  <motion.span key={x.file_id} className="chip file" variants={{ hidden: { opacity: 0, scale: 0.9 }, show: { opacity: 1, scale: 1 } }}>
                    <FileTile ext={x.ext} size={20} />
                    <span className="ellipsis">{x.name}</span>
                  </motion.span>
                ))}
              </motion.div>
            </motion.div>
          )}
        </AnimatePresence>

        {m.searchOnly && <div className="note amber">{t("ask.searchOnly")}</div>}

        <div className="ai-text">
          {m.content ? (
            blocks.map((b, bi) =>
              b.type === "code" ? (
                <CodeBlock key={bi} lang={b.lang} code={b.code} />
              ) : (
                <Fragment key={bi}>
                  {b.parts.map((p, pi) => {
                    if (p.t === "bold") return <strong key={pi}>{p.v}</strong>;
                    if (p.t === "code") return <code key={pi} className="code-inline">{p.v}</code>;
                    if (p.t !== "cite") return <Fragment key={pi}>{p.v}</Fragment>;
                    const n = p.n;
                    const c = byN[n];
                    // a [n] the backend did not cite (e.g. "[2]" in prose) stays plain text once the answer is done
                    if (!c && !m.streaming) return <Fragment key={pi}>[{n}]</Fragment>;
                    return (
                      <motion.button
                        key={pi}
                        className={`cite ${hot === n ? "hot" : ""}`}
                        title={c ? `${c.name}${c.page ? ` · ${t("ask.page", { n: c.page })}` : ""}` : undefined}
                        initial={{ scale: 0 }}
                        animate={{ scale: 1 }}
                        whileHover={{ scale: 1.15 }}
                        transition={spring}
                        onMouseEnter={() => setHot(n)}
                        onMouseLeave={() => setHot(null)}
                        onClick={() => openCite(c)}
                      >
                        {n}
                      </motion.button>
                    );
                  })}
                </Fragment>
              ),
            )
          ) : m.streaming ? (
            <span className="thinking">
              <span className="shimmer">{phase}</span>
            </span>
          ) : null}
          {m.streaming && m.content && <span className="caret" />}
        </div>

        {m.error && (
          <div className="note red">
            <TriangleAlert size={14} /> {m.error}
          </div>
        )}
        {m.stopped && <div className="muted small" style={{ marginTop: 6 }}>{t("ask.stopped")}</div>}

        {!m.streaming && (cites.length > 0 || related) && (
          <motion.div className="sources" initial="hidden" animate="show" variants={{ show: { transition: { staggerChildren: 0.05 } } }}>
            <div className="eyebrow">{cites.length > 0 ? t("ask.sources") : t("ask.related")}</div>
            <div className="row wrap gap6">
              {cites.length > 0
                ? cites.map((c) => (
                    <motion.button
                      key={c.n}
                      className={`chip src ${hot === c.n ? "hot" : ""}`}
                      variants={{ hidden: { opacity: 0, y: 6 }, show: { opacity: 1, y: 0 } }}
                      whileHover={{ y: -2 }}
                      onMouseEnter={() => setHot(c.n)}
                      onMouseLeave={() => setHot(null)}
                      onClick={() => openCite(c)}
                    >
                      <span className="cite static">{c.n}</span>
                      <span className="ellipsis">{c.name}</span>
                      {c.page ? <span className="muted">{t("ask.page", { n: c.page })}</span> : null}
                    </motion.button>
                  ))
                : m.files.map((x) => (
                    <motion.button key={x.file_id} className="chip src" variants={{ hidden: { opacity: 0, y: 6 }, show: { opacity: 1, y: 0 } }} whileHover={{ y: -2 }} onClick={() => drawer.open(x.file_id, x.snippet ? { chunk_id: x.snippet.chunk_id, page: x.snippet.page } : null)}>
                      <FileTile ext={x.ext} size={20} />
                      <span className="ellipsis">{x.name}</span>
                    </motion.button>
                  ))}
            </div>
          </motion.div>
        )}

        {m.stats?.took_ms ? (
          <div className="muted tiny" style={{ marginTop: 10 }}>
            {t("ask.stats", { s: f.number(Math.round(m.stats.took_ms / 100) / 10), n: f.number(m.stats.tokens_out) })}
            {m.model ? ` · ${m.model}` : ""}
          </div>
        ) : null}
      </div>
    </motion.div>
  );
});

function Composer({ onSend, onStop, generating }) {
  const { t } = useI18n();
  const [text, setText] = useState("");
  const [focused, setFocused] = useState(false);
  const ref = useRef(null);
  const fit = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(180, el.scrollHeight)}px`;
  }, []);
  useEffect(fit, [text, fit]);
  // Re-measure when the width settles (page entrance) and when the web font arrives.
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const ro = new ResizeObserver(() => fit());
    ro.observe(el.parentElement);
    document.fonts?.ready.then(fit);
    el.focus();
    return () => ro.disconnect();
  }, [fit]);
  const submit = () => {
    if (!text.trim()) return;
    onSend(text);
    setText("");
  };
  return (
    <div className="composer">
      <div className="ask-col">
        <div className={`askbar composer-box ${focused || generating ? "focus" : ""} ${generating ? "busy" : ""}`}>
          <textarea
            ref={ref}
            rows={1}
            value={text}
            placeholder={t("ask.placeholder")}
            onChange={(e) => setText(e.target.value)}
            onFocus={() => setFocused(true)}
            onBlur={() => setFocused(false)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                submit();
              }
            }}
          />
          <AnimatePresence mode="wait" initial={false}>
            {generating ? (
              <motion.button key="stop" className="send stop" onClick={onStop} initial={{ scale: 0.5, opacity: 0 }} animate={{ scale: 1, opacity: 1 }} exit={{ scale: 0.5, opacity: 0 }} aria-label={t("ask.stop")}>
                <Square size={13} fill="currentColor" />
              </motion.button>
            ) : (
              <motion.button key="send" className="send" onClick={submit} disabled={!text.trim()} initial={{ scale: 0.5, opacity: 0 }} animate={{ scale: 1, opacity: 1 }} exit={{ scale: 0.5, opacity: 0 }} whileTap={{ scale: 0.9 }} aria-label={t("ask.send")}>
                <ArrowUp size={18} />
              </motion.button>
            )}
          </AnimatePresence>
        </div>
        <div className="askbar-hint">{t("ask.footer")}</div>
      </div>
    </div>
  );
}

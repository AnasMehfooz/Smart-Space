// Search (MVP plan B3): meaning + keyword search, filters in the URL, highlighted snippet, summary, tags, actions.
import { AnimatePresence, motion } from "motion/react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { X } from "lucide-react";
import { absPath, api } from "../api";
import { useI18n } from "../i18n";
import { useDebounced, useDrawer } from "../store";
import { FileActions } from "../components/FileActions";
import { Badge, ease, FileTile, Reveal, Spinner } from "../components/ui";

const TYPES = {
  pdf: ["pdf"],
  word: ["docx", "doc", "odt", "rtf"],
  slides: ["pptx", "ppt"],
  text: ["txt", "md", "csv"],
  image: ["png", "jpg", "jpeg", "webp", "heic", "tif", "tiff", "bmp"],
};
const DOC_TYPES = ["contract", "invoice", "letter", "cv", "lecture", "report", "note", "form", "photo", "other"];
const EXAMPLES = ["rental contract", "Rechnung Laptop", "insurance letter", "Kaffee"];

function setParams(route, changes) {
  const p = new URLSearchParams(route.query);
  for (const [k, v] of Object.entries(changes)) {
    if (v) p.set(k, v);
    else p.delete(k);
  }
  window.history.replaceState(null, "", `#/search${p.toString() ? `?${p}` : ""}`);
  window.dispatchEvent(new HashChangeEvent("hashchange"));
}

export default function Search({ route }) {
  const { t, f } = useI18n();
  const drawer = useDrawer();
  const q = (route.query.get("q") || "").trim();
  const type = route.query.get("type") || "";
  const doc = route.query.get("doc") || "";
  const from = route.query.get("from") || "";
  const to = route.query.get("to") || "";
  const dq = useDebounced(q, 250);
  const ws = useQuery({ queryKey: ["workspace"], queryFn: () => api("/workspace") });
  const body = {
    query: dq,
    mode: "full",
    filters: { ext: type ? TYPES[type] : [], kind: null, folder: null, tags: [], doc_type: doc || null, date_from: from || null, date_to: to || null },
    limit: 20,
  };
  const res = useQuery({
    queryKey: ["search", body],
    queryFn: ({ signal }) => api("/search", { method: "POST", body, signal }),
    enabled: dq.length >= 2,
    placeholderData: keepPreviousData,
  });
  const results = res.data?.results || [];
  const filtered = type || doc || from || to;

  if (!q) {
    return (
      <div className="page-wrap search-empty">
        <h1 className="display">
          <Reveal text={t("search.empty1")} />
          <br />
          <Reveal text={t("search.empty2")} className="serif iri-text" delay={0.2} />
        </h1>
        <motion.div className="suggest" initial="hidden" animate="show" variants={{ show: { transition: { staggerChildren: 0.06, delayChildren: 0.5 } } }}>
          <span className="suggest-label">{t("search.emptySub")}</span>
          {EXAMPLES.map((s) => (
            <motion.button key={s} className="chip" variants={{ hidden: { opacity: 0, y: 8 }, show: { opacity: 1, y: 0 } }} whileHover={{ y: -2 }} onClick={() => setParams(route, { q: s })}>
              {s}
            </motion.button>
          ))}
        </motion.div>
      </div>
    );
  }

  return (
    <div className="page-wrap">
      <motion.div className="filters" initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.5, ease }}>
        <label className="select">
          <span>{t("search.type")}</span>
          <select value={type} onChange={(e) => setParams(route, { type: e.target.value })}>
            <option value="">{t("search.anyType")}</option>
            {Object.keys(TYPES).map((k) => (
              <option key={k} value={k}>
                {t(`type.${k}`)}
              </option>
            ))}
          </select>
        </label>
        <label className="select">
          <span>{t("search.doc")}</span>
          <select value={doc} onChange={(e) => setParams(route, { doc: e.target.value })}>
            <option value="">{t("search.anyDoc")}</option>
            {DOC_TYPES.map((k) => (
              <option key={k} value={k}>
                {f.docType(k)}
              </option>
            ))}
          </select>
        </label>
        <label className="select">
          <span>{t("search.from")}</span>
          <input type="date" value={from} onChange={(e) => setParams(route, { from: e.target.value })} />
        </label>
        <label className="select">
          <span>{t("search.to")}</span>
          <input type="date" value={to} onChange={(e) => setParams(route, { to: e.target.value })} />
        </label>
        {filtered && (
          <button className="btn sm ghost" onClick={() => setParams(route, { type: "", doc: "", from: "", to: "" })}>
            <X size={14} /> {t("search.clear")}
          </button>
        )}
        <span className="grow" />
        <span className="muted small row gap6">
          {res.isFetching && <Spinner size={12} />}
          {res.data && t("search.results", { n: f.number(results.length), ms: f.number(res.data.took_ms) })}
        </span>
      </motion.div>

      {res.data && results.length === 0 && !res.isFetching ? (
        <div className="empty">{t("search.none", { q })}</div>
      ) : (
        <div className="results">
          <AnimatePresence mode="popLayout" initial={false}>
            {results.map((r, i) => (
              <motion.article
                key={`${r.file_id}-${dq}`}
                layout
                className="result"
                initial={{ opacity: 0, y: 14 }}
                animate={{ opacity: 1, y: 0, transition: { duration: 0.45, delay: Math.min(i, 8) * 0.04, ease } }}
                exit={{ opacity: 0, transition: { duration: 0.12 } }}
                onClick={() => drawer.open(r.file_id, r.snippet ? { chunk_id: r.snippet.chunk_id, page: r.snippet.page } : null)}
              >
                <div className="row gap10">
                  <FileTile ext={r.ext} size={40} />
                  <div className="min0 grow">
                    <div className="result-name ellipsis">{r.name}</div>
                    <div className="muted small ellipsis">
                      {r.rel_path}
                      {r.snippet?.page ? ` · ${t("act.page", { n: r.snippet.page })}` : ""}
                    </div>
                  </div>
                  {r.doc_type && <Badge tone="ink">{f.docType(r.doc_type)}</Badge>}
                </div>
                {r.snippet?.text && <p className="snippet" dangerouslySetInnerHTML={{ __html: r.snippet.text }} />}
                {r.summary && <p className="result-summary">{r.summary}</p>}
                {r.tags?.length > 0 && (
                  <div className="row wrap gap6">
                    {r.tags.slice(0, 5).map((tg) => (
                      <span key={tg} className="tag ai">
                        #{tg}
                      </span>
                    ))}
                  </div>
                )}
                <FileActions path={absPath(ws.data?.root_path, r.rel_path)} fileId={r.file_id} />
              </motion.article>
            ))}
          </AnimatePresence>
        </div>
      )}
    </div>
  );
}

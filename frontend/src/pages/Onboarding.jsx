// First start (MVP plan B3): welcome + privacy promise → pick a folder → this PC + AI models → Open Smart Space.
import { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowLeft, ArrowRight, Check, ChevronDown, CloudOff, Cpu, FolderOpen, HardDrive, ShieldCheck, Sparkles } from "lucide-react";
import { api, catalogList, isDesktop, pickFolder, shortGpu } from "../api";
import { useI18n } from "../i18n";
import { useDownloadEvents, useToast } from "../store";
import OrbStage from "../components/OrbStage";
import { Badge, ease, MiniOrb, Reveal, Segmented, Spinner, spring } from "../components/ui";

const STEPS = ["welcome", "folder", "models"];

export default function Onboarding({ onDone }) {
  const { t, lang, setLang } = useI18n();
  const [step, setStep] = useState(0);
  const [dir, setDir] = useState(1);
  const to = (s) => {
    setDir(s > step ? 1 : -1);
    setStep(s);
  };
  return (
    <div className="ob">
      <header className="ob-top">
        <span className="brand">
          <MiniOrb size={22} />
          <span>Smart Space</span>
        </span>
        <ol className="ob-steps" aria-label="Steps">
          {STEPS.map((s, i) => (
            <li key={s} className={`ob-stepdot ${i === step ? "on" : ""} ${i < step ? "done" : ""}`}>
              {i === step && <motion.span layoutId="ob-ind" className="ob-ind" transition={spring} />}
              <span className="ob-num">{i < step ? <Check size={12} /> : i + 1}</span>
              <span className="ob-label">{t(`ob.step.${s}`)}</span>
            </li>
          ))}
        </ol>
        <Segmented id="ob-lang" label={t("lang.label")} small value={lang} onChange={setLang} options={[["en", "EN"], ["de", "DE"]]} />
      </header>

      <AnimatePresence mode="wait" custom={dir} initial={false}>
        <motion.main
          key={step}
          className="ob-body"
          custom={dir}
          initial={{ opacity: 0, x: 48 * dir, filter: "blur(8px)" }}
          animate={{ opacity: 1, x: 0, filter: "blur(0px)" }}
          exit={{ opacity: 0, x: -48 * dir, filter: "blur(6px)" }}
          transition={{ duration: 0.45, ease }}
        >
          {step === 0 && <Welcome onNext={() => to(1)} />}
          {step === 1 && <Folder onBack={() => to(0)} onNext={() => to(2)} />}
          {step === 2 && <Models onBack={() => to(1)} onDone={onDone} />}
        </motion.main>
      </AnimatePresence>
    </div>
  );
}

function Welcome({ onNext }) {
  const { t } = useI18n();
  const promises = [
    [Cpu, "ob.p1", "ob.p1b"],
    [CloudOff, "ob.p2", "ob.p2b"],
    [ShieldCheck, "ob.p3", "ob.p3b"],
  ];
  return (
    <div className="ob-welcome">
      <OrbStage files={12} height={300} />
      <motion.div className="eyebrow centered" initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: 0.15, duration: 0.8 }}>
        {t("ob.eyebrow")}
      </motion.div>
      <h1 className="display">
        <Reveal text={t("ob.title1")} /> <Reveal text={t("ob.title2")} className="serif iri-text" delay={0.22} />
      </h1>
      <motion.p key={t("ob.sub")} className="lead" initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.45, duration: 0.8, ease }}>
        {t("ob.sub")}
      </motion.p>
      <motion.div className="promises" initial="hidden" animate="show" variants={{ show: { transition: { staggerChildren: 0.1, delayChildren: 0.6 } } }}>
        {promises.map(([Icon, a, b]) => (
          <motion.div key={a} className="promise" variants={{ hidden: { opacity: 0, y: 14 }, show: { opacity: 1, y: 0, transition: { duration: 0.6, ease } } }}>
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
      <motion.button className="btn primary lg" onClick={onNext} initial={{ opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 1, duration: 0.6, ease }} whileTap={{ scale: 0.97 }}>
        {t("ob.start")} <ArrowRight size={17} />
      </motion.button>
    </div>
  );
}

function Folder({ onBack, onNext }) {
  const { t } = useI18n();
  const qc = useQueryClient();
  const ws = useQuery({ queryKey: ["workspace"], queryFn: () => api("/workspace") });
  const current = ws.data?.root_path || null;
  const [path, setPath] = useState("");
  const [error, setError] = useState(null);
  const [replaceOld, setReplaceOld] = useState(null);
  const [busy, setBusy] = useState(false);
  const desktop = isDesktop();

  useEffect(() => {
    if (current && !path) setPath(current);
  }, [current]); // eslint-disable-line react-hooks/exhaustive-deps

  const choose = async () => {
    try {
      const p = await pickFolder();
      if (p) {
        setPath(p);
        setError(null);
        setReplaceOld(null);
      }
    } catch (e) {
      setError(String(e?.message || e));
    }
  };

  const save = async (replace = false) => {
    const root = path.trim();
    if (!root) return;
    if (root === current && !replace) return onNext();
    setBusy(true);
    setError(null);
    try {
      await api("/workspace", { method: "PUT", body: { root_path: root, ...(replace ? { replace: true } : {}) } });
      await qc.invalidateQueries();
      onNext();
    } catch (e) {
      if (e.code === "WORKSPACE_EXISTS") setReplaceOld(current || "");
      else setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="ob-card">
      <motion.div className="ob-icon" initial={{ scale: 0.6, rotate: -8, opacity: 0 }} animate={{ scale: 1, rotate: 0, opacity: 1 }} transition={{ type: "spring", stiffness: 260, damping: 18, delay: 0.1 }}>
        <FolderOpen size={30} />
      </motion.div>
      <h1 className="display sm">{t("ob.folderTitle")}</h1>
      <p className="lead">{t("ob.folderSub")}</p>

      {desktop ? (
        <div className="folder-pick">
          <AnimatePresence mode="wait" initial={false}>
            {path ? (
              <motion.div key="chosen" className="folder-chosen" initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }}>
                <FolderOpen size={18} className="muted" />
                <span className="mono grow ellipsis" title={path}>
                  {path}
                </span>
                <button className="btn sm" onClick={choose}>
                  {t("ob.chooseAnother")}
                </button>
              </motion.div>
            ) : (
              <motion.button key="pick" className="folder-drop" onClick={choose} initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -8 }} whileHover={{ y: -2 }} whileTap={{ scale: 0.98 }}>
                <FolderOpen size={22} /> {t("ob.choose")}
              </motion.button>
            )}
          </AnimatePresence>
        </div>
      ) : (
        <label className="field wide">
          <FolderOpen size={16} className="muted" />
          <input
            value={path}
            onChange={(e) => {
              setPath(e.target.value);
              setReplaceOld(null);
            }}
            placeholder={t("ob.pathPlaceholder")} aria-label={t("ob.pathLabel")} onKeyDown={(e) => e.key === "Enter" && save()} />
        </label>
      )}
      {current && path === current && <p className="muted small" style={{ marginTop: 10 }}>{t("ob.current")}</p>}

      <AnimatePresence>
        {error && (
          <motion.div className="note red" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }}>
            {error}
          </motion.div>
        )}
        {replaceOld != null && (
          <motion.div className="note amber col-note" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }}>
            <span>{t("ob.replace", { old: replaceOld })}</span>
          </motion.div>
        )}
      </AnimatePresence>

      <div className="ob-nav">
        <button className="btn ghost" onClick={onBack}>
          <ArrowLeft size={16} /> {t("ob.back")}
        </button>
        {replaceOld != null ? (
          // One question, two answers: keep the folder Smart Space already reads, or switch to the new one.
          <div className="row gap10">
            <button
              className="btn"
              onClick={() => {
                setPath(replaceOld);
                setReplaceOld(null);
              }}
              disabled={busy}
            >
              {t("ob.keepOld")}
            </button>
            <button className="btn primary" onClick={() => save(true)} disabled={busy}>
              {busy ? <Spinner size={14} /> : null} {t("ob.replaceYes")} <ArrowRight size={16} />
            </button>
          </div>
        ) : (
          <button className="btn primary" onClick={() => save(false)} disabled={!path.trim() || busy}>
            {busy ? <Spinner size={14} /> : null} {t("ob.continue")} <ArrowRight size={16} />
          </button>
        )}
      </div>
    </div>
  );
}

const ROLES = ["embedding", "llm"];

/** Default per role: the active model, else an installed one, else a copy already on this PC, else the recommendation. */
function defaultFor(models, role) {
  const of = models.filter((m) => m.role === role);
  return (
    of.find((m) => m.is_active) ||
    of.find((m) => m.status === "installed") ||
    of.find((m) => m.local_copy && m.fits_hardware) ||
    of.find((m) => m.local_copy) ||
    of.find((m) => m.recommended) ||
    of[0]
  );
}

function Models({ onBack, onDone }) {
  const { t, f } = useI18n();
  const qc = useQueryClient();
  const toast = useToast();
  const hw = useQuery({ queryKey: ["hardware"], queryFn: () => api("/system/hardware") });
  const catalog = useQuery({
    queryKey: ["catalog"],
    queryFn: () => api("/models/catalog"),
    refetchInterval: (q) => (catalogList(q.state.data).some((m) => m.status === "downloading") ? 1500 : false),
  });
  const [choice, setChoice] = useState({});
  const [open, setOpen] = useState(null);
  const [busy, setBusy] = useState(false);
  const [starting, setStarting] = useState(false);
  const all = catalogList(catalog.data);
  const sel = Object.fromEntries(ROLES.map((r) => [r, all.find((m) => m.id === choice[r]) || defaultFor(all, r)]));

  const progress = useDownloadEvents(async (event, data) => {
    const m = all.find((x) => x.id === data.model_id);
    if (event === "completed") {
      toast.ok(t("model.done", { name: m?.display_name || data.model_id }));
      // a model chosen here becomes the one in use, even if another of its role was installed before
      if (m && ROLES.some((r) => sel[r]?.id === m.id)) {
        await api(`/models/${m.id}/activate`, { method: "POST", body: { confirm_reindex: true } }).catch(() => {});
        qc.invalidateQueries({ queryKey: ["catalog"] });
      }
    }
    if (event === "failed") toast.error({ message: data.message }, t("model.failed"));
  });

  const pending = ROLES.map((r) => sel[r]).filter((m) => m && !(m.status === "installed" && m.is_active));
  const allLocal = pending.length > 0 && pending.every((m) => m.status === "installed" || m.local_copy);
  const found = ROLES.map((r) => sel[r]).filter((m) => m && m.status !== "installed" && m.local_copy).length;
  const searchReady = all.some((m) => m.role === "embedding" && m.is_active);
  const working = pending.some((m) => m.status === "downloading" || progress[m.id]);

  const install = async () => {
    setBusy(true);
    try {
      for (const m of pending) {
        if (m.status === "installed") await api(`/models/${m.id}/activate`, { method: "POST", body: { confirm_reindex: true } });
        else if (m.status !== "downloading") await api(`/models/${m.id}/download`, { method: "POST" });
      }
    } catch (e) {
      toast.error(e, t("error"));
    } finally {
      setBusy(false);
      qc.invalidateQueries({ queryKey: ["catalog"] });
    }
  };

  const cancel = (id) =>
    api(`/models/${id}/cancel`, { method: "POST" })
      .then(() => qc.invalidateQueries({ queryKey: ["catalog"] }))
      .catch((e) => toast.error(e, t("error")));

  const start = async () => {
    setStarting(true);
    try {
      await api("/index/start", { method: "POST" }).catch(() => {});
      await Promise.all([qc.refetchQueries({ queryKey: ["catalog"] }), qc.refetchQueries({ queryKey: ["workspace"] })]);
      onDone();
    } finally {
      setStarting(false);
    }
  };

  const d = hw.data;
  const gpu = d?.best_gpu;
  const others = (d?.gpus || []).filter((g) => !gpu || g.name !== gpu.name);

  return (
    <div className="ob-card wide">
      <h1 className="display sm">{t("ob.modelsTitle")}</h1>
      <p className="lead">{t("ob.modelsSub")}</p>

      <motion.div className="hw-card" initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.1, duration: 0.6, ease }}>
        {!d ? (
          <Spinner />
        ) : (
          <>
            <div className="hw-main">
              <div className="eyebrow iri-text">{t("ob.usedForAi")}</div>
              <div className="gpu-name">{gpu ? shortGpu(gpu.name) : "CPU"}</div>
              <div className="muted small">{gpu ? t("ob.vram", { v: f.bytes((gpu.vram_mb || 0) * 1048576) }) : t("ob.noGpu")}</div>
            </div>
            <div className="hw-facts">
              <span>
                <Cpu size={14} /> {d.cpu_name?.replace(/\(R\)|\(TM\)/g, "").replace(/\s+/g, " ").trim()}
              </span>
              <span>
                <HardDrive size={14} /> {t("ob.ram", { v: f.bytes((d.ram_total_mb || 0) * 1048576) })}
              </span>
              {others.length > 0 && <span className="muted">+ {others.map((g) => shortGpu(g.name)).join(", ")}</span>}
              <Badge tone="ink">{t("ob.tier", { n: d.tier })}</Badge>
            </div>
          </>
        )}
      </motion.div>

      <motion.div className="role-list" initial="hidden" animate="show" variants={{ show: { transition: { staggerChildren: 0.08, delayChildren: 0.2 } } }}>
        {ROLES.map((role) => {
          const m = sel[role];
          if (!m) return null;
          const p = progress[m.id] || (m.status === "downloading" ? m.download : null);
          const local = p?.source === "local" || (p && !p.bytes_done && m.local_copy);
          const pct = p?.bytes_total ? Math.round((p.bytes_done / p.bytes_total) * 100) : 0;
          const options = all.filter((x) => x.role === role);
          return (
            <motion.div key={role} className="role" variants={{ hidden: { opacity: 0, y: 12 }, show: { opacity: 1, y: 0, transition: { duration: 0.5, ease } } }}>
              <div className="role-head">
                <div className="min0 grow">
                  <div className="eyebrow">{t(`role.${role}`)}</div>
                  <div className="role-name">{m.display_name}</div>
                  <div className="muted small">
                    {f.bytes(m.size_bytes)} · {t(`role.${role}.why`)}
                  </div>
                </div>
                <div className="role-state">
                  {m.is_active ? (
                    <Badge tone="green">
                      <Check size={11} /> {t("model.active")}
                    </Badge>
                  ) : m.status === "installed" ? (
                    <Badge tone="ink">{t("model.installed")}</Badge>
                  ) : m.local_copy ? (
                    <Badge tone="iri">{t("model.local")}</Badge>
                  ) : (
                    <Badge>{t("model.download", { size: f.bytes(m.size_bytes) })}</Badge>
                  )}
                  {!m.fits_hardware && <Badge tone="amber">{t("model.slow")}</Badge>}
                  {options.length > 1 && !p && (
                    <button className="btn sm ghost" onClick={() => setOpen(open === role ? null : role)}>
                      {t("model.change")} <ChevronDown size={14} style={{ transform: open === role ? "rotate(180deg)" : "none", transition: "transform .25s" }} />
                    </button>
                  )}
                </div>
              </div>
              {p && (
                <div className="dl">
                  <div className="bar thin">
                    <motion.span className={`moving ${local ? "iri" : ""}`} initial={false} animate={{ width: p.queued ? "4%" : `${Math.max(3, pct)}%` }} transition={{ duration: 0.5, ease }} />
                  </div>
                  <div className="row between gap10">
                    <div className="tiny muted">{p.queued ? t("model.queued") : local ? t("model.copying", { p: pct }) : t("model.downloading", { p: pct, speed: f.bytes(p.speed_bps || 0) })}</div>
                    <button className="btn sm ghost" onClick={() => cancel(m.id)}>
                      {t("model.cancel")}
                    </button>
                  </div>
                </div>
              )}
              <AnimatePresence initial={false}>
                {open === role && (
                  <motion.div className="role-options" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }} transition={{ duration: 0.3, ease }}>
                    {options.map((o) => (
                      <button
                        key={o.id}
                        className={`role-option ${o.id === m.id ? "on" : ""}`}
                        onClick={() => {
                          setChoice((c) => ({ ...c, [role]: o.id }));
                          setOpen(null);
                        }}
                      >
                        <span className="radio" />
                        <span className="grow min0">
                          <span className="role-option-name">{o.display_name}</span>
                          <span className="muted tiny"> · {f.bytes(o.size_bytes)}</span>
                        </span>
                        {o.status === "installed" && <Badge tone="ink">{t("model.installed")}</Badge>}
                        {o.status !== "installed" && o.local_copy && <Badge tone="iri">{t("model.local")}</Badge>}
                        {o.recommended && <Badge tone="blue">{t("model.recommended")}</Badge>}
                        {!o.fits_hardware && <Badge tone="amber">{t("model.slow")}</Badge>}
                      </button>
                    ))}
                  </motion.div>
                )}
              </AnimatePresence>
            </motion.div>
          );
        })}
      </motion.div>
      <p className="muted tiny" style={{ marginTop: 10 }}>
        {t("ob.ocr")}
      </p>

      {found > 0 && pending.length > 0 && !working && (
        <p className="found-line">
          <Sparkles size={14} /> {t("ob.found", { n: found })}
        </p>
      )}

      <div className="ob-nav">
        <button className="btn ghost" onClick={onBack}>
          <ArrowLeft size={16} /> {t("ob.back")}
        </button>
        <div className="row gap10">
          {pending.length > 0 && !working && (
            <button className={`btn ${searchReady ? "" : "primary"}`} onClick={install} disabled={busy}>
              {busy ? <Spinner size={14} /> : allLocal ? <HardDrive size={15} /> : null} {allLocal ? t("ob.installLocal") : t("ob.install")}
            </button>
          )}
          {working && (
            <span className="muted small row gap6">
              <Spinner size={13} /> {t("ob.installing")}
            </span>
          )}
          <button className="btn primary" onClick={start} disabled={!searchReady || starting} title={searchReady ? undefined : t("ob.needSearch")}>
            {starting ? <Spinner size={14} /> : null} {t("ob.go")} <ArrowRight size={16} />
          </button>
        </div>
      </div>
      {searchReady && pending.some((m) => m.role === "llm") && working && <p className="muted tiny right">{t("ob.llmLater")}</p>}
    </div>
  );
}

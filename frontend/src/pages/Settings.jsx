// Settings: everything the user can set in one place (folder, AI models, summaries, sharing, language, start with
// Windows), then the privacy part (what is stored, delete the index, read the folder again).
import { useEffect } from "react";
import { motion } from "motion/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Cpu, EyeOff, FolderOpen, Languages, Power, Share2, Sparkles, X } from "lucide-react";
import { api, catalogList, getAutostart, isDesktop, onShellEvent, openFile, pickFolder, quickShortcut, setAutostart } from "../api";
import { useI18n } from "../i18n";
import { useToast } from "../store";
import { InView, Reveal, Segmented, Spinner } from "../components/ui";
import Privacy from "./Privacy";

export default function Settings() {
  const { t } = useI18n();
  return (
    <div className="page-wrap settings-page">
      <header className="page-head">
        <h1 className="display sm left">
          <Reveal text={t("settings.title1")} /> <Reveal text={t("settings.title2")} className="serif iri-text" delay={0.15} />
        </h1>
        <motion.p className="muted" initial={{ opacity: 0 }} animate={{ opacity: 1 }} transition={{ delay: 0.3 }}>
          {t("settings.sub")}
        </motion.p>
      </header>

      <Group title={t("settings.general")}>
        <FolderRow />
        <SkippedRow />
        <ModelsRow />
        <SummariesRow />
      </Group>

      <Group title={t("settings.sharing")}>
        <SharingRow />
      </Group>

      <Group title={t("settings.app")} note={<AppNote />}>
        <LanguageRow />
        {isDesktop() && <AutostartRow />}
      </Group>

      <Privacy />
    </div>
  );
}

function Group({ title, note, children }) {
  return (
    <section className="section">
      <InView className="section-head">
        <h2 className="h2">{title}</h2>
      </InView>
      <InView className="set-list">{children}</InView>
      {note}
    </section>
  );
}

function Row({ icon: Icon, title, sub, children }) {
  return (
    <div className="set-row">
      <span className="set-icon">
        <Icon size={17} />
      </span>
      <div className="min0 grow">
        <div className="set-title">{title}</div>
        {sub && <div className="muted small set-sub">{sub}</div>}
      </div>
      {children && <div className="set-ctrl">{children}</div>}
    </div>
  );
}

function Switch({ on, onChange, label, disabled }) {
  return (
    <button type="button" role="switch" aria-checked={on} aria-label={label} disabled={disabled} className={`switch ${on ? "on" : ""}`} onClick={() => onChange(!on)}>
      <span className="switch-knob" />
    </button>
  );
}

/** The backend settings with a setter that saves one key and updates the cache. */
function useSettings() {
  const { t } = useI18n();
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({ queryKey: ["settings"], queryFn: () => api("/settings") });
  const set = async (patch) => {
    try {
      const s = await api("/settings", { method: "PUT", body: patch });
      qc.setQueryData(["settings"], s);
    } catch (e) {
      toast.error(e, t("error"));
    }
  };
  return [q.data, set];
}

function FolderRow() {
  const { t } = useI18n();
  const qc = useQueryClient();
  const toast = useToast();
  const ws = useQuery({ queryKey: ["workspace"], queryFn: () => api("/workspace") });
  const path = ws.data?.root_path;

  const change = async () => {
    let p;
    try {
      p = await pickFolder();
    } catch (e) {
      return toast.error(e, t("error"));
    }
    if (!p || p === path) return;
    const save = (replace) => api("/workspace", { method: "PUT", body: { root_path: p, ...(replace ? { replace: true } : {}) } });
    try {
      await save(false);
    } catch (e) {
      if (e.code !== "WORKSPACE_EXISTS") return toast.error(e, t("error"));
      if (!window.confirm(t("settings.folderReplace", { old: path || "", now: p }))) return;
      try {
        await save(true);
      } catch (e2) {
        return toast.error(e2, t("error"));
      }
    }
    toast.ok(t("settings.folderChanged"));
    qc.invalidateQueries();
  };

  return (
    <Row icon={FolderOpen} title={t("settings.folder")} sub={path ? <span className="mono">{path}</span> : t("settings.noFolder")}>
      {path && isDesktop() && (
        <button className="btn sm ghost" onClick={() => openFile(path).catch(() => {})}>
          {t("settings.open")}
        </button>
      )}
      {isDesktop() && (
        <button className="btn sm" onClick={change}>
          {t("settings.change")}
        </button>
      )}
    </Row>
  );
}

/** Folders inside the workspace that Smart Space leaves out (privacy): their files leave the index at once. */
function SkippedRow() {
  const { t, f } = useI18n();
  const qc = useQueryClient();
  const toast = useToast();
  const ws = useQuery({ queryKey: ["workspace"], queryFn: () => api("/workspace") });
  const ex = useQuery({ queryKey: ["exclusions"], queryFn: () => api("/workspace/exclusions") });
  const root = ws.data?.root_path;
  const mine = (ex.data || []).filter((e) => !e.builtin);
  if (!root) return null;

  const refresh = () => ["exclusions", "files", "index-status", "privacy"].forEach((k) => qc.invalidateQueries({ queryKey: [k] }));
  const add = async () => {
    try {
      const picked = await pickFolder();
      if (!picked) return;
      const base = root.replace(/[\\/]+$/, "");
      if (!picked.toLowerCase().startsWith(`${base.toLowerCase()}\\`)) return toast.error({ message: t("settings.skipOutside", { root }) }, t("error"));
      const rel = picked.slice(base.length + 1).replace(/\\/g, "/");
      const r = await api("/workspace/exclusions", { method: "POST", body: { pattern: `${rel}/**` } });
      toast.ok(t("settings.skipAdded", { n: f.number(r.files_removed || 0) }));
      refresh();
    } catch (e) {
      toast.error(e, t("error"));
    }
  };
  const remove = async (id) => {
    try {
      await api(`/workspace/exclusions/${id}`, { method: "DELETE" });
      refresh();
    } catch (e) {
      toast.error(e, t("error"));
    }
  };

  return (
    <Row icon={EyeOff} title={t("settings.skip")} sub={mine.length ? null : t("settings.skipNone")}>
      <div className="set-models">
        {mine.map((e) => (
          <span key={e.id} className="chip">
            <span className="mono">{e.pattern.replace(/\/\*\*$/, "")}</span>
            <button className="chip-x" aria-label={t("settings.skipRemove")} title={t("settings.skipRemove")} onClick={() => remove(e.id)}>
              <X size={12} />
            </button>
          </span>
        ))}
        {isDesktop() && (
          <button className="btn sm" onClick={add}>
            {t("settings.skipAdd")}
          </button>
        )}
      </div>
    </Row>
  );
}

function ModelsRow() {
  const { t, f } = useI18n();
  const catalog = useQuery({ queryKey: ["catalog"], queryFn: () => api("/models/catalog") });
  const active = catalogList(catalog.data).filter((m) => m.is_active);
  return (
    <Row icon={Cpu} title={t("settings.models")} sub={t("settings.modelsSub")}>
      {catalog.isLoading ? (
        <Spinner />
      ) : (
        <div className="set-models">
          {active.map((m) => (
            <span key={m.id} className="chip" title={t(`role.${m.role}`, {}, m.role)}>
              {m.display_name} <span className="muted">· {f.bytes(m.size_bytes)}</span>
            </span>
          ))}
          {active.length === 0 && <span className="muted small">{t("settings.noModels")}</span>}
        </div>
      )}
    </Row>
  );
}

function SummariesRow() {
  const { t } = useI18n();
  const [s, set] = useSettings();
  if (!s) return null;
  return (
    <Row icon={Sparkles} title={t("settings.summaries")} sub={t("settings.summariesSub")}>
      <Switch on={!!s.summaries_enabled} label={t("settings.summaries")} onChange={(v) => set({ summaries_enabled: v })} />
    </Row>
  );
}

function SharingRow() {
  const { t } = useI18n();
  const [s, set] = useSettings();
  if (!s) return null;
  return (
    <Row icon={Share2} title={t("settings.share")} sub={t("share.off.cf")}>
      <Switch on={s.sharing_enabled === true} label={t("settings.share")} onChange={(v) => set({ sharing_enabled: v })} />
    </Row>
  );
}

function LanguageRow() {
  const { t, lang, setLang } = useI18n();
  return (
    <Row icon={Languages} title={t("settings.language")} sub={t("settings.languageSub")}>
      <Segmented id="set-lang" small label={t("settings.language")} value={lang} onChange={setLang} options={[["en", "English"], ["de", "Deutsch"]]} />
    </Row>
  );
}

/** Start with Windows, kept in step with the same switch in the tray menu. */
function AutostartRow() {
  const { t } = useI18n();
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({ queryKey: ["autostart"], queryFn: getAutostart });
  useEffect(() => onShellEvent("autostart-changed", (on) => qc.setQueryData(["autostart"], !!on)), [qc]);
  const change = async (on) => {
    try {
      qc.setQueryData(["autostart"], await setAutostart(on));
    } catch (e) {
      toast.error(e, t("error"));
    }
  };
  return (
    <Row icon={Power} title={t("settings.autostart")} sub={t("settings.autostartSub")}>
      <Switch on={q.data === true} disabled={q.isLoading} label={t("settings.autostart")} onChange={change} />
    </Row>
  );
}

function AppNote() {
  const { t } = useI18n();
  const sc = useQuery({ queryKey: ["quick-shortcut"], queryFn: quickShortcut, staleTime: Infinity });
  return <p className="muted small set-note">{t("settings.appNote", { shortcut: sc.data || "Alt+Space" })}</p>;
}

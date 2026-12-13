// Open / Show in folder / Copy path / Details for one file, and the animated status badge.
import { AnimatePresence, motion } from "motion/react";
import { AlertTriangle, Check, Clock, Copy, ExternalLink, FolderSearch, PanelRight, SkipForward } from "lucide-react";
import { isDesktop, openFile, revealFile } from "../api";
import { useI18n } from "../i18n";
import { useDrawer, useToast } from "../store";
import { Spinner } from "./ui";

export function FileActions({ path, fileId, details = true, small = true }) {
  const { t } = useI18n();
  const toast = useToast();
  const drawer = useDrawer();
  const run = async (fn) => {
    if (!isDesktop()) return toast.error({ message: t("act.desktopOnly") }, t("act.open"));
    try {
      await fn(path);
    } catch (e) {
      toast.error({ message: String(e?.message || e) }, t("error"));
    }
  };
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(path);
      toast.ok(t("act.copied"));
    } catch (e) {
      toast.error(e, t("error"));
    }
  };
  const cls = `btn ${small ? "sm" : ""}`;
  const stop = (fn) => (e) => {
    e.stopPropagation();
    fn();
  };
  return (
    <div className="file-actions">
      <button className={cls} onClick={stop(() => run(openFile))} disabled={!path}>
        <ExternalLink size={14} /> {t("act.open")}
      </button>
      <button className={cls} onClick={stop(() => run(revealFile))} disabled={!path}>
        <FolderSearch size={14} /> {t("act.reveal")}
      </button>
      <button className={`${cls} ghost`} onClick={stop(copy)} disabled={!path}>
        <Copy size={14} /> {t("act.copy")}
      </button>
      {details && (
        <button className={`${cls} ghost`} onClick={stop(() => drawer.open(fileId))}>
          <PanelRight size={14} /> {t("act.details")}
        </button>
      )}
    </div>
  );
}

const ICON = { indexed: Check, pending: Clock, skipped: SkipForward, error: AlertTriangle };
const TONE = { indexed: "green", pending: "", processing: "blue", skipped: "amber", error: "red" };

/** Indexed / Queued / Processing / Skipped (reason as tooltip) / Error, with a soft swap animation. */
export function StatusBadge({ status, reason, message }) {
  const { f } = useI18n();
  const Icon = ICON[status];
  const title = status === "skipped" ? f.skip(reason) : status === "error" ? message : undefined;
  return (
    <AnimatePresence mode="wait" initial={false}>
      <motion.span
        key={status}
        className={`badge ${TONE[status] ?? ""}`}
        title={title}
        initial={{ opacity: 0, scale: 0.8, y: 4 }}
        animate={{ opacity: 1, scale: 1, y: 0 }}
        exit={{ opacity: 0, scale: 0.8, y: -4 }}
        transition={{ duration: 0.22 }}
      >
        {status === "processing" ? <Spinner size={10} /> : Icon ? <Icon size={11} /> : null}
        {f.status(status)}
      </motion.span>
    </AnimatePresence>
  );
}

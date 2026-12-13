// Answers the desktop shell: "close-requested" (window X) and "show-file" (Shift+Enter in quick search).
import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "motion/react";
import { MonitorDown, Power } from "lucide-react";
import { hideMain, onShellEvent, quickShortcut, quitApp } from "../api";
import { useI18n } from "../i18n";
import { go, useDrawer } from "../store";

const KEY = "ssv1.closeAction"; // "tray" | "quit" once the user ticked "Don't ask again"

function savedAction() {
  try {
    return localStorage.getItem(KEY);
  } catch {
    return null;
  }
}

/** The close question. Lives in the main window for onboarding and the app alike. */
export function CloseDialog() {
  const { t } = useI18n();
  const [asking, setAsking] = useState(false);
  const [remember, setRemember] = useState(false);
  const [shortcut, setShortcut] = useState("Alt+Space");

  useEffect(() => {
    quickShortcut()
      .then((s) => s && setShortcut(s))
      .catch(() => {});
    return onShellEvent("close-requested", () => {
      const action = savedAction();
      if (action === "tray") hideMain();
      else if (action === "quit") quitApp();
      else setAsking(true);
    });
  }, []);

  const choose = (action) => {
    if (remember) {
      try {
        localStorage.setItem(KEY, action);
      } catch {
        /* no storage */
      }
    }
    setAsking(false);
    if (action === "tray") hideMain();
    else quitApp();
  };

  return createPortal(
    <AnimatePresence>
      {asking && (
        <>
          <motion.div className="scrim" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }} onClick={() => setAsking(false)} />
          <motion.div className="modal" role="alertdialog" aria-modal="true" initial={{ opacity: 0, scale: 0.94, y: 12 }} animate={{ opacity: 1, scale: 1, y: 0 }} exit={{ opacity: 0, scale: 0.96, y: 8 }} transition={{ type: "spring", stiffness: 340, damping: 28 }}>
            <span className="modal-icon calm">
              <MonitorDown size={20} />
            </span>
            <h2 className="h2">{t("close.title")}</h2>
            <p className="muted">{t("close.body", { shortcut })}</p>
            <label className="check">
              <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
              {t("close.remember")}
            </label>
            <div className="row gap10 modal-actions">
              <button className="btn" onClick={() => choose("quit")}>
                <Power size={15} /> {t("close.quit")}
              </button>
              <button className="btn primary" autoFocus onClick={() => choose("tray")}>
                {t("close.tray")}
              </button>
            </div>
          </motion.div>
        </>
      )}
    </AnimatePresence>,
    document.body,
  );
}

/** Quick search's Shift+Enter: the shell brings this window up; open that file's panel on Home. */
export function ShowFileListener() {
  const drawer = useDrawer();
  const open = useRef(drawer.open);
  open.current = drawer.open;
  useEffect(
    () =>
      onShellEvent("show-file", (p) => {
        if (!p?.file_id) return;
        go("home");
        open.current(p.file_id);
      }),
    [],
  );
  return null;
}

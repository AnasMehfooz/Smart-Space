// Answers the desktop shell: "show-file" (Shift+Enter in quick search). Closing the window hides it to the tray
// (the shell does that itself); "Quit Smart Space" in the tray menu quits.
import { useEffect, useRef } from "react";
import { onShellEvent } from "../api";
import { go, useDrawer } from "../store";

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

// Follows the Windows theme. In a browser, CSS does it alone (prefers-color-scheme, default accent).
// In the desktop app the shell reads Windows' own settings (light/dark and the accent palette from
// Settings > Personalization > Colors) and this writes them onto <html>. It reads them again when the
// window gets focus, so a change in Windows shows up as soon as you come back to the app.
import { isDesktop, onFocus } from "./api";

const SHADES = ["light3", "light2", "light1", "base", "dark1", "dark2", "dark3"];

async function apply() {
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    const t = await invoke("system_theme");
    const root = document.documentElement;
    root.style.colorScheme = t.dark ? "dark" : "light";
    (t.accent || []).forEach((c, i) => SHADES[i] && root.style.setProperty(`--sys-${SHADES[i]}`, c));
    window.dispatchEvent(new Event("system-theme"));
  } catch {
    /* an older shell without system_theme: CSS keeps following prefers-color-scheme */
  }
}

/** Starts following the Windows theme. Call once at start. */
export function followSystemTheme() {
  if (!isDesktop()) return;
  apply();
  onFocus(apply);
  import("@tauri-apps/api/window").then((m) => m.getCurrentWindow().onThemeChanged(apply)).catch(() => {});
}

/** The Windows accent shades as set on <html> (light3 … dark3), e.g. palette().base. */
export function palette() {
  const s = getComputedStyle(document.documentElement);
  return Object.fromEntries(SHADES.map((k) => [k, s.getPropertyValue(`--sys-${k}`).trim() || "#0078d4"]));
}

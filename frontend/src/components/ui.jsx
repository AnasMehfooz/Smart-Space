// Small shared pieces: text reveal, count-up, file tiles, the CSS mini orb, segmented control, badges.
import { Fragment, useEffect, useRef, useState } from "react";
import { animate, motion } from "motion/react";

export const ease = [0.22, 1, 0.36, 1];
export const spring = { type: "spring", stiffness: 380, damping: 32 };
export const softSpring = { type: "spring", stiffness: 220, damping: 26 };

/** Words slide up out of a mask, one after another. Replays when the text changes (e.g. language). */
export function Reveal({ text, className = "", delay = 0, step = 0.07 }) {
  const words = text.split(" ");
  return (
    <span className={`reveal ${className}`} aria-label={text}>
      <span key={text} aria-hidden="true">
        {words.map((w, i) => (
          <Fragment key={i}>
            <span className="reveal-w">
              <motion.span
                initial={{ y: "110%", opacity: 0, filter: "blur(8px)" }}
                animate={{ y: "0%", opacity: 1, filter: "blur(0px)" }}
                transition={{ duration: 0.8, delay: delay + i * step, ease }}
              >
                {w}
              </motion.span>
            </span>
            {i < words.length - 1 ? " " : null}
          </Fragment>
        ))}
      </span>
    </span>
  );
}

/** Animated number. */
export function Count({ value, format = (n) => n }) {
  const [shown, setShown] = useState(0);
  const prev = useRef(0);
  useEffect(() => {
    if (value == null) return undefined;
    const c = animate(prev.current, value, { duration: 1.2, ease, onUpdate: (v) => setShown(v) });
    prev.current = value;
    return () => c.stop();
  }, [value]);
  return <>{value == null ? "–" : format(Math.round(shown))}</>;
}

const TINTS = {
  pdf: "#f04438",
  doc: "#2e6bff",
  docx: "#2e6bff",
  odt: "#2e6bff",
  rtf: "#2e6bff",
  xls: "#12a150",
  xlsx: "#12a150",
  csv: "#12a150",
  ppt: "#f97316",
  pptx: "#f97316",
  txt: "#6b7280",
  md: "#6b7280",
  png: "#8b5cf6",
  jpg: "#8b5cf6",
  jpeg: "#8b5cf6",
  webp: "#8b5cf6",
  gif: "#8b5cf6",
  heic: "#8b5cf6",
  tif: "#8b5cf6",
  tiff: "#8b5cf6",
};
export const tintFor = (ext) => TINTS[(ext || "").toLowerCase()] || "#64748b";

export function FileTile({ ext, size = 40 }) {
  const label = (ext || "?").replace(/^\./, "").slice(0, 4).toUpperCase();
  return (
    <span className="tile" style={{ width: size, height: size, "--tint": tintFor(ext), fontSize: Math.max(8, size * 0.24) }}>
      {label}
    </span>
  );
}

/** Iridescent CSS sphere: brand mark, AI avatar, and the stand-in while the 3D scene loads. */
export function MiniOrb({ size = 24, busy = false, className = "" }) {
  return <span className={`mini-orb ${busy ? "busy" : ""} ${className}`} style={{ "--s": `${size}px` }} aria-hidden="true" />;
}

/** Segmented control with a sliding indicator. options: [[value, label], ...] */
export function Segmented({ id, value, onChange, options, small = false, label }) {
  return (
    <div className={`seg ${small ? "small" : ""}`} role="tablist" aria-label={label}>
      {options.map(([v, text]) => (
        <button key={v} role="tab" aria-selected={v === value} className={`seg-item ${v === value ? "on" : ""}`} onClick={() => onChange(v)}>
          {v === value && <motion.span layoutId={`seg-${id}`} className="seg-ind" transition={spring} />}
          <span className="seg-text">{text}</span>
        </button>
      ))}
    </div>
  );
}

export function Badge({ tone = "", children, title }) {
  return (
    <span className={`badge ${tone}`} title={title}>
      {children}
    </span>
  );
}

export function Spinner({ size = 14 }) {
  return <span className="spinner" style={{ width: size, height: size }} aria-hidden="true" />;
}

/** Card that fades/slides in when it scrolls into view. */
export function InView({ children, className = "", delay = 0, as = "div", ...rest }) {
  const M = motion[as];
  return (
    <M
      className={className}
      initial={{ opacity: 0, y: 18 }}
      whileInView={{ opacity: 1, y: 0 }}
      viewport={{ once: true, margin: "-40px" }}
      transition={{ duration: 0.6, delay, ease }}
      {...rest}
    >
      {children}
    </M>
  );
}

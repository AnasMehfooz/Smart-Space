// Loads the 3D scene lazily (three.js is big) and fades it in over a CSS stand-in.
import { lazy, Suspense, useState } from "react";
import { motion } from "motion/react";
import { useReducedMotion } from "../store";
import { ease, MiniOrb } from "./ui";

const Orb = lazy(() => import("./Orb"));

export default function OrbStage({ files, active, height = 380, className = "" }) {
  const calm = useReducedMotion();
  const [ready, setReady] = useState(false);
  const standIn = <MiniOrb size={Math.round(height * 0.42)} busy={active} className="orb-standin" />;
  return (
    <div className={`stage ${active ? "active" : ""} ${className}`} style={{ height }}>
      <div className="stage-glow" aria-hidden="true" />
      {!ready && <div className="stage-center">{standIn}</div>}
      <motion.div className="stage-canvas" initial={{ opacity: 0, scale: 0.94 }} animate={ready ? { opacity: 1, scale: 1 } : {}} transition={{ duration: 1.1, ease }}>
        <Suspense fallback={null}>
          <Orb files={files} active={active} calm={calm} onReady={() => setReady(true)} fallback={<div className="stage-center">{standIn}</div>} />
        </Suspense>
      </motion.div>
    </div>
  );
}

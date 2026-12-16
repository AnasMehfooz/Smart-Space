// The 3D hero: an iridescent core (your space) with your files orbiting it as little paper cards.
// It swirls faster while you type, while Smart Space reads files, or while it answers.
// Its colours are the Windows accent shades, so it changes with Settings > Personalization > Colors.
// It draws nothing while the window is hidden (in the tray or minimised), so it costs no GPU there.
import { useEffect, useMemo, useRef, useState } from "react";
import { Canvas, useFrame } from "@react-three/fiber";
import { ContactShadows, Environment, Lightformer, MeshDistortMaterial, RoundedBox } from "@react-three/drei";
import * as THREE from "three";
import { palette } from "../theme";

const tintsOf = (p) => [p.base, p.light1, p.dark1, p.light2, p.base, p.light1];

/** True while the page is on screen. */
function usePageVisible() {
  const [visible, setVisible] = useState(() => document.visibilityState === "visible");
  useEffect(() => {
    const update = () => setVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", update);
    return () => document.removeEventListener("visibilitychange", update);
  }, []);
  return visible;
}

/** A band of accent shades that fades to white at the poles. */
function iridescentTexture(p) {
  const c = document.createElement("canvas");
  c.width = 1024;
  c.height = 512;
  const g = c.getContext("2d");
  const h = g.createLinearGradient(0, 0, 1024, 0);
  const stops = [p.light2, p.light1, p.light3, p.base, p.light2, p.light2];
  stops.forEach((s, i) => h.addColorStop(i / (stops.length - 1), s));
  g.fillStyle = h;
  g.fillRect(0, 0, 1024, 512);
  const v = g.createLinearGradient(0, 0, 0, 512);
  v.addColorStop(0, "rgba(255,255,255,0.9)");
  v.addColorStop(0.32, "rgba(255,255,255,0.18)");
  v.addColorStop(0.62, "rgba(255,255,255,0.08)");
  v.addColorStop(1, "rgba(255,255,255,0.7)");
  g.fillStyle = v;
  g.fillRect(0, 0, 1024, 512);
  const tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace;
  tex.wrapS = THREE.RepeatWrapping;
  tex.anisotropy = 4;
  return tex;
}

function Core({ active, calm, colors }) {
  const mesh = useRef();
  const mat = useRef();
  const tex = useMemo(() => iridescentTexture(colors), [colors]);
  useFrame((state, dt) => {
    const k = calm ? 0 : 1;
    mesh.current.rotation.y += dt * 0.18 * k;
    mesh.current.rotation.z = Math.sin(state.clock.elapsedTime * 0.25) * 0.12 * k;
    if (mat.current) mat.current.distort = THREE.MathUtils.damp(mat.current.distort, calm ? 0.2 : active ? 0.44 : 0.27, 2.5, dt);
    const pulse = active && !calm ? 1 + Math.sin(state.clock.elapsedTime * 4) * 0.015 : 1;
    mesh.current.scale.setScalar(THREE.MathUtils.damp(mesh.current.scale.x, pulse, 6, dt));
  });
  return (
    <mesh ref={mesh}>
      <sphereGeometry args={[1, 160, 160]} />
      <MeshDistortMaterial
        ref={mat}
        speed={calm ? 0 : 1.3}
        distort={0.27}
        radius={1}
        map={tex}
        emissiveMap={tex}
        emissive="#ffffff"
        emissiveIntensity={0.5}
        roughness={0.28}
        metalness={0}
        clearcoat={1}
        clearcoatRoughness={0.06}
        iridescence={0.6}
        iridescenceIOR={1.4}
        iridescenceThicknessRange={[200, 900]}
        envMapIntensity={0.35}
      />
    </mesh>
  );
}

function Card({ tint, phase, calm }) {
  const ref = useRef();
  useFrame((state) => {
    if (!calm) ref.current.position.y = Math.sin(state.clock.elapsedTime * 0.9 + phase) * 0.1;
  });
  return (
    <group ref={ref}>
      <RoundedBox args={[0.36, 0.46, 0.035]} radius={0.03} smoothness={4}>
        <meshPhysicalMaterial color="#e4e7f0" roughness={0.45} clearcoat={0.5} clearcoatRoughness={0.25} envMapIntensity={0.35} />
      </RoundedBox>
      <mesh position={[0, 0.13, 0.019]}>
        <planeGeometry args={[0.26, 0.055]} />
        <meshBasicMaterial color={tint} toneMapped={false} />
      </mesh>
      {[
        [-0.015, 0.035, 0.22],
        [-0.035, -0.005, 0.18],
        [-0.005, -0.045, 0.24],
        [-0.045, -0.085, 0.16],
      ].map(([x, y, w], i) => (
        <mesh key={i} position={[x, y, 0.019]}>
          <planeGeometry args={[w, 0.016]} />
          <meshBasicMaterial color={i % 2 ? "#cfd3de" : "#c1c6d3"} />
        </mesh>
      ))}
    </group>
  );
}

function Ring({ count, active, calm, colors }) {
  const spin = useRef();
  const speed = useRef(0.12);
  const items = useMemo(
    () =>
      Array.from({ length: count }, (_, i) => {
        const a = (i / count) * Math.PI * 2;
        const r = 2.15 + (i % 3) * 0.14;
        return { a, r, tint: tintsOf(colors)[i % 6], phase: i * 1.7 };
      }),
    [count, colors],
  );
  useFrame((_, dt) => {
    if (calm) return;
    speed.current = THREE.MathUtils.damp(speed.current, active ? 0.75 : 0.12, 1.8, dt);
    spin.current.rotation.y += dt * speed.current;
  });
  return (
    <group rotation={[0.36, 0, -0.14]}>
      <group ref={spin}>
        {items.map((it, i) => (
          <group key={i} position={[Math.cos(it.a) * it.r, 0, Math.sin(it.a) * it.r]} rotation={[0, Math.PI / 2 - it.a, 0]}>
            <Card tint={it.tint} phase={it.phase} calm={calm} />
          </group>
        ))}
      </group>
    </group>
  );
}

/** Follows the pointer anywhere on the page with a soft lag. */
function Rig({ children, calm }) {
  const ref = useRef();
  useFrame((state, dt) => {
    if (calm) return;
    const { x, y } = state.pointer;
    ref.current.rotation.y = THREE.MathUtils.damp(ref.current.rotation.y, x * 0.28, 2.2, dt);
    ref.current.rotation.x = THREE.MathUtils.damp(ref.current.rotation.x, -y * 0.14, 2.2, dt);
  });
  return <group ref={ref}>{children}</group>;
}

export default function Orb({ files = 10, active = false, calm = false, onReady, fallback = null }) {
  const count = Math.max(6, Math.min(16, files || 0));
  const [colors, setColors] = useState(palette);
  const visible = usePageVisible();
  useEffect(() => {
    const update = () => setColors(palette());
    window.addEventListener("system-theme", update);
    return () => window.removeEventListener("system-theme", update);
  }, []);
  return (
    <Canvas
      className="orb-canvas"
      frameloop={visible ? "always" : "never"}
      dpr={[1, 2]}
      camera={{ position: [0, 0.35, 8.2], fov: 32 }}
      gl={{ antialias: true, alpha: true, powerPreference: "high-performance" }}
      flat
      eventSource={document.getElementById("root")}
      eventPrefix="client"
      onCreated={() => onReady?.()}
      fallback={fallback}
    >
      <ambientLight intensity={0.6} />
      <directionalLight position={[2, 5, 5]} intensity={1.6} />
      <directionalLight position={[-4, -2, 3]} intensity={0.5} color={colors.light3} />
      <Rig calm={calm}>
        <Core active={active} calm={calm} colors={colors} />
        <Ring count={count} active={active} calm={calm} colors={colors} />
      </Rig>
      <ContactShadows position={[0, -2.05, 0]} opacity={0.22} scale={10} blur={2.8} far={4.5} resolution={512} color="#1b1f3a" />
      <Environment resolution={256} frames={1}>
        <color attach="background" args={["#f6f5fb"]} />
        <Lightformer form="rect" intensity={2} position={[0, 5, -3]} scale={[12, 3, 1]} color="#ffffff" />
        <Lightformer form="rect" intensity={1.2} position={[-5, 0, 1]} rotation-y={Math.PI / 2} scale={[8, 6, 1]} color={colors.light2} />
        <Lightformer form="rect" intensity={1.2} position={[5, 0, 1]} rotation-y={-Math.PI / 2} scale={[8, 6, 1]} color={colors.light1} />
        <Lightformer form="ring" intensity={3} position={[1.5, 2, 6]} scale={1.6} color="#ffffff" />
      </Environment>
    </Canvas>
  );
}

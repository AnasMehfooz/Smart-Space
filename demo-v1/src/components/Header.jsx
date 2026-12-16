// App header on every page: the brand and the four pages (Home, Chat, Share, Settings). Nothing else: search lives
// in Chat and in the quick search (Alt+Space), reading progress on Home, the language in Settings.
import { motion } from "motion/react";
import { House, MessageCircle, Settings, Share2 } from "lucide-react";
import { useI18n } from "../i18n";
import { MiniOrb, spring } from "./ui";

const ITEMS = [
  ["home", House],
  ["chat", MessageCircle],
  ["share", Share2],
  ["settings", Settings],
];

export default function Header({ route }) {
  const { t } = useI18n();
  return (
    <motion.header className="nav" initial={{ y: -24, opacity: 0 }} animate={{ y: 0, opacity: 1 }} transition={{ duration: 0.7, ease: [0.22, 1, 0.36, 1] }}>
      <a className="brand" href="#/home">
        <MiniOrb size={22} />
        <span>Smart Space</span>
      </a>
      <nav className="pill" aria-label="Main">
        {ITEMS.map(([id, Icon]) => (
          <a key={id} href={`#/${id}`} className={`pill-item ${route.page === id ? "on" : ""}`} aria-current={route.page === id ? "page" : undefined}>
            {route.page === id && <motion.span layoutId="nav-ind" className="pill-ind" transition={spring} />}
            <Icon size={15} />
            <span className="pill-text">{t(`nav.${id}`)}</span>
          </a>
        ))}
      </nav>
    </motion.header>
  );
}

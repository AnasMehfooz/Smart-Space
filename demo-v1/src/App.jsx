import { useEffect, useState } from "react";
import { AnimatePresence, motion } from "motion/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, catalogList, health } from "./api";
import { useI18n } from "./i18n";
import { BusyProvider, DrawerProvider, go, LiveProvider, useRoute } from "./store";
import Header from "./components/Header";
import FilePanel from "./components/FilePanel";
import Toasts from "./components/Toasts";
import { CloseDialog, ShowFileListener } from "./components/ShellBridge";
import { MiniOrb, Segmented, Spinner } from "./components/ui";
import Onboarding from "./pages/Onboarding";
import Home from "./pages/Home";
import Search from "./pages/Search";
import Chat from "./pages/Chat";
import Privacy from "./pages/Privacy";
import Share from "./pages/Share";

const PAGES = { home: Home, search: Search, chat: Chat, share: Share, privacy: Privacy };

export default function App() {
  const route = useRoute();
  const h = useQuery({ queryKey: ["health"], queryFn: health, retry: false, refetchInterval: (q) => (q.state.status === "success" ? 15000 : 2000) });
  return (
    <>
      {h.isPending || (h.isSuccess && !h.data?.ready) ? (
        <Splash />
      ) : h.isError ? (
        <Offline />
      ) : (
        <LiveProvider>
          <BusyProvider>
            <DrawerProvider>
              <Shell route={route} />
            </DrawerProvider>
          </BusyProvider>
        </LiveProvider>
      )}
      <Toasts />
      <CloseDialog />
    </>
  );
}

function Splash() {
  return (
    <div className="splash">
      <MiniOrb size={40} busy />
    </div>
  );
}

function Shell({ route }) {
  const qc = useQueryClient();
  const ws = useQuery({ queryKey: ["workspace"], queryFn: () => api("/workspace") });
  const catalog = useQuery({ queryKey: ["catalog"], queryFn: () => api("/models/catalog") });
  const known = ws.isSuccess && catalog.isSuccess;
  // Route guard (MVP plan B3): no folder or no active search model -> onboarding. Once shown, it stays until the
  // user presses "Open Smart Space", even when the search model becomes active in the middle of it.
  const needs = known && (!ws.data || !catalogList(catalog.data).some((m) => m.role === "embedding" && m.is_active));
  const [latched, setLatched] = useState(false);
  useEffect(() => {
    if (needs || route.page === "onboarding") setLatched(true);
  }, [needs, route.page]);

  useEffect(() => {
    window.scrollTo({ top: 0 });
  }, [route.page]);

  if (!known) return <Splash />;
  if (needs || latched) {
    return (
      <Onboarding
        onDone={() => {
          setLatched(false);
          qc.invalidateQueries();
          go("home");
        }}
      />
    );
  }

  const page = PAGES[route.page] ? route.page : "home";
  const Page = PAGES[page];
  return (
    <>
      <Header route={{ ...route, page }} />
      <AnimatePresence mode="wait">
        <motion.main
          key={page}
          className={`main page-${page === "chat" ? "ask" : page}`}
          initial={{ opacity: 0, y: 14, filter: "blur(8px)" }}
          animate={{ opacity: 1, y: 0, filter: "blur(0px)" }}
          exit={{ opacity: 0, y: -10, filter: "blur(6px)" }}
          transition={{ duration: 0.4, ease: [0.22, 1, 0.36, 1] }}
        >
          <Page route={route} />
        </motion.main>
      </AnimatePresence>
      <FilePanel />
      <ShowFileListener />
    </>
  );
}

function Offline() {
  const { t, lang, setLang } = useI18n();
  return (
    <div className="offline">
      <div className="offline-lang">
        <Segmented id="lang-off" small value={lang} onChange={setLang} options={[["en", "EN"], ["de", "DE"]]} />
      </div>
      <motion.div className="offline-card" initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.8, ease: [0.22, 1, 0.36, 1] }}>
        <motion.div animate={{ y: [0, -8, 0] }} transition={{ duration: 5, repeat: Infinity, ease: "easeInOut" }}>
          <MiniOrb size={88} className="dim" />
        </motion.div>
        <h1 className="display sm">{t("offline.title")}</h1>
        <p className="lead">{t("offline.body")}</p>
        <pre className="code">.\demo-v1\start-app.ps1</pre>
        <div className="row gap6 muted small">
          <Spinner size={12} /> {t("offline.retry")}
        </div>
      </motion.div>
    </div>
  );
}

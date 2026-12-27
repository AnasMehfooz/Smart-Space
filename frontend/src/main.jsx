import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import "./styles.css";
import "./screens.css";
import App from "./App";
import ErrorBoundary from "./components/ErrorBoundary";
import Quick from "./pages/Quick";
import { initBackend, isQuickWindow } from "./api";
import { I18nProvider } from "./i18n";
import { followSystemTheme } from "./theme";
import { ToastProvider } from "./store";

const qc = new QueryClient({ defaultOptions: { queries: { retry: 1, refetchOnWindowFocus: false, staleTime: 5000 } } });

// The shell's Alt+Space window loads /quick: the quick search instead of the whole app.
const quick = isQuickWindow();
if (quick) document.documentElement.classList.add("quick-window");

// Light/dark and the accent colour follow Windows (Settings > Personalization > Colors).
followSystemTheme();

// In the desktop app, take the backend token from the shell before the first request.
initBackend().finally(() => {
  createRoot(document.getElementById("root")).render(
    <StrictMode>
      <QueryClientProvider client={qc}>
        <I18nProvider>
          <ToastProvider>
            <ErrorBoundary>{quick ? <Quick /> : <App />}</ErrorBoundary>
          </ToastProvider>
        </I18nProvider>
      </QueryClientProvider>
    </StrictMode>,
  );
});

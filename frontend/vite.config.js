import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Port 5173 is what the desktop shell (frontend/src-tauri) loads in dev mode. Requests go to the backend
// through the /api proxy (same origin), so no CORS entry is needed.
const backend = `http://127.0.0.1:${process.env.SS_PORT || 8765}`;

export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: {
    host: "localhost",
    port: 5173,
    strictPort: true,
    proxy: { "/api": { target: backend, changeOrigin: true } },
  },
  build: { chunkSizeWarningLimit: 1600 },
});

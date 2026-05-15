import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Localhost-only per Phase 0 Group E. Backend runs on 127.0.0.1:8000;
// the dev server proxies REST + WS to it so the SPA can use relative URLs.
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: false,
      },
      "/ws": {
        target: "ws://127.0.0.1:8000",
        ws: true,
        changeOrigin: false,
      },
    },
  },
  preview: {
    host: "127.0.0.1",
    port: 5173,
  },
});

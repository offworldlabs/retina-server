import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Vendored CommonJS (see vendor/edsc-timeline/NOTICE.md). The build converts it
// wherever it lies, but the dev server only inside node_modules unless told to.
const EDSC_TIMELINE = fileURLToPath(new URL("./vendor/edsc-timeline/index.js", import.meta.url));

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: { "@edsc/timeline": EDSC_TIMELINE },
  },
  optimizeDeps: {
    include: ["@edsc/timeline"],
  },
  test: {
    environment: "jsdom",
    globals: true,
    // So `App.css?raw` reaches the theme tests as its text. Vitest stubs every
    // CSS import with an empty string by default, the raw query included.
    css: true,
    setupFiles: ["@testing-library/jest-dom/vitest", "./src/test/setupStorage.ts"],
    alias: {
      "@edsc/timeline": fileURLToPath(new URL("./src/test/stubs/edscTimeline.tsx", import.meta.url)),
    },
  },
  build: {
    // Vite 5's default, kept so that the same browsers can still run the console.
    target: ["es2020", "edge88", "firefox78", "chrome87", "safari14"],
    rolldownOptions: {
      output: {
        // A group takes its modules' dependencies too, and an earlier group
        // takes them first, so React stays out of the chart chunk. Scripts
        // only: leaflet.css stays with the page that imports it.
        codeSplitting: {
          groups: [
            { name: "vendor-react", test: /node_modules[\\/](react|react-dom|react-router|react-router-dom)[\\/].*\.[cm]?js$/ },
            { name: "vendor-charts", test: /node_modules[\\/]recharts[\\/].*\.[cm]?js$/ },
            { name: "vendor-leaflet", test: /node_modules[\\/]leaflet[\\/].*\.[cm]?js$/ },
            { name: "vendor-timeline", test: /vendor[\\/]edsc-timeline[\\/].*\.[cm]?js$/ },
          ],
        },
      },
    },
  },
  server: {
    port: 5174,
    proxy: {
      // With the slash, as nginx matches it: the admin console's /api-docs is a page.
      "/api/": "http://localhost:8000",
      "/ws": { target: "ws://localhost:8000", ws: true },
    },
  },
});

import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Served at /varsel by the web image (web.py, demo/Dockerfile), so assets resolve relative to
// that prefix. Build output goes to dist/, which demo/Dockerfile copies into the image.
// public/ (manifest, service worker, icons) is copied to the output root, i.e. served at
// /varsel/sw.js, /varsel/manifest.webmanifest, etc.
export default defineConfig({
  plugins: [react()],
  base: '/varsel/',
  build: {
    outDir: 'dist',
    // Two entry documents, i.e. a Vite MPA. The privacy page is a SECOND HTML ENTRY rather than a
    // client route because the app has no router and the server (web.py) has no SPA fallback — a client route
    // would 404 server-side on a direct hit, which is exactly how a privacy page is reached (a link
    // in a push, a pasted URL). Emitting personvern/index.html instead lets the server's directory index
    // serve it at /varsel/personvern/; demo/Dockerfile copies dist/ wholesale, so nothing else has
    // to know it exists.
    rollupOptions: {
      input: {
        main: 'index.html',
        personvern: 'personvern/index.html',
      },
    },
  },
  server: {
    proxy: {
      // Local dev: `uvicorn main:app` in disruptions/api serves the data + push endpoints.
      '/varsel-api': 'http://localhost:8000',
      // The rush-outlook panel is served by the Togmelding API, not this app's own (the policy
      // lives with the pushes it describes) — so dev needs the second prefix too, or the panel
      // 404s locally and looks like a server that has nothing to say.
      '/rushvarsel-api': 'http://localhost:8000',
    },
  },
});

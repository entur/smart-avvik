import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Served at /rushvarsel by the web image (web.py, demo/Dockerfile), so assets resolve relative to
// that prefix. Build output goes to dist/, which demo/Dockerfile copies into the image.
// Note the push notifications that carry travellers here link to `/rushvarsel` without a
// trailing slash, which web.py redirects to `/rushvarsel/`. Pushes sent before 2026-10-22 name `/togmelding`,
// which togvarsel.py redirects here.
export default defineConfig({
  plugins: [react()],
  base: '/rushvarsel/',
  build: {
    outDir: 'dist',
  },
  server: {
    proxy: {
      // Local dev: `uvicorn main:app` in disruptions/api serves the forecast endpoints.
      '/rushvarsel-api': 'http://localhost:8000',
      // The feedback widget posts to the SHARED /varsel-api endpoint (see api.ts).
      '/varsel-api': 'http://localhost:8000',
    },
  },
});

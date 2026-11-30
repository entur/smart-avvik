import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Served at /demo by the web image's nginx (demo/Dockerfile), so assets resolve relative to
// that prefix. Build output goes to dist/, which demo/Dockerfile copies into the image.
export default defineConfig({
  plugins: [react()],
  base: '/demo/',
  build: {
    outDir: 'dist',
  },
  server: {
    proxy: {
      // Local dev: `uvicorn main:app` in disruptions/api serves the data endpoints.
      '/demo-api': 'http://localhost:8000',
    },
  },
});

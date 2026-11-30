import { defineConfig, loadEnv } from 'vite';
import react from '@vitejs/plugin-react';

// Served at /meldinger by the web image's nginx (demo/Dockerfile), so assets resolve relative to
// that prefix. Build output goes to dist/, which demo/Dockerfile copies into the image.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'MELDINGER_');
  return {
    plugins: [react()],
    base: '/meldinger/',
    build: {
      outDir: 'dist',
    },
    server: {
      proxy: {
        // Local dev: `uvicorn main:app` in disruptions/api serves the replay endpoints.
        '/meldinger-api': env.MELDINGER_API_URL || 'http://localhost:8000',
      },
    },
  };
});

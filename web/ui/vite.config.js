import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// The built UI is served by FastAPI from /assets/ (see web/Dockerfile),
// so asset URLs are rooted there and files land at the dist root.
export default defineConfig({
  plugins: [react()],
  base: '/assets/',
  build: { assetsDir: '' },
  server: {
    proxy: { '/api': 'http://127.0.0.1:18001' },
  },
});

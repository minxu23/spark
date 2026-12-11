import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';
import { fileURLToPath } from 'node:url';

export default defineConfig({
  plugins: [react()],
  publicDir: false,
  build: {
    outDir: 'dist-cloud',
    rollupOptions: { input: fileURLToPath(new URL('./cloud.html', import.meta.url)) },
  },
});

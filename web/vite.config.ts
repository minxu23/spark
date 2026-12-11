import react from '@vitejs/plugin-react';
import type { HttpProxy, ProxyOptions } from 'vite';
import { defineConfig } from 'vite';
import { createCloudApiHandler } from './server.mjs';

const upstream = new URL(process.env.SPARK_SERVER_URL || 'http://127.0.0.1:8760');

function proxyOptions(rewriteCsp = false): ProxyOptions {
  return {
    target: upstream.origin,
    changeOrigin: true,
    configure(proxy: HttpProxy.Server) {
      proxy.on('proxyReq', (proxyReq, req) => {
        proxyReq.setHeader('host', upstream.host);
        if (req.headers.origin) {
          proxyReq.setHeader('origin', upstream.origin);
        }
        if (process.env.SPARK_API_TOKEN) {
          proxyReq.setHeader('authorization', `Bearer ${process.env.SPARK_API_TOKEN}`);
        }
      });
      if (rewriteCsp) {
        proxy.on('proxyRes', (proxyRes) => {
          const csp = proxyRes.headers['content-security-policy'];
          if (typeof csp === 'string') {
            proxyRes.headers['content-security-policy'] = csp.replace(
              /frame-ancestors\s+'none'/i,
              "frame-ancestors 'self'",
            );
          }
        });
      }
    },
  };
}

export default defineConfig({
  plugins: [react(), {
    name: 'spark-cloud-proxy',
    configureServer(server) {
      const handleCloudApi = createCloudApiHandler();
      server.middlewares.use((req, res, next) => {
        if (!handleCloudApi(req, res)) next();
      });
    },
  }],
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: false,
    proxy: {
      '/api': proxyOptions(false),
      '/read': proxyOptions(true),
      '/summit/api': proxyOptions(false),
      '/summit/static': proxyOptions(false),
      '/insight/api': proxyOptions(false),
      '/insight/deck': proxyOptions(true),
      '/insight/static': proxyOptions(false),
      '/review/api': proxyOptions(false),
      '/review/static': proxyOptions(false),
      '/static': proxyOptions(false),
    },
  },
});

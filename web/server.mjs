import fs from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_DIST = path.join(__dirname, 'dist');
const DEFAULT_UPSTREAM = process.env.SPARK_SERVER_URL || 'http://127.0.0.1:8760';

const LOCAL_HOSTNAMES = new Set(['127.0.0.1', 'localhost', '::1']);
const UNSAFE_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.mjs': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.woff2': 'font/woff2',
  '.woff': 'font/woff',
  '.ico': 'image/x-icon',
};

const PROXY_PREFIXES = [
  '/api',
  '/read',
  '/summit/api',
  '/summit/static',
  '/insight/api',
  '/insight/deck',
  '/insight/static',
  '/review/api',
  '/review/static',
  '/static',
];

const CLOUD_API_PREFIX = '/cloud-api';
const CLOUD_API_METHODS = new Map([
  ['/health', ['GET']],
  ['/auth/login', ['POST']],
  ['/auth/register', ['POST']],
  ['/auth/logout', ['POST']],
  ['/catalog', ['GET']],
  ['/latest', ['GET']],
  ['/public/file', ['GET']],
  ['/account/nickname', ['PUT']],
  ['/square', ['GET']],
  ['/recommend', ['POST', 'DELETE']],
  ['/recommendations', ['GET']],
  ['/private/tree', ['GET']],
  ['/private/usage', ['GET']],
  ['/private/file', ['GET', 'PUT', 'DELETE']],
  ['/private/trash', ['GET']],
  ['/workbench/settings', ['PUT']],
  ['/workbench/reports', ['GET', 'POST']],
  ['/workbench/meeting-topics', ['POST']],
  ['/workbench/transcriptions', ['POST', 'PUT']],
  ['/workbench/transcription-links', ['POST']],
  ['/workbench/subscriptions', ['GET', 'POST']],
  ['/workbench/subscription-inbox', ['GET']],
  ['/workbench/subscription-library', ['GET']],
  ['/suggestions', ['GET', 'POST']],
  ['/merge-offers', ['GET']],
  ['/reading/flags', ['GET', 'PUT']],
  ['/reading/jottings', ['GET', 'POST', 'PUT']],
  ['/reading/annotations', ['GET', 'PUT']],
]);
const TRASH_ITEM_ROUTE = /^\/private\/trash\/[0-9]{8}-[0-9]{6}-[a-f0-9]{16}(\/restore)?$/;

function cloudMethods(route) {
  if (/^\/follows\/[A-Za-z0-9_-]+$/.test(route)) return ['PUT', 'DELETE'];
  if (/^\/suggestions\/[A-Za-z0-9_-]{1,64}$/.test(route)) return ['DELETE'];
  if (/^\/merge-offers\/[A-Za-z0-9_-]{1,64}$/.test(route)) return ['POST'];
  if (/^\/workbench\/subscriptions\/[0-9a-f]{32}$/.test(route)) return ['PUT', 'DELETE'];
  if (/^\/workbench\/subscriptions\/[0-9a-f]{32}\/items$/.test(route)) return ['GET'];
  if (/^\/workbench\/subscriptions\/[0-9a-f]{32}\/candidates$/.test(route)) return ['GET', 'POST'];
  if (/^\/workbench\/meeting-topics\/[0-9a-f]{32}$/.test(route)) return ['GET'];
  if (/^\/workbench\/transcriptions\/[0-9a-f]{32}$/.test(route)) return ['DELETE'];
  const trashItem = TRASH_ITEM_ROUTE.exec(route);
  if (trashItem) return [trashItem[1] ? 'POST' : 'DELETE'];
  return CLOUD_API_METHODS.get(route);
}

export function extractHostname(hostHeader = '') {
  const host = String(hostHeader).trim().toLowerCase();
  if (!host) return '';
  if (host.startsWith('[')) {
    return host.slice(1).split(']', 1)[0];
  }
  const firstColon = host.indexOf(':');
  if (firstColon !== -1 && host.indexOf(':', firstColon + 1) === -1) {
    return host.slice(0, firstColon);
  }
  return host;
}

export function isProxyPath(pathname) {
  return PROXY_PREFIXES.some(
    (prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`),
  );
}

export function shouldRelaxFrameAncestors(pathname) {
  return (
    pathname === '/read' ||
    pathname.startsWith('/read/') ||
    pathname === '/insight/deck' ||
    pathname.startsWith('/insight/deck/')
  );
}

function sendJson(res, statusCode, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(statusCode, {
    'Content-Type': 'application/json; charset=utf-8',
    'Content-Length': Buffer.byteLength(body),
    'X-Content-Type-Options': 'nosniff',
  });
  res.end(body);
}

function checkLocalRequest(req, res) {
  const host = req.headers.host || '';
  if (!LOCAL_HOSTNAMES.has(extractHostname(host))) {
    sendJson(res, 403, { error: '只接受本机访问' });
    return false;
  }
  const method = (req.method || 'GET').toUpperCase();
  if (UNSAFE_METHODS.has(method)) {
    const origin = req.headers.origin;
    if (origin !== undefined) {
      const normalized = String(origin).replace(/\/+$/, '').toLowerCase();
      if (normalized !== `http://${host}`.toLowerCase()) {
        sendJson(res, 403, { error: '拒绝来自其它网站的请求' });
        return false;
      }
    }
  }
  return true;
}

function forwardToUpstream(req, res, upstreamUrl, pathname, apiToken, cloudPath, hostHeader) {
  const isHttps = upstreamUrl.protocol === 'https:';
  const client = isHttps ? https : http;

  const headers = { ...req.headers };
  headers.host = hostHeader || upstreamUrl.host;
  if (headers.origin !== undefined) {
    headers.origin = upstreamUrl.origin;
  }
  if (apiToken) {
    headers.authorization = `Bearer ${apiToken}`;
  }
  if (cloudPath) {
    delete headers.cookie;
    delete headers.referer;
  }
  // Remove hop-by-hop headers when re-issuing request
  delete headers.connection;

  const proxyReq = client.request(
    {
      protocol: upstreamUrl.protocol,
      hostname: upstreamUrl.hostname,
      port: upstreamUrl.port || (isHttps ? 443 : 80),
      method: req.method,
      path: cloudPath ?? req.url,
      headers,
    },
    (proxyRes) => {
      const outHeaders = { ...proxyRes.headers };
      if (shouldRelaxFrameAncestors(pathname)) {
        const csp = outHeaders['content-security-policy'];
        if (typeof csp === 'string') {
          outHeaders['content-security-policy'] = csp.replace(
            /frame-ancestors\s+'none'/i,
            "frame-ancestors 'self'",
          );
        } else if (Array.isArray(csp)) {
          outHeaders['content-security-policy'] = csp.map((item) =>
            String(item).replace(/frame-ancestors\s+'none'/i, "frame-ancestors 'self'"),
          );
        }
      }
      res.writeHead(proxyRes.statusCode || 502, outHeaders);
      proxyRes.pipe(res);
    },
  );

  proxyReq.on('error', () => {
    if (!res.headersSent) {
      sendJson(res, 502, {
        error: '无法连接到 Spark 后端服务',
        upstream: upstreamUrl.origin,
      });
    } else if (!res.destroyed) {
      res.destroy();
    }
  });

  req.on('aborted', () => {
    proxyReq.destroy();
  });
  if (cloudPath) {
    const uploading = (req.method === 'PUT' && cloudPath.startsWith('/api/v1/private/file?'))
      || (req.method === 'POST' && cloudPath === '/api/v1/workbench/transcriptions');
    proxyReq.setTimeout(uploading ? 330000 : 25000, () => proxyReq.destroy(new Error('Spark Cloud request timed out')));
    res.on('close', () => {
      if (!res.writableEnded) proxyReq.destroy();
    });
  }

  req.pipe(proxyReq);
}

// localDev：本机云端环境（cloud/dev/local-dev.sh）。只在上游是回环地址时才收 http，
// 并用 hostHeader 当 Host 头（接口按域名核对 Host，不认带端口的 127.0.0.1）。
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '[::1]']);

export function createCloudApiHandler(baseUrl = process.env.SPARK_CLOUD_URL, options = {}) {
  const upstream = baseUrl ? new URL(baseUrl) : null;
  const localDev = Boolean(options.localDev) && upstream !== null && LOOPBACK_HOSTS.has(upstream.hostname);
  if (options.localDev && upstream && !localDev) {
    throw new Error('本机云端环境的上游必须是 127.0.0.1、localhost 或 [::1]');
  }
  const okProtocol = localDev ? ['http:', 'https:'].includes(upstream?.protocol) : upstream?.protocol === 'https:';
  if (upstream && (!okProtocol || upstream.href !== `${upstream.origin}/`)) {
    throw new Error('SPARK_CLOUD_URL 必须是 HTTPS 服务根地址，例如 https://spark.example.com');
  }
  const hostHeader = localDev ? options.hostHeader : undefined;

  return (req, res) => {
    const url = new URL(req.url || '/', 'http://127.0.0.1');
    if (url.pathname === '/cloud-reset') {
      if (!checkLocalRequest(req, res)) return true;
      if (req.method !== 'GET' && req.method !== 'HEAD') {
        sendJson(res, 405, { error: '方法不支持' });
      } else if (!upstream) {
        sendJson(res, 503, { error: '启动 Spark Web 时请设置 SPARK_CLOUD_URL' });
      } else {
        res.writeHead(302, { Location: new URL('/account/reset/', upstream).href, 'Referrer-Policy': 'no-referrer' });
        res.end();
      }
      return true;
    }
    if (url.pathname !== CLOUD_API_PREFIX && !url.pathname.startsWith(`${CLOUD_API_PREFIX}/`)) return false;
    if (!checkLocalRequest(req, res)) return true;

    const route = url.pathname.slice(CLOUD_API_PREFIX.length);
    const methods = cloudMethods(route);
    if (!methods) {
      sendJson(res, 404, { error: '找不到此云端接口' });
    } else if (!methods.includes(req.method)) {
      sendJson(res, 405, { error: '方法不支持' });
    } else if (!upstream) {
      sendJson(res, 503, { error: '启动 Spark Web 时请设置 SPARK_CLOUD_URL' });
    } else {
      forwardToUpstream(req, res, upstream, url.pathname, '', `/api/v1${route}${url.search}`, hostHeader);
    }
    return true;
  };
}

function serveStaticFile(res, filePath, method) {
  const ext = path.extname(filePath).toLowerCase();
  const contentType = MIME_TYPES[ext] || 'application/octet-stream';
  const stat = fs.statSync(filePath);
  const headers = {
    'Content-Type': contentType,
    'Content-Length': stat.size,
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'Cache-Control': ext === '.html' ? 'no-cache' : 'public, max-age=31536000, immutable',
  };
  res.writeHead(200, headers);
  if (method === 'HEAD') {
    res.end();
    return;
  }
  fs.createReadStream(filePath).pipe(res);
}

function safeResolveDist(distDir, pathname) {
  let decoded;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  const rel = decoded.replace(/^\/+/, '');
  const resolved = path.resolve(distDir, rel);
  const rootWithSep = distDir.endsWith(path.sep) ? distDir : `${distDir}${path.sep}`;
  if (resolved !== distDir && !resolved.startsWith(rootWithSep)) {
    return null;
  }
  return resolved;
}

export function createAppServer(options = {}) {
  const distDir = path.resolve(options.distDir || DEFAULT_DIST);
  const upstreamUrl = new URL(options.upstreamUrl || DEFAULT_UPSTREAM);
  const apiToken = options.apiToken ?? (process.env.SPARK_API_TOKEN || '');
  const handleCloudApi = createCloudApiHandler(options.cloudUrl, { localDev: options.cloudLocalDev, hostHeader: options.cloudHostHeader });

  return http.createServer((req, res) => {
    if (handleCloudApi(req, res)) return;
    if (!checkLocalRequest(req, res)) return;

    const reqUrl = new URL(req.url || '/', 'http://127.0.0.1');
    const pathname = reqUrl.pathname;

    if (isProxyPath(pathname)) {
      forwardToUpstream(req, res, upstreamUrl, pathname, apiToken);
      return;
    }

    const method = (req.method || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') {
      sendJson(res, 405, { error: '方法不支持' });
      return;
    }

    const candidate = safeResolveDist(distDir, pathname === '/' ? '/index.html' : pathname);
    if (candidate && fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      serveStaticFile(res, candidate, method);
      return;
    }

    // Asset extensions missing from dist should 404 rather than serving HTML
    if (pathname.startsWith('/assets/') || /\.[a-z0-9]{1,8}$/i.test(pathname)) {
      sendJson(res, 404, { error: '资源不存在' });
      return;
    }

    const indexPath = path.join(distDir, 'index.html');
    if (fs.existsSync(indexPath)) {
      serveStaticFile(res, indexPath, method);
      return;
    }

    const fallback = '<!DOCTYPE html><meta charset="utf-8"><title>Spark Web</title><body style="font-family:sans-serif;padding:40px;background:#f5f4ed;color:#1f1d18"><h2>Spark Web 尚未构建</h2><p>请先在 web 目录运行 <code>npm run build</code>，或使用 <code>npm run dev</code> 启动开发服务器。</p></body>';
    res.writeHead(200, {
      'Content-Type': 'text/html; charset=utf-8',
      'Content-Length': Buffer.byteLength(fallback),
    });
    res.end(method === 'HEAD' ? undefined : fallback);
  });
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  const host = process.env.SPARK_WEB_HOST || '127.0.0.1';
  const port = Number(process.env.SPARK_WEB_PORT || 8761);
  const upstreamUrl = new URL(DEFAULT_UPSTREAM);
  const cloudUrl = process.env.SPARK_CLOUD_URL;
  const server = createAppServer({ upstreamUrl: upstreamUrl.origin, cloudUrl });
  server.listen(port, host, () => {
    console.log(`Spark Web 运行在 http://${host}:${port}（上游 API：${upstreamUrl.origin}）`);
    if (cloudUrl) console.log(`Spark Cloud 入口 http://${host}:${port}/cloud → ${cloudUrl}`);
  });
}

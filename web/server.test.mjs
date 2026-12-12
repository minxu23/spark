import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import os from 'node:os';
import path from 'node:path';
import { after, before, test } from 'node:test';
import { createAppServer, createCloudApiHandler } from './server.mjs';

let tempDist;
let upstreamServer;
let upstreamPort;
let appServer;
let appPort;
let receivedRequests = [];

function requestRaw({ port, method = 'GET', reqPath = '/', headers = {}, body = null }) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        hostname: '127.0.0.1',
        port,
        method,
        path: reqPath,
        headers,
      },
      (res) => {
        const chunks = [];
        res.on('data', (chunk) => chunks.push(chunk));
        res.on('end', () => {
          resolve({
            status: res.statusCode,
            headers: res.headers,
            text: Buffer.concat(chunks).toString('utf-8'),
          });
        });
      },
    );
    req.on('error', reject);
    if (body !== null) req.write(body);
    req.end();
  });
}

before(async () => {
  tempDist = fs.mkdtempSync(path.join(os.tmpdir(), 'spark-web-dist-'));
  fs.mkdirSync(path.join(tempDist, 'assets'), { recursive: true });
  fs.writeFileSync(path.join(tempDist, 'index.html'), '<!doctype html><div id="root">SPA_OK</div>', 'utf-8');
  fs.writeFileSync(path.join(tempDist, 'assets', 'app.js'), 'console.log("ok");', 'utf-8');

  upstreamServer = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      receivedRequests.push({
        method: req.method,
        url: req.url,
        headers: req.headers,
        body: Buffer.concat(chunks).toString('utf-8'),
      });
      res.writeHead(200, {
        'Content-Type': req.url?.startsWith('/read/f/') ? 'text/html; charset=utf-8' : 'application/json',
        'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'",
      });
      res.end(req.url?.startsWith('/read/f/') ? '<html><body>Reader</body></html>' : JSON.stringify({ ok: true }));
    });
  });

  await new Promise((resolve) => {
    upstreamServer.listen(0, '127.0.0.1', () => {
      upstreamPort = upstreamServer.address().port;
      resolve();
    });
  });

  appServer = createAppServer({
    distDir: tempDist,
    upstreamUrl: `http://127.0.0.1:${upstreamPort}`,
    apiToken: 'test-token-123',
  });

  await new Promise((resolve) => {
    appServer.listen(0, '127.0.0.1', () => {
      appPort = appServer.address().port;
      resolve();
    });
  });
});

after(async () => {
  await new Promise((resolve) => appServer.close(resolve));
  await new Promise((resolve) => upstreamServer.close(resolve));
  fs.rmSync(tempDist, { recursive: true, force: true });
});

test('静态资源正常返回且前端 SPA 路由回退到 index.html', async () => {
  const asset = await requestRaw({ port: appPort, reqPath: '/assets/app.js' });
  assert.equal(asset.status, 200);
  assert.match(asset.headers['content-type'], /application\/javascript/);
  assert.equal(asset.text, 'console.log("ok");');

  for (const spaPath of ['/', '/latest', '/library/series', '/review', '/settings']) {
    const page = await requestRaw({ port: appPort, reqPath: spaPath });
    assert.equal(page.status, 200);
    assert.equal(page.text, '<!doctype html><div id="root">SPA_OK</div>');
  }
});

test('拒绝非本机 Host 请求返回 403', async () => {
  const beforeCount = receivedRequests.length;
  const res = await requestRaw({
    port: appPort,
    reqPath: '/api/activity',
    headers: { Host: 'evil.example:8761' },
  });
  assert.equal(res.status, 403);
  assert.equal(receivedRequests.length, beforeCount);
});

test('拒绝跨站 Origin 的写请求返回 403 且不转发上游', async () => {
  const beforeCount = receivedRequests.length;
  const res = await requestRaw({
    port: appPort,
    method: 'POST',
    reqPath: '/read/api/flag',
    headers: {
      Host: `127.0.0.1:${appPort}`,
      Origin: 'https://evil.example',
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ key: 'later', on: true }),
  });
  assert.equal(res.status, 403);
  assert.equal(receivedRequests.length, beforeCount);
});

test('同源写请求改写 Host 与 Origin 为上游地址并注入 Token', async () => {
  receivedRequests = [];
  const res = await requestRaw({
    port: appPort,
    method: 'POST',
    reqPath: '/read/api/flag',
    headers: {
      Host: `127.0.0.1:${appPort}`,
      Origin: `http://127.0.0.1:${appPort}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ path: 'a.md', key: 'starred', on: true }),
  });
  assert.equal(res.status, 200);
  assert.equal(receivedRequests.length, 1);
  const forwarded = receivedRequests[0];
  assert.equal(forwarded.headers.host, `127.0.0.1:${upstreamPort}`);
  assert.equal(forwarded.headers.origin, `http://127.0.0.1:${upstreamPort}`);
  assert.equal(forwarded.headers.authorization, 'Bearer test-token-123');
});

test('CSP frame-ancestors 仅对 /read/* 与 /insight/deck/* 放宽为 self', async () => {
  const readerRes = await requestRaw({ port: appPort, reqPath: '/read/f/demo.md' });
  assert.equal(readerRes.status, 200);
  assert.match(readerRes.headers['content-security-policy'], /frame-ancestors 'self'/);

  const apiRes = await requestRaw({ port: appPort, reqPath: '/api/activity' });
  assert.equal(apiRes.status, 200);
  assert.match(apiRes.headers['content-security-policy'], /frame-ancestors 'none'/);
});

test('云端代理保留会话与文档路径，隔离个人版令牌并拒绝跨站写请求', async (t) => {
  t.mock.method(https, 'request', (options, onResponse) => {
    assert.equal(options.hostname, 'spark.example.com');
    return http.request({
      ...options,
      protocol: 'http:',
      hostname: '127.0.0.1',
      port: upstreamPort,
    }, onResponse);
  });

  const cloudServer = createAppServer({
    distDir: tempDist,
    upstreamUrl: `http://127.0.0.1:${upstreamPort}`,
    cloudUrl: 'https://spark.example.com',
    apiToken: 'personal-token',
  });
  await new Promise((resolve) => cloudServer.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => cloudServer.close(resolve)));
  const port = cloudServer.address().port;
  const origin = `http://127.0.0.1:${port}`;
  const body = JSON.stringify({ email: 'reader@example.com', password: 'example-password' });
  receivedRequests = [];

  const login = await requestRaw({
    port, method: 'POST', reqPath: '/cloud-api/auth/login',
    headers: { Origin: origin, 'Content-Type': 'application/json', Cookie: 'local=private' },
    body,
  });
  const query = new URLSearchParams({ path: 'Spark/笔记/会议 + 1.md' });
  const register = await requestRaw({
    port, method: 'POST', reqPath: '/cloud-api/auth/register',
    headers: { Origin: origin, 'Content-Type': 'application/json' },
    body: JSON.stringify({ email: 'reader@example.com', password: 'example-password', invite_code: 'test-invite' }),
  });
  const cursor = new URLSearchParams({ before: 'Cursor_-1' });
  const latest = await requestRaw({
    port, reqPath: `/cloud-api/latest?${cursor}`,
    headers: { Authorization: 'Bearer cloud-token' },
  });
  const note = await requestRaw({
    port, reqPath: `/cloud-api/public/file?${query}`,
    headers: { Authorization: 'Bearer cloud-token' },
  });
  const blocked = await requestRaw({
    port, method: 'PUT', reqPath: '/cloud-api/follows/abc12',
    headers: { Origin: 'https://other.example' },
  });
  const unrelated = await requestRaw({ port, reqPath: '/cloud-api/admin/accounts' });
  const reset = await requestRaw({ port, reqPath: '/cloud-reset?target=https://other.example' });

  assert.equal(login.status, 200);
  assert.equal(register.status, 200);
  assert.equal(latest.status, 200);
  assert.equal(note.status, 200);
  assert.equal(blocked.status, 403);
  assert.equal(unrelated.status, 404);
  assert.equal(reset.status, 302);
  assert.equal(reset.headers.location, 'https://spark.example.com/account/reset/');
  assert.equal(receivedRequests.length, 4);
  assert.equal(receivedRequests[0].url, '/api/v1/auth/login');
  assert.equal(receivedRequests[0].headers.host, 'spark.example.com');
  assert.equal(receivedRequests[0].headers.origin, 'https://spark.example.com');
  assert.equal(receivedRequests[0].headers.authorization, undefined);
  assert.equal(receivedRequests[0].headers.cookie, undefined);
  assert.equal(receivedRequests[0].body, body);
  assert.equal(receivedRequests[1].url, '/api/v1/auth/register');
  assert.equal(receivedRequests[2].url, `/api/v1/latest?${cursor}`);
  assert.equal(receivedRequests[2].headers.authorization, 'Bearer cloud-token');
  assert.equal(receivedRequests[3].url, `/api/v1/public/file?${query}`);
  assert.equal(receivedRequests[3].headers.authorization, 'Bearer cloud-token');

  receivedRequests = [];
  const auth = { Authorization: 'Bearer cloud-token' };
  const trashId = '20261208-104500-0123456789abcdef';
  const feedId = '0123456789abcdef0123456789abcdef';
  const uploadBody = '# 私有笔记\n正文';
  const privatePath = `/private/file?${query}`;
  const routes = [
    { method: 'PUT', route: '/account/nickname' },
    { method: 'GET', route: '/square?cursor=Cursor_2' },
    { method: 'GET', route: `/recommendations?${query}` },
    { method: 'POST', route: '/recommend' },
    { method: 'DELETE', route: `/recommend?${query}` },
    { method: 'GET', route: '/private/tree' },
    { method: 'GET', route: '/private/usage' },
    { method: 'PUT', route: '/workbench/settings' },
    { method: 'GET', route: '/workbench/reports' },
    { method: 'POST', route: '/workbench/reports' },
    { method: 'POST', route: '/workbench/meeting-topics' },
    { method: 'GET', route: `/workbench/meeting-topics/${feedId}` },
    { method: 'POST', route: '/workbench/transcriptions', headers: {
      'Content-Type': 'multipart/form-data; boundary=test-recording',
    }, body: '--test-recording--' },
    { method: 'PUT', route: '/workbench/transcriptions' },
    { method: 'DELETE', route: `/workbench/transcriptions/${feedId}` },
    { method: 'POST', route: '/workbench/transcription-links' },
    { method: 'GET', route: '/workbench/subscriptions' },
    { method: 'GET', route: '/workbench/subscription-inbox?kind=track' },
    { method: 'GET', route: '/workbench/subscription-library?kind=track' },
    { method: 'POST', route: `/workbench/subscriptions/${feedId}/candidates` },
    { method: 'GET', route: `/workbench/subscriptions/${feedId}/candidates` },
    { method: 'GET', route: `/workbench/subscriptions/${feedId}/items` },
    { method: 'POST', route: '/workbench/subscriptions' },
    { method: 'PUT', route: `/workbench/subscriptions/${feedId}` },
    { method: 'DELETE', route: `/workbench/subscriptions/${feedId}` },
    { method: 'GET', route: '/suggestions' },
    { method: 'POST', route: '/suggestions' },
    { method: 'DELETE', route: '/suggestions/abc123_-' },
    { method: 'GET', route: '/merge-offers' },
    { method: 'POST', route: '/merge-offers/abc123_-' },
    { method: 'GET', route: '/reading/flags?flag=starred' },
    { method: 'PUT', route: '/reading/flags' },
    { method: 'GET', route: `/reading/jottings?${query}` },
    { method: 'GET', route: `/reading/annotations?${query}` },
    { method: 'PUT', route: '/reading/annotations' },
    { method: 'POST', route: '/reading/jottings' },
    { method: 'PUT', route: '/reading/jottings' },
    { method: 'GET', route: privatePath },
    { method: 'PUT', route: privatePath, headers: {
      'If-None-Match': '*', 'Content-Type': 'application/octet-stream', 'Content-Length': Buffer.byteLength(uploadBody),
    }, body: uploadBody },
    { method: 'DELETE', route: privatePath, headers: { 'If-Match': '"test-sha"' } },
    { method: 'GET', route: '/private/trash' },
    { method: 'POST', route: `/private/trash/${trashId}/restore` },
    { method: 'DELETE', route: `/private/trash/${trashId}` },
  ];
  for (const { method, route, headers, body } of routes) {
    const result = await requestRaw({
      port, method, reqPath: '/cloud-api' + route, headers: { ...auth, ...headers }, body,
    });
    assert.equal(result.status, 200, `${method} ${route}`);
  }
  const deniedUpload = await requestRaw({
    port, method: 'PUT', reqPath: '/cloud-api' + privatePath,
    headers: { ...auth, Origin: 'https://other.example' },
  });
  const invalidId = await requestRaw({
    port, method: 'DELETE', reqPath: '/cloud-api/private/trash/not-a-trash-id', headers: auth,
  });
  const wrongMethod = await requestRaw({
    port, method: 'DELETE', reqPath: `/cloud-api/private/trash/${trashId}/restore`, headers: auth,
  });
  const deniedRecording = await requestRaw({
    port, method: 'POST', reqPath: '/cloud-api/workbench/transcriptions',
    headers: { ...auth, Origin: 'https://other.example' },
  });
  const invalidFeed = await requestRaw({
    port, method: 'PUT', reqPath: '/cloud-api/workbench/subscriptions/bad-id', headers: auth,
  });
  assert.equal(deniedRecording.status, 403);
  assert.equal(invalidFeed.status, 404);
  assert.equal(deniedUpload.status, 403);
  assert.equal(invalidId.status, 404);
  assert.equal(wrongMethod.status, 405);
  assert.deepEqual(receivedRequests.map(({ method, url }) => [method, url]),
    routes.map(({ method, route }) => [method, '/api/v1' + route]));
  assert.ok(receivedRequests.every(({ headers }) => headers.authorization === auth.Authorization));
  const upload = receivedRequests.find(({ method, url }) => method === 'PUT' && url.startsWith('/api/v1/private/file?'));
  assert.equal(upload.headers['if-none-match'], '*');
  assert.equal(upload.headers['content-type'], 'application/octet-stream');
  assert.equal(upload.headers['content-length'], String(Buffer.byteLength(uploadBody)));
  assert.equal(upload.body, uploadBody);
  const remove = receivedRequests.find(({ method, url }) => method === 'DELETE' && url.startsWith('/api/v1/private/file?'));
  assert.equal(remove.headers['if-match'], '"test-sha"');
});

test('上游不可达时返回 502 JSON', async () => {
  const deadUpstream = http.createServer((request) => request.socket.destroy());
  const deadUpstreamPort = await new Promise((resolve) => {
    deadUpstream.listen(0, '127.0.0.1', () => resolve(deadUpstream.address().port));
  });
  const offlineServer = createAppServer({
    distDir: tempDist,
    upstreamUrl: `http://127.0.0.1:${deadUpstreamPort}`,
  });
  const port = await new Promise((resolve) => {
    offlineServer.listen(0, '127.0.0.1', () => resolve(offlineServer.address().port));
  });
  try {
    const res = await requestRaw({ port, reqPath: '/api/activity' });
    assert.equal(res.status, 502);
    const data = JSON.parse(res.text);
    assert.match(data.error, /无法连接到 Spark 后端服务/);
  } finally {
    await new Promise((resolve) => offlineServer.close(resolve));
    await new Promise((resolve) => deadUpstream.close(resolve));
  }
});

test('本机云端环境：只在上游是回环地址时收 http，并改写 Host 头；平时仍只收 https', async (t) => {
  assert.throws(() => createCloudApiHandler('http://127.0.0.1:1'), /HTTPS/);
  assert.throws(() => createCloudApiHandler('http://127.0.0.1:1', { localDev: false }), /HTTPS/);
  assert.throws(() => createCloudApiHandler('http://example.com', { localDev: true }), /127\.0\.0\.1/);
  const seen = [];
  const api = http.createServer((req, res) => {
    seen.push({ host: req.headers.host, url: req.url });
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end('{}');
  });
  await new Promise((resolve) => api.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => api.close(resolve)));
  const web = createAppServer({
    distDir: tempDist, cloudUrl: `http://127.0.0.1:${api.address().port}`,
    cloudLocalDev: true, cloudHostHeader: 'spark-local.test',
  });
  await new Promise((resolve) => web.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise((resolve) => web.close(resolve)));
  const res = await requestRaw({ port: web.address().port, reqPath: '/cloud-api/catalog' });
  assert.equal(res.status, 200);
  assert.deepEqual(seen, [{ host: 'spark-local.test', url: '/api/v1/catalog' }]);
});

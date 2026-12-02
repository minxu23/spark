import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import { after, before, test } from 'node:test';
import { createAppServer } from './server.mjs';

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

test('上游不可达时返回 502 JSON', async () => {
  const deadUpstreamPort = upstreamPort + 1000;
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
  }
});

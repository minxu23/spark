// 定时重取的测试（走查 P1、P2）：node --test src/cloud/refresh.test.mjs
// node 26 直接读 .ts。时钟、可见性、事件都换成假的。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { startRefresh } from './refresh.ts';

function fakeEnv() {
  const env = {
    visible: true, timers: new Map(), nextId: 1, listeners: new Set(),
    setTimer(fn, ms) { const id = env.nextId++; env.timers.set(id, { fn, ms }); return id; },
    clearTimer(id) { env.timers.delete(id); },
    isVisible: () => env.visible,
    onVisible(fn) { env.listeners.add(fn); return () => env.listeners.delete(fn); },
    tick() { for (const t of [...env.timers.values()]) t.fn(); },
    show() { env.visible = true; for (const fn of [...env.listeners]) fn(); },
  };
  return env;
}

test('每个间隔重取一次，间隔值照传', () => {
  const env = fakeEnv();
  let n = 0;
  startRefresh(() => { n += 1; }, 30_000, env);
  assert.deepEqual([...env.timers.values()].map((t) => t.ms), [30_000]);
  env.tick(); env.tick();
  assert.equal(n, 2);
});

test('页面隐藏时不重取，回到前台立刻重取一次', () => {
  const env = fakeEnv();
  let n = 0;
  startRefresh(() => { n += 1; }, 30_000, env);
  env.visible = false;
  env.tick();
  assert.equal(n, 0);
  env.show();
  assert.equal(n, 1);
});

test('取消后不再重取，定时器和监听都清掉', () => {
  const env = fakeEnv();
  let n = 0;
  const stop = startRefresh(() => { n += 1; }, 30_000, env);
  stop();
  env.tick(); env.show();
  assert.equal(n, 0);
  assert.equal(env.timers.size, 0);
  assert.equal(env.listeners.size, 0);
});

test('接线：建议列表和合并询问都在用定时重取；「我的」的刷新把 revision 传给合并询问', () => {
  const read = (f) => readFileSync(new URL(f, import.meta.url), 'utf8');
  assert.match(read('./CloudSuggestions.tsx'), /startRefresh\(/);
  const offers = read('./CloudMergeOffers.tsx');
  assert.match(offers, /startRefresh\(/);
  assert.match(offers, /\[token, onExpired, reload, refreshKey\]/);          // refreshKey 变就重取
  assert.match(read('./CloudMine.tsx'), /<CloudMergeOffers [^>]*refreshKey=\{revision\}/);
});

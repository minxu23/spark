/** 定时重取。页面可见时每 intervalMs 调一次 run；隐藏时不调；回到前台立刻调一次。返回取消函数。
 *  时钟、可见性、事件都能换掉，方便在 node 里测（web/src/cloud/refresh.test.mjs）。 */
export interface RefreshEnv {
  setTimer: (fn: () => void, ms: number) => unknown;
  clearTimer: (id: unknown) => void;
  isVisible: () => boolean;
  onVisible: (fn: () => void) => () => void;
}

const browserEnv = (): RefreshEnv => ({
  setTimer: (fn, ms) => window.setInterval(fn, ms),
  clearTimer: (id) => window.clearInterval(id as number),
  isVisible: () => document.visibilityState === 'visible',
  onVisible: (fn) => {
    const handler = () => { if (document.visibilityState === 'visible') fn(); };
    document.addEventListener('visibilitychange', handler);
    return () => document.removeEventListener('visibilitychange', handler);
  },
});

export function startRefresh(run: () => void, intervalMs: number, env: RefreshEnv = browserEnv()): () => void {
  const timer = env.setTimer(() => { if (env.isVisible()) run(); }, intervalMs);
  const stopVisible = env.onVisible(run);
  return () => {
    env.clearTimer(timer);
    stopVisible();
  };
}

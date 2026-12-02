import { useEffect, useState } from 'react';
import { fetchActivity } from '../api/client';
import type { ActivityStatus } from '../api/types';
import { navigate } from '../router';
import { QUICK_SWATCHES, useReadPrefs } from '../state/readPrefs';

interface TopBarProps {
  pathname: string;
  onOpenSearch: () => void;
}

const NAV_ITEMS = [
  { key: 'latest', label: '最新', path: '/latest' },
  { key: 'library', label: '书架', path: '/library' },
  { key: 'review', label: '复盘', path: '/review' },
  { key: 'settings', label: '设置', path: '/settings' },
] as const;

function navKeyOf(pathname: string): string {
  if (pathname.startsWith('/library')) return 'library';
  if (pathname.startsWith('/review')) return 'review';
  if (pathname.startsWith('/settings')) return 'settings';
  return 'latest';
}

export function TopBar({ pathname, onOpenSearch }: TopBarProps) {
  const { prefs, updatePrefs } = useReadPrefs();
  const [activity, setActivity] = useState<ActivityStatus | null>(null);
  const [offline, setOffline] = useState(false);
  const currentNav = navKeyOf(pathname);

  useEffect(() => {
    let alive = true;
    const poll = async () => {
      try {
        const res = await fetchActivity();
        if (!alive) return;
        setActivity(res);
        setOffline(false);
      } catch {
        if (!alive) return;
        setOffline(true);
      }
    };
    void poll();
    const timer = window.setInterval(poll, 15000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, []);

  const jobCount = activity?.jobs ?? 0;
  const syncing = Boolean(activity?.syncing);
  const statusText = offline
    ? '后端离线 · :8760'
    : jobCount > 0
      ? `${jobCount} 个任务 · :8760`
      : syncing
        ? `${activity?.syncs?.[0] || '同步中'}`
        : '已连接 · :8760';

  return (
    <header className="topbar">
      <div className="container topbar-in">
        <button type="button" className="brand" onClick={() => navigate('/latest')}>
          <span className="brand-mark" aria-hidden="true">✦</span>
          <span>Spark</span>
        </button>

        <nav className="nav" aria-label="主导航">
          {NAV_ITEMS.map((item) => (
            <button
              key={item.key}
              type="button"
              className={`nav-item${currentNav === item.key ? ' active' : ''}`}
              aria-current={currentNav === item.key ? 'page' : undefined}
              onClick={() => navigate(item.path)}
            >
              {item.label}
            </button>
          ))}
        </nav>

        <div className="top-right">
          <button
            type="button"
            className="pill-btn"
            onClick={onOpenSearch}
            title="搜索全文（⌘K / Ctrl+K）"
          >
            <span>⌘K 搜索</span>
          </button>

          <button
            type="button"
            className={`pill-btn${offline ? ' offline' : ''}`}
            onClick={() => navigate('/settings')}
            title="查看连接与同步状态"
          >
            <span
              className={`status-dot${offline ? ' offline' : jobCount > 0 || syncing ? ' busy' : ''}`}
              aria-hidden="true"
            />
            <span>{statusText}</span>
          </button>

          <div className="swatches" role="group" aria-label="纸色">
            {QUICK_SWATCHES.map((sw) => (
              <button
                key={sw.id}
                type="button"
                className={`swatch${prefs.theme === sw.id ? ' active' : ''}`}
                style={{ backgroundColor: sw.color }}
                title={`纸色：${sw.label}`}
                aria-label={`切换到${sw.label}纸色`}
                aria-pressed={prefs.theme === sw.id}
                onClick={() => updatePrefs({ theme: sw.id })}
              />
            ))}
          </div>
        </div>
      </div>
    </header>
  );
}

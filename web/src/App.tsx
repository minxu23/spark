import { useCallback, useEffect, useMemo, useState } from 'react';
import { fetchLibrary } from './api/client';
import type { ShowRow } from './api/types';
import { SearchModal } from './components/SearchModal';
import { TopBar } from './components/TopBar';
import { LatestPage } from './pages/LatestPage';
import { LibraryPage } from './pages/LibraryPage';
import { ReaderPage } from './pages/ReaderPage';
import { ReviewPage } from './pages/ReviewPage';
import { SettingsPage } from './pages/SettingsPage';
import { navigate, useRoute } from './router';

export function App() {
  const loc = useRoute();
  const [shows, setShows] = useState<ShowRow[]>([]);
  const [searchOpen, setSearchOpen] = useState(false);

  const loadShows = useCallback(async () => {
    try {
      const res = await fetchLibrary();
      setShows(res.shows || []);
    } catch {
      // Page-level views handle offline notice directly
    }
  }, []);

  useEffect(() => {
    void loadShows();
  }, [loadShows]);

  useEffect(() => {
    if (loc.pathname === '/' || loc.pathname === '') {
      navigate('/latest', { replace: true });
    }
  }, [loc.pathname]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setSearchOpen((v) => !v);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const showsByRel = useMemo(
    () => new Map(shows.map((s) => [s.rel, s])),
    [shows],
  );

  const isReader = loc.pathname === '/doc' || loc.pathname.startsWith('/doc/');

  if (isReader) {
    return (
      <>
        <ReaderPage loc={loc} />
        <SearchModal
          open={searchOpen}
          onClose={() => setSearchOpen(false)}
          showsByRel={showsByRel}
          currentPath={`${loc.pathname}${loc.search}`}
        />
      </>
    );
  }

  return (
    <>
      <TopBar pathname={loc.pathname} onOpenSearch={() => setSearchOpen(true)} />

      {loc.pathname.startsWith('/library') ? (
        <LibraryPage
          loc={loc}
          shows={shows}
          showsByRel={showsByRel}
          onRefreshShows={() => void loadShows()}
        />
      ) : loc.pathname.startsWith('/review') ? (
        <ReviewPage loc={loc} />
      ) : loc.pathname.startsWith('/settings') ? (
        <SettingsPage />
      ) : (
        <LatestPage showsByRel={showsByRel} />
      )}

      <SearchModal
        open={searchOpen}
        onClose={() => setSearchOpen(false)}
        showsByRel={showsByRel}
        currentPath={`${loc.pathname}${loc.search}`}
      />
    </>
  );
}

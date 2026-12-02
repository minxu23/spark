import { useEffect, useState } from 'react';

export type RouteLocation = {
  pathname: string;
  search: string;
  params: URLSearchParams;
  state?: unknown;
};

const LISTENERS = new Set<() => void>();

function readLocation(): RouteLocation {
  return {
    pathname: window.location.pathname || '/',
    search: window.location.search || '',
    params: new URLSearchParams(window.location.search || ''),
    state: window.history.state,
  };
}

function notify() {
  for (const listener of LISTENERS) {
    listener();
  }
}

export function navigate(to: string, options?: { replace?: boolean; state?: unknown }) {
  const url = new URL(to, window.location.origin);
  const full = `${url.pathname}${url.search}${url.hash}`;
  if (options?.replace) {
    window.history.replaceState(options.state ?? null, '', full);
  } else {
    window.history.pushState(options?.state ?? null, '', full);
  }
  window.scrollTo({ top: 0, behavior: 'instant' as ScrollBehavior });
  notify();
}

export function useRoute(): RouteLocation {
  const [loc, setLoc] = useState<RouteLocation>(readLocation);

  useEffect(() => {
    const sync = () => setLoc(readLocation());
    LISTENERS.add(sync);
    window.addEventListener('popstate', sync);
    return () => {
      LISTENERS.delete(sync);
      window.removeEventListener('popstate', sync);
    };
  }, []);

  return loc;
}

export interface DocNavContext {
  url: string;
  title?: string;
  show?: string;
  id?: string;
  starred?: boolean;
  later?: boolean;
  files?: { label: string; url: string }[];
  from?: string;
  fromLabel?: string;
}

const DOC_CTX_KEY = 'spark-web-doc-ctx';

export function openDoc(ctx: DocNavContext) {
  try {
    sessionStorage.setItem(DOC_CTX_KEY, JSON.stringify(ctx));
  } catch {
    // ignore storage errors
  }
  const params = new URLSearchParams();
  params.set('url', ctx.url);
  if (ctx.title) params.set('title', ctx.title);
  if (ctx.from) params.set('from', ctx.from);
  if (ctx.fromLabel) params.set('fromLabel', ctx.fromLabel);
  navigate(`/doc?${params.toString()}`, { state: ctx });
}

export function readDocContext(loc: RouteLocation): DocNavContext | null {
  const urlParam = loc.params.get('url');
  const histState = loc.state as DocNavContext | null;
  if (histState && histState.url && (!urlParam || histState.url === urlParam)) {
    return histState;
  }
  try {
    const raw = sessionStorage.getItem(DOC_CTX_KEY);
    if (raw) {
      const saved = JSON.parse(raw) as DocNavContext;
      if (saved && saved.url && (!urlParam || saved.url === urlParam)) {
        return saved;
      }
    }
  } catch {
    // ignore storage errors
  }
  if (urlParam) {
    return {
      url: urlParam,
      title: loc.params.get('title') || undefined,
      from: loc.params.get('from') || undefined,
      fromLabel: loc.params.get('fromLabel') || undefined,
    };
  }
  return null;
}

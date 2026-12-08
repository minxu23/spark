import { useEffect, useState } from 'react';
import { getReadingFlags, isUnauthorized, messageFor, setReadingFlag } from './api';
import type { ReadingEntry, ReadingFlag, ReadingFlags } from './api';

export const FLAG_LABELS = { starred: '星标', later: '稍后再读' } as const;

export default function CloudReadingFlags({ token, entry, onExpired }: {
  token: string; entry: ReadingEntry; onExpired: () => void;
}) {
  const { scope, path } = entry;
  const [flags, setFlags] = useState<ReadingFlags | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!/\.md$/i.test(path)) return;
    const controller = new AbortController();
    void getReadingFlags(token, scope, path, controller.signal).then((result) => {
      if (!controller.signal.aborted) setFlags(result);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    });
    return () => controller.abort();
  }, [onExpired, path, scope, token]);

  async function toggle(flag: ReadingFlag) {
    if (busy || !flags) return;
    setBusy(true);
    setError('');
    try {
      setFlags(await setReadingFlag(token, entry, flag, !flags[flag]));
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  return <>
    {flags && <div className="cloud-options" role="group" aria-label="阅读标记">
      {Object.entries(FLAG_LABELS).map(([name, label]) => {
        const flag = name as ReadingFlag;
        return <button type="button" className="btn sm" key={flag} disabled={busy} aria-pressed={flags[flag]}
          onClick={() => void toggle(flag)}>{label}</button>;
      })}
    </div>}
    {error && <small className="cloud-muted" role="alert">{error}</small>}
  </>;
}

import { useEffect, useState } from 'react';
import { isUnauthorized, listReadingEntries, messageFor } from './api';
import type { ReadingEntry, ReadingFlag } from './api';
import { FLAG_LABELS } from './CloudReadingFlags';
import { PrivateReader } from './CloudMine';

export default function CloudBookmarks({ token, onExpired, onOpenPublic }: {
  token: string;
  onExpired: () => void;
  onOpenPublic: (entry: ReadingEntry) => void;
}) {
  const [flag, setFlag] = useState<ReadingFlag>('starred');
  const [entries, setEntries] = useState<ReadingEntry[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [selected, setSelected] = useState<ReadingEntry | null>(null);

  useEffect(() => {
    if (selected) return;
    const controller = new AbortController();
    void listReadingEntries(token, flag, controller.signal).then((result) => {
      if (!controller.signal.aborted) setEntries(result);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [flag, onExpired, selected, token]);

  return <main className="container cloud-page">
    <h1>{selected ? selected.title : '收藏'}</h1>
    {selected ? <section className="cloud-private-document">
      <p><button type="button" className="btn sm" onClick={() => {
        setLoading(true);
        setSelected(null);
      }}>返回收藏</button></p>
      <PrivateReader key={selected.path} path={selected.path} token={token} onExpired={onExpired} />
    </section> : <>
      <div className="cloud-options cloud-panel-heading" role="group" aria-label="阅读列表">
        {Object.entries(FLAG_LABELS).map(([name, label]) => <button type="button" className="btn sm" key={name}
          aria-pressed={flag === name} onClick={() => {
            if (flag === name) return;
            setError('');
            setLoading(true);
            setFlag(name as ReadingFlag);
          }}>{label}</button>)}
      </div>
      {loading ? <p role="status">正在读取…</p> : error ? <p className="error-banner" role="alert">{error}</p> :
        entries === null ? <p className="empty-box">这台服务器尚未开放云端收藏。</p> : entries.length === 0 ?
          <p className="empty-box">这里还没有笔记。</p> : <ul className="cloud-list">
            {entries.map((entry) => <li key={entry.scope + ':' + entry.path}>
              <button type="button" className="cloud-list-item cloud-entry"
                onClick={() => entry.scope === 'public' ? onOpenPublic(entry) : setSelected(entry)}>
                <strong>{entry.title || entry.path.split('/').at(-1)}</strong>
                <span className="cloud-muted">{entry.scope === 'public' ? '公共内容' : '私有文件'} · {entry.path}</span>
              </button>
            </li>)}
          </ul>}
    </>}
  </main>;
}

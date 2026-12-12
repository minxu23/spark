import { useCallback, useEffect, useState } from 'react';
import { answerMergeOffer, isUnauthorized, listMergeOffers, messageFor } from './api';
import type { MergeOffer } from './api';
import { startRefresh } from './refresh';

/** 合并询问（v0.6 批 6c）：别人把你私订的源建议成了公共订阅。没有询问时什么都不显示。 */
export default function CloudMergeOffers({ token, onExpired, refreshKey = 0 }: { token: string; onExpired: () => void; refreshKey?: number }) {
  const [items, setItems] = useState<MergeOffer[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    listMergeOffers(token, controller.signal).then(setItems, (e) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(e)) onExpired(); else setError(messageFor(e));
    });
    return () => controller.abort();
  }, [token, onExpired, reload, refreshKey]);

  // 页面上点「刷新」时（refreshKey 变）重取；开着页面时每分钟也重取一次。
  useEffect(() => startRefresh(() => setReload((n) => n + 1), 60_000), []);

  const answer = useCallback(async (id: string, accept: boolean) => {
    setBusy(true);
    setError('');
    try { await answerMergeOffer(token, id, accept); setReload((n) => n + 1); } catch (e) {
      if (isUnauthorized(e)) onExpired(); else setError(messageFor(e));
    } finally { setBusy(false); }
  }, [token, onExpired]);

  if (items.length === 0 && !error) return null;
  return <section className="cloud-panel" aria-label="合并询问">
    {error && <p role="alert" className="cloud-error">{error}</p>}
    {items.map((item) => <div key={item.id} className="cloud-list-item cloud-private-row">
      <div>
        <h3>《{item.title}》已成为公共订阅</h3>
        <p className="cloud-muted">合并后，新集由公共服务处理，你的私人订阅停用，你的钥匙不再被用。你已处理的集数保留在你的私有区，不会被改动。</p>
      </div>
      <div className="cloud-options">
        <button type="button" className="btn sm primary" disabled={busy} onClick={() => void answer(item.id, true)}>同意合并</button>
        <button type="button" className="btn sm" disabled={busy} onClick={() => void answer(item.id, false)}>保持私人</button>
      </div>
    </div>)}
  </section>;
}

import { useCallback, useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { addSuggestion, isUnauthorized, listSuggestions, messageFor, withdrawSuggestion } from './api';
import type { Suggestion } from './api';
import { startRefresh } from './refresh';

const STATUS: Record<Suggestion['status'], string> = {
  pending: '等管理员处理', approved: '已批准，稍后会出现在公共订阅里', rejected: '已拒绝', withdrawn: '已撤回',
};

export default function CloudSuggestions({ token, onExpired }: { token: string; onExpired: () => void }) {
  const [items, setItems] = useState<Suggestion[] | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    listSuggestions(token, controller.signal).then(setItems, (e) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(e)) onExpired(); else setError(messageFor(e));
    });
    return () => controller.abort();
  }, [token, onExpired, reload]);

  // 管理员在后台处理后，用户不用重新进页面就能看到结果。
  useEffect(() => startRefresh(() => setReload((n) => n + 1), 30_000), []);

  const run = useCallback(async (action: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try { await action(); setReload((n) => n + 1); } catch (e) {
      if (isUnauthorized(e)) onExpired(); else setError(messageFor(e));
    } finally { setBusy(false); }
  }, [onExpired]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const get = (name: string) => String(data.get(name) ?? '').trim();
    await run(async () => {
      await addSuggestion(token, { kind: get('kind') as Suggestion['kind'], url: get('url'), title: get('title'), reason: get('reason') });
      form.reset();
    });
  }

  return <section className="cloud-panel" aria-labelledby="suggest-heading">
    <h3 id="suggest-heading">建议加入公共订阅</h3>
    <p className="cloud-muted">管理员批准后，这个播客或信息源会变成公共订阅，所有人都能关注。带个人令牌或账号密码的链接不能提交。链接被拦下但你确定它是公开的，请联系管理员。</p>
    <form onSubmit={(event) => void submit(event)} className="cloud-form">
      <label htmlFor="suggest-kind">种类</label>
      <select id="suggest-kind" name="kind" defaultValue="podcast">
        <option value="podcast">播客</option>
        <option value="track">信息</option>
      </select>
      <label htmlFor="suggest-title">名字</label>
      <input id="suggest-title" name="title" required maxLength={100} />
      <label htmlFor="suggest-url">链接</label>
      <input id="suggest-url" name="url" type="url" required maxLength={2048} />
      <label htmlFor="suggest-reason">理由（可空）</label>
      <input id="suggest-reason" name="reason" maxLength={500} />
      <button type="submit" className="btn" disabled={busy}>提交建议</button>
    </form>
    {error && <p role="alert" className="cloud-error">{error}</p>}
    {items === null && !error && <p role="status">正在读取…</p>}
    {items?.length === 0 && <p className="cloud-muted">你还没有提过建议。</p>}
    {items && items.length > 0 && <ul className="cloud-list" aria-label="我的建议">
      {items.map((item) => <li key={item.id} className="cloud-list-item cloud-private-row">
        <div>
          <h4>{item.title}</h4>
          <p className="cloud-muted">{item.status === 'approved' && item.transfer_status === 'done' ? '已转公共，你的私有副本保留' : STATUS[item.status]}{item.decision_note ? '：' + item.decision_note : ''}</p>
        </div>
        {item.status === 'pending' && <button type="button" className="btn sm" disabled={busy}
          onClick={() => void run(() => withdrawSuggestion(token, item.id))}>撤回</button>}
      </li>)}
    </ul>}
  </section>;
}

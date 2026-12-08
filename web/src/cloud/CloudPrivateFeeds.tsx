import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { addPrivateFeed, changePrivateFeed, isUnauthorized, listPrivateFeeds, messageFor } from './api';
import type { PrivateFeed } from './api';

const STATUS = { queued: '已排队', running: '正在检查', done: '已检查', failed: '检查失败' };

export default function CloudPrivateFeeds({ token, enabled, onExpired }: {
  token: string; enabled: boolean; onExpired: () => void;
}) {
  const [items, setItems] = useState<PrivateFeed[] | null>(null);
  const [kind, setKind] = useState<PrivateFeed['kind']>('podcast');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [version, setVersion] = useState(0);
  const [removing, setRemoving] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    let next: ReturnType<typeof setTimeout>;
    async function refresh() {
      let interval = 15000;
      try {
        const feeds = await listPrivateFeeds(token, controller.signal);
        if (controller.signal.aborted) return;
        setItems(feeds);
        if (feeds.some((item) => item.enabled && (item.status === 'queued' || item.status === 'running'))) interval = 2500;
      } catch (error) {
        if (controller.signal.aborted) return;
        if (isUnauthorized(error)) { onExpired(); return; }
        setError(messageFor(error));
      }
      next = setTimeout(() => void refresh(), interval);
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(next); };
  }, [token, onExpired, version]);

  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!enabled || busy) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const read = (field: string) => String(fields.get(field) ?? '').trim();
    const data = {
      title: read('title'), url: read('url'), kind, model_key: read('model_key'),
      asr_key: read('asr_key'), consent: fields.get('consent') === 'on',
    };
    if ((data.model_key || data.asr_key) && !data.consent) {
      setError('请确认密钥托管和自动处理授权。');
      return;
    }
    setBusy(true);
    setError('');
    for (const name of ['model_key', 'asr_key']) {
      const field = form.elements.namedItem(name);
      if (field instanceof HTMLInputElement) field.value = '';
    }
    try {
      await addPrivateFeed(token, data);
      form.reset();
      setVersion((current) => current + 1);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  async function change(id: string, action: Parameters<typeof changePrivateFeed>[2]) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await changePrivateFeed(token, id, action);
      setRemoving(null);
      setVersion((current) => current + 1);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  return <section aria-label="私人订阅">
    {error && <p className="error-banner" role="alert">{error}</p>}
    {enabled && <form className="cloud-panel cloud-form" onSubmit={add}>
      <p>每小时检查更新，将新条目保存到「我的」私有库。</p>
      <label htmlFor="feed-kind">订阅类型</label>
      <select id="feed-kind" value={kind} onChange={(event) => setKind(event.target.value as PrivateFeed['kind'])} disabled={busy}>
        <option value="podcast">播客</option>
        <option value="track">信息</option>
      </select>
      <label htmlFor="feed-title">订阅名称</label>
      <input id="feed-title" name="title" maxLength={100} required disabled={busy} />
      <label htmlFor="feed-url">HTTPS RSS / Atom 链接</label>
      <input id="feed-url" name="url" type="url" autoComplete="off" maxLength={2048} required disabled={busy} />
      <label htmlFor="feed-model-key">OpenRouter API 密钥（可选，生成小结）</label>
      <input id="feed-model-key" name="model_key" type="password" autoComplete="off" disabled={busy} />
      {kind === 'podcast' && <>
        <label htmlFor="feed-asr-key">OpenAI API 密钥（可选，转写 24 MB 以内的音频）</label>
        <input id="feed-asr-key" name="asr_key" type="password" autoComplete="off" disabled={busy} />
      </>}
      <label className="cloud-report-consent">
        <input type="checkbox" name="consent" disabled={busy} />
        若填写密钥，我同意加密托管至移除订阅，并将新条目交给所选服务自动处理。
      </label>
      <button type="submit" className="btn primary" disabled={busy}>添加私人订阅</button>
    </form>}
    {!items && !error && <p role="status">正在读取私人订阅…</p>}
    {items?.length === 0 && <p className="empty-box">还没有私人订阅。</p>}
    {Boolean(items?.length) && <ul className="cloud-list">
      {items?.map((item) => <li key={item.id} className="cloud-list-item cloud-private-row">
        <div>
          <h3>{item.title}</h3>
          <p className="cloud-muted">{item.kind === 'podcast' ? '播客' : '信息'} · {item.host} · {item.enabled
            ? STATUS[item.status] : '已暂停'}{item.detail && ` · ${item.detail}`}</p>
        </div>
        <div className="cloud-workbench-modes">
          {removing === item.id ? <>
            <p>移除订阅后，已导入的笔记会保留。</p>
            <button type="button" className="btn sm" disabled={busy} onClick={() => void change(item.id, 'remove')}>确认移除</button>
            <button type="button" className="btn sm" disabled={busy} onClick={() => setRemoving(null)}>取消</button>
          </> : <>
            <button type="button" className="btn sm" disabled={busy || !enabled || !item.enabled || item.status === 'running'}
              onClick={() => void change(item.id, 'check')}>立即检查</button>
            <button type="button" className="btn sm" disabled={busy || !enabled}
              onClick={() => void change(item.id, item.enabled ? 'pause' : 'resume')}>{item.enabled ? '暂停' : '继续'}</button>
            <button type="button" className="btn sm" disabled={busy} onClick={() => setRemoving(item.id)}>移除</button>
          </>}
        </div>
      </li>)}
    </ul>}
  </section>;
}

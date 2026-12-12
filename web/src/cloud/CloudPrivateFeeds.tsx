import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { addPrivateFeed, addSuggestion, changePrivateFeed, isUnauthorized, listPrivateFeedItems, listPrivateFeeds, messageFor } from './api';
import type { PrivateFeed, PrivateFeedItem } from './api';
import CloudMergeOffers from './CloudMergeOffers';
import CloudSuggestions from './CloudSuggestions';

const STATUS = { queued: '已排队', running: '正在检查', done: '已检查', failed: '检查失败' };

export default function CloudPrivateFeeds({ token, enabled, kind, onExpired, onOpenNote, workbenchTools }: {
  token: string;
  enabled: boolean;
  workbenchTools?: boolean;
  kind: PrivateFeed['kind'];
  onExpired: () => void;
  onOpenNote: (path: string, title: string) => void;
}) {
  const label = kind === 'podcast' ? '播客' : '信息';
  const [items, setItems] = useState<PrivateFeed[] | null>(null);
  const [selected, setSelected] = useState<PrivateFeed | null>(null);
  const [entries, setEntries] = useState<PrivateFeedItem[] | null>(null);
  const [query, setQuery] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [version, setVersion] = useState(0);
  const [removing, setRemoving] = useState<string | null>(null);
  const [renaming, setRenaming] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    let next: ReturnType<typeof setTimeout>;
    async function refresh() {
      let interval = 15000;
      try {
        const feeds = await listPrivateFeeds(token, controller.signal);
        if (controller.signal.aborted) return;
        const matching = feeds.filter((feed) => feed.kind === kind && feed.run_mode !== 'once');
        setItems(matching);
        if (selected) {
          const entries = await listPrivateFeedItems(token, selected.id, controller.signal);
          if (controller.signal.aborted) return;
          setEntries(entries);
        }
        if (matching.some((item) => item.enabled && (item.status === 'queued' || item.status === 'running'))) interval = 2500;
      } catch (error) {
        if (controller.signal.aborted) return;
        if (isUnauthorized(error)) { onExpired(); return; }
        setError(messageFor(error));
      }
      next = setTimeout(() => void refresh(), interval);
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(next); };
  }, [token, onExpired, kind, selected, version]);

  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!enabled || busy) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const read = (field: string) => String(fields.get(field) ?? '').trim();
    const data = {
      title: read('title'), url: read('url'), kind, model_key: read('model_key'),
      asr_key: read('asr_key'),
      run_mode: workbenchTools && fields.get('run_mode') === 'manual' ? 'manual' as const : 'auto' as const,
      summary_length: read('summary_length') || 'medium', consent: fields.get('consent') === 'on',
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

  const [suggested, setSuggested] = useState<string | null>(null);
  async function suggest(id: string) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await addSuggestion(token, { from_feed_id: id, reason: '' });
      setSuggested(id);
      setVersion((current) => current + 1);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  async function change(id: string, action: Parameters<typeof changePrivateFeed>[2],
    options?: Parameters<typeof changePrivateFeed>[3]) {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await changePrivateFeed(token, id, action, options);
      setRemoving(null);
      setRenaming(null);
      if (action === 'remove' && selected?.id === id) setSelected(null);
      setVersion((current) => current + 1);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  const matchingEntries = entries?.filter((entry) => (entry.title || entry.path)
    .toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()));
  return <section aria-label={label + '订阅'}>
    <h2>{label}订阅</h2>
    {workbenchTools && <CloudMergeOffers token={token} onExpired={onExpired} />}
    {error && <p className="error-banner" role="alert">{error}</p>}
    {enabled && <form className="cloud-panel cloud-form" onSubmit={add}>
      {workbenchTools ? <>
        <label htmlFor="feed-run-mode">处理方式</label>
        <select id="feed-run-mode" name="run_mode"><option value="manual">查看新条目后勾选</option>
          <option value="auto">自动导入新条目</option></select>
        <label htmlFor="feed-summary-length">小结篇幅</label>
        <select id="feed-summary-length" name="summary_length" defaultValue="medium">
          <option value="short">简洁</option><option value="medium">标准</option><option value="detailed">详细</option>
        </select>
      </> : <p>每小时检查更新，将新条目保存到「我的」私有库。</p>}
      <label htmlFor="feed-title">订阅名称</label>
      <input id="feed-title" name="title" maxLength={100} required disabled={busy} />
      <label htmlFor="feed-url">{kind === 'podcast' ? 'HTTPS RSS、Atom、播客主页或 Apple Podcasts 节目链接' : 'HTTPS RSS、Atom 或网站主页'}</label>
      <input id="feed-url" name="url" type="url" autoComplete="off" maxLength={2048} required disabled={busy} />
      <label htmlFor="feed-model-key">OpenRouter API 密钥（可选，生成小结）</label>
      <input id="feed-model-key" name="model_key" type="password" autoComplete="off" disabled={busy} />
      {kind === 'podcast' && <>
        <label htmlFor="feed-asr-key">OpenAI API 密钥（可选，把 24 MB 以内的单集加入转写队列）</label>
        <input id="feed-asr-key" name="asr_key" type="password" autoComplete="off" disabled={busy} />
      </>}
      <label className="cloud-report-consent">
        <input type="checkbox" name="consent" disabled={busy} />
        若填写密钥，我同意加密托管至移除订阅，并将新条目交给所选服务自动处理。
      </label>
      <button type="submit" className="btn primary" disabled={busy}>添加{label}订阅</button>
    </form>}
    {!items && !error && <p role="status">正在读取私人订阅…</p>}
    {items?.length === 0 && <p className="empty-box">还没有{label}订阅。</p>}
    {Boolean(items?.length) && <ul className="cloud-list">
      {items?.map((item) => <li key={item.id} className="cloud-list-item cloud-private-row">
        <div>
          <h3>{item.title}</h3>
          <p className="cloud-muted">{item.kind === 'podcast' ? '播客' : '信息'} · {item.host} · {item.run_mode === 'manual' ? '手动导入 · ' : ''}{item.enabled
            ? STATUS[item.status] : '已暂停'}{item.detail && ` · ${item.detail}`}</p>
        </div>
        <div className="cloud-workbench-modes">
          {renaming === item.id ? <form className="cloud-options" onSubmit={(event) => {
            event.preventDefault();
            const title = String(new FormData(event.currentTarget).get('title') ?? '').trim();
            if (title) void change(item.id, 'rename', { title });
          }}>
            <input aria-label="订阅新名称" name="title" defaultValue={item.title} maxLength={100} required disabled={busy} />
            <button type="submit" className="btn sm" disabled={busy}>保存名称</button>
            <button type="button" className="btn sm" onClick={() => setRenaming(null)}>取消</button>
          </form> : removing === item.id ? <>
            <p>移除订阅后，已导入的笔记会保留。</p>
            <button type="button" className="btn sm" disabled={busy} onClick={() => void change(item.id, 'remove')}>确认移除</button>
            <button type="button" className="btn sm" disabled={busy} onClick={() => setRemoving(null)}>取消</button>
          </> : <>
            <button type="button" className="btn sm" aria-pressed={selected?.id === item.id} onClick={() => {
              if (selected?.id === item.id) return;
              setSelected(item);
              setEntries(null);
              setQuery('');
            }}>查看已导入{kind === 'podcast' ? '单集' : '内容'}</button>
            <button type="button" className="btn sm" disabled={busy || !enabled || !item.enabled || item.status === 'running'}
              onClick={() => void change(item.id, 'check')}>立即检查</button>
            {workbenchTools && <button type="button" className="btn sm" disabled={busy || suggested === item.id}
              onClick={() => void suggest(item.id)}>{suggested === item.id ? '已提交建议' : '建议转公共'}</button>}
            <button type="button" className="btn sm" disabled={busy || !enabled}
              onClick={() => void change(item.id, item.enabled ? 'pause' : 'resume')}>{item.enabled ? '暂停' : '继续'}</button>
            {workbenchTools && <>
              <button type="button" className="btn sm" disabled={busy || !enabled} onClick={() => setRenaming(item.id)}>改名</button>
              <button type="button" className="btn sm" disabled={busy || !enabled || item.status === 'running'}
                onClick={() => void change(item.id, 'mode', { run_mode: item.run_mode === 'manual' ? 'auto' : 'manual' })}>
                {item.run_mode === 'manual' ? '改为自动导入' : '改为手动导入'}
              </button>
            </>}
            <button type="button" className="btn sm" disabled={busy} onClick={() => setRemoving(item.id)}>移除</button>
          </>}
        </div>
      </li>)}
    </ul>}
    {selected && <section className="cloud-panel cloud-feed-items" aria-label="已导入内容">
      <div className="cloud-page-heading">
        <h3>{selected.title}</h3>
        <button type="button" className="btn sm" onClick={() => setSelected(null)}>关闭列表</button>
      </div>
      <label htmlFor="feed-query">搜索已导入{kind === 'podcast' ? '单集' : '内容'}</label>
      <input id="feed-query" type="search" value={query} onChange={(event) => setQuery(event.target.value)} />
      {entries === null && !error && <p role="status">正在读取…</p>}
      {matchingEntries?.length === 0 && <p className="cloud-muted">没有匹配的条目。</p>}
      {matchingEntries?.map((entry) => {
        const title = entry.title || entry.path.split('/').at(-1)?.replace(/\.md$/, '') || entry.path;
        return <div key={entry.path} className="cloud-list-item cloud-private-row">
          <div><h4>{title}</h4>{entry.published && <p className="cloud-muted">{entry.published}</p>}</div>
          <button type="button" className="btn sm" onClick={() => onOpenNote(entry.path, title)}>打开笔记</button>
        </div>;
      })}
    </section>}
    {workbenchTools && <CloudSuggestions token={token} onExpired={onExpired} />}
  </section>;
}

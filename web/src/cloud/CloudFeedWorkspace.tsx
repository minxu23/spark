import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import {
  addPrivateFeed, changePrivateFeed, importFeedCandidates, isUnauthorized, listPrivateFeeds,
  messageFor, subscriptionInbox, subscriptionLibrary,
} from './api';
import type { PrivateFeed, PrivateFeedCandidate, PrivateFeedItem } from './api';
import CloudPrivateFeeds from './CloudPrivateFeeds';

type View = 'inbox' | 'find' | 'manage' | 'once';
type Imported = PrivateFeedItem & { feed_id: string; feed_title: string };
type Props = {
  token: string; enabled: boolean; kind: PrivateFeed['kind']; onExpired: () => void;
  onOpenNote: (path: string, title: string) => void;
};
const itemKey = (item: PrivateFeedCandidate) => item.feed_id + ':' + item.item_id;

export default function CloudFeedWorkspace(props: Props) {
  const { token, enabled, kind, onExpired, onOpenNote } = props;
  const [view, setView] = useState<View>('inbox');
  const [feeds, setFeeds] = useState<PrivateFeed[]>([]);
  const [incoming, setIncoming] = useState<PrivateFeedCandidate[] | null>(null);
  const [saved, setSaved] = useState<Imported[] | null>(null);
  const [picked, setPicked] = useState<string[]>([]);
  const [query, setQuery] = useState('');
  const [source, setSource] = useState('');
  const [version, refresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const name = kind === 'podcast' ? '播客订阅' : '信息订阅';

  useEffect(() => {
    if (view === 'manage') return;
    const controller = new AbortController();
    const signal = controller.signal;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const result = (await listPrivateFeeds(token, signal)).filter((item) => item.kind === kind);
        if (signal.aborted) return;
        setFeeds(result);
        if (view === 'inbox') {
          const items = await subscriptionInbox(token, kind, signal);
          if (!signal.aborted) setIncoming(items);
        } else if (view === 'find') {
          const items = await subscriptionLibrary(token, kind, signal);
          if (!signal.aborted) setSaved(items);
        }
        if (!signal.aborted) timer = setTimeout(() => void load(), result.some((item) =>
          item.enabled && (item.status === 'queued' || item.status === 'running')) ? 2500 : 10000);
      } catch (error) {
        if (signal.aborted) return;
        if (isUnauthorized(error)) onExpired();
        else setError(messageFor(error));
      }
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [kind, onExpired, token, version, view]);

  const selected = (incoming ?? []).filter((item) => picked.includes(itemKey(item)) && !item.requested && item.enabled);
  const checkable = feeds.filter((item) => item.enabled && item.run_mode !== 'once' && item.status !== 'running');
  const shown = (saved ?? []).filter((item) => (!source || item.feed_id === source) &&
    (item.title + ' ' + item.feed_title + ' ' + item.path).toLowerCase().includes(query.trim().toLowerCase()));

  async function action(run: () => Promise<void>, success: string) {
    if (busy) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await run();
      setNotice(success);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
      refresh((old) => old + 1);
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const get = (name: string) => String(fields.get(name) || '').trim();
    const model_key = get('model_key');
    const consent = fields.get('consent') === 'on';
    if (model_key && !consent) {
      setError('请确认本次模型处理授权。');
      return;
    }
    const keyInput = form.elements.namedItem('model_key');
    if (keyInput instanceof HTMLInputElement) keyInput.value = '';
    await action(async () => {
      await addPrivateFeed(token, { kind, title: get('title'), url: get('url'), run_mode: 'once',
        model_key, asr_key: '', consent, summary_length: get('summary_length') });
      form.reset();
    }, '已排队，导入完成后可到「找内容」查看。');
  }

  return <section aria-label={name}>
    <h2>{name}</h2>
    <div className="ws-nav cloud-source-switch" role="group" aria-label={name + '页面'}>
      {([['inbox', kind === 'podcast' ? '新单集' : '新内容'], ['find', '找内容'],
        ['manage', '订阅管理'], ['once', '临时链接']] as const).map(([id, short]) =>
        <button type="button" key={id} aria-pressed={view === id} disabled={busy} onClick={() => {
          setView(id); setError(''); setNotice('');
        }}>{short}</button>)}
    </div>
    {error && <p className="error-banner" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {view === 'manage' && <CloudPrivateFeeds {...props} workbenchTools />}
    {view === 'inbox' && <>
      <div className="cloud-options">
        <button type="button" className="btn" disabled={!enabled || busy || !checkable.length} onClick={() =>
          void action(async () => {
            for (const feed of checkable) await changePrivateFeed(token, feed.id, 'check');
          }, '已排队检查订阅。')}>检查订阅</button>
        <button type="button" className="btn primary" disabled={!enabled || busy || !selected.length} onClick={() =>
          void action(async () => {
            for (const id of new Set(selected.map((item) => item.feed_id))) {
              const items = selected.filter((item) => item.feed_id === id);
              await importFeedCandidates(token, id, items.map((item) => item.item_id));
              const done = new Set(items.map(itemKey));
              setPicked((old) => old.filter((key) => !done.has(key)));
            }
          }, '已排队导入所选条目。')}>导入所选内容{selected.length > 0 && `（${selected.length}）`}</button>
      </div>
      {incoming === null && !error && <p role="status">正在读取…</p>}
      {incoming?.length === 0 && <p className="empty-box">手动订阅的新条目会列在这里，勾选后再导入。</p>}
      {Boolean(incoming?.length) && <div className="cloud-report-sources cloud-feed-picks" role="group" aria-label="待处理条目">
        {incoming?.map((item) => {
          const id = itemKey(item);
          const checked = picked.includes(id);
          return <label key={id}>
            <input type="checkbox" checked={checked} disabled={busy || !item.enabled || Boolean(item.requested)
              || !checked && picked.length >= 30} onChange={() =>
              setPicked((old) => checked ? old.filter((key) => key !== id) : [...old, id])} />
            <span>{item.title}<small className="cloud-muted">{item.feed_title}
              {item.published && ` · ${item.published}`}{item.requested ? ' · 已排队' : ''}</small></span>
          </label>;
        })}
      </div>}
    </>}
    {view === 'find' && <section className="cloud-panel cloud-form" aria-label="找内容">
      <label htmlFor="search-saved-feed">搜索已入库内容</label>
      <input id="search-saved-feed" type="search" value={query} onChange={(event) => setQuery(event.target.value)} />
      <label htmlFor="search-feed-source">来源</label>
      <select id="search-feed-source" value={source} onChange={(event) => setSource(event.target.value)}>
        <option value="">全部来源</option>
        {feeds.map((item) => <option key={item.id} value={item.id}>{item.title}</option>)}
      </select>
      {!saved && !error && <p role="status">正在读取…</p>}
      {saved && !shown.length && <p className="cloud-muted">没有匹配的已入库内容。</p>}
      {shown.map((item) => {
        const title = item.title || item.path.split('/').at(-1)?.replace(/\.md$/u, '') || item.path;
        return <div key={item.path} className="cloud-list-item cloud-private-row">
          <div><h3>{title}</h3><p className="cloud-muted">
            {item.feed_title}{item.published && ` · ${item.published}`}</p></div>
          <button type="button" className="btn sm" onClick={() => onOpenNote(item.path, title)}>打开笔记</button>
        </div>;
      })}
    </section>}
    {view === 'once' && enabled && <>
      <form className="cloud-panel cloud-form" onSubmit={(event) => void submit(event)}>
        <label htmlFor="temporary-title">导入名称</label>
        <input id="temporary-title" name="title" required maxLength={100} disabled={busy} />
        <label htmlFor="temporary-url">HTTPS 资料链接</label>
        <input id="temporary-url" name="url" type="url" required maxLength={2048} disabled={busy} />
        <label htmlFor="temporary-key">OpenRouter API 密钥（可选，生成小结）</label>
        <input id="temporary-key" name="model_key" type="password" autoComplete="off" disabled={busy} />
        <label htmlFor="temporary-length">小结篇幅</label>
        <select id="temporary-length" name="summary_length" defaultValue="medium" disabled={busy}>
          <option value="short">简洁</option><option value="medium">标准</option><option value="detailed">详细</option>
        </select>
        <label className="cloud-report-consent">
          <input type="checkbox" name="consent" disabled={busy} />我同意用填写的密钥生成这次小结。
        </label>
        <button type="submit" className="btn primary" disabled={busy}>导入临时链接</button>
      </form>
      {feeds.filter(({ run_mode }) => run_mode === 'once').map((item) => <p key={item.id}>{item.title} · {item.detail ||
        ({ queued: '已排队', running: '正在导入', done: '已导入', failed: '导入失败' }[item.status])}</p>)}
    </>}
  </section>;
}

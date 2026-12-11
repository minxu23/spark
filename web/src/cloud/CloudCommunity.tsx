import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { ApiError } from '../api/client';
import { getRecommendations, getSquare, isUnauthorized, messageFor, saveNickname, saveRecommendation } from './api';
import type { Recommendation, SquareEntry } from './api';

export function Square({ token, onExpired, onOpen }: {
  token: string;
  onExpired: () => void;
  onOpen: (entry: SquareEntry) => void;
}) {
  const [items, setItems] = useState<SquareEntry[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [pending, setPending] = useState<{ cursor?: string } | null>({});
  const [error, setError] = useState('');
  const [unavailable, setUnavailable] = useState(false);

  useEffect(() => {
    if (!pending) return;
    const controller = new AbortController();
    void getSquare(token, controller.signal, pending.cursor).then((page) => {
      if (controller.signal.aborted) return;
      setItems((current) => {
        if (!pending.cursor) return page.items;
        const existing = new Set(current.map(({ path }) => path));
        return [...current, ...page.items.filter(({ path }) => !existing.has(path))];
      });
      setCursor(page.next_cursor);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else if (error instanceof ApiError && error.status === 404) setUnavailable(true);
      else setError(messageFor(error));
    }).finally(() => {
      if (!controller.signal.aborted) setPending(null);
    });
    return () => controller.abort();
  }, [pending, token, onExpired]);

  function load(next?: string) {
    setError('');
    setUnavailable(false);
    setPending({ cursor: next });
  }

  return <main className="container cloud-page" aria-busy={Boolean(pending)}>
    <div className="cloud-page-heading">
      <h1>广场</h1>
      <button type="button" className="btn" disabled={Boolean(pending)} onClick={() => load()}>刷新</button>
    </div>
    {error && <p className="error-banner" role="alert">{error}</p>}
    {unavailable ? <p className="empty-box">当前云端版本尚未开放广场。</p> : <>
      {items.length > 0 ? <ul className="cloud-list">
        {items.map((entry) => <li key={entry.path}>
          <button type="button" className="cloud-list-item cloud-entry" onClick={() => onOpen(entry)}>
            <strong>{entry.title}</strong>
            <span className="cloud-muted">
              {[entry.sub_name, entry.date, `${entry.rec_count} 人推荐`].filter(Boolean).join(' · ')}
            </span>
            {entry.recommenders[0] && <span>
              {entry.recommenders[0].nickname}
              {entry.recommenders[0].note && ` · ${entry.recommenders[0].note}`}
            </span>}
          </button>
        </li>)}
      </ul> : pending ? <p role="status">正在加载广场…</p> :
        !error && <p className="empty-box">广场还没有推荐。</p>}
      {cursor && <button type="button" className="btn cloud-load-more" disabled={Boolean(pending)}
        onClick={() => load(cursor)}>{pending?.cursor ? '正在加载…' : '加载更多'}</button>}
    </>}
  </main>;
}

export function NicknameForm({ token, nickname, onSaved, onCancel, onExpired }: {
  token: string;
  nickname: string | null;
  onSaved: (nickname: string) => void;
  onCancel: () => void;
  onExpired: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const input = new FormData(event.currentTarget).get('nickname');
    const value = String(input).trim().replace(/\s+/gu, ' ').normalize('NFC');
    if ([...value].length < 2 || [...value].length > 20) {
      setError('昵称需要 2–20 个字符。');
      return;
    }
    setError('');
    setBusy(true);
    try {
      const result = await saveNickname(token, value);
      onSaved(result.nickname);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  return <form className="cloud-panel cloud-form" onSubmit={submit}>
    <label htmlFor="cloud-nickname">公开昵称</label>
    <input id="cloud-nickname" name="nickname" defaultValue={nickname ?? ''}
      autoComplete="nickname" required disabled={busy} aria-describedby="cloud-nickname-hint" />
    <small id="cloud-nickname-hint" className="cloud-muted">2–20 个字符，昵称会显示在你的推荐旁。</small>
    {error && <p className="error-banner" role="alert">{error}</p>}
    <div className="cloud-options">
      <button type="submit" className="btn primary sm" disabled={busy}>{busy ? '正在保存…' : '保存昵称'}</button>
      <button type="button" className="btn sm" disabled={busy} onClick={onCancel}>取消</button>
    </div>
  </form>;
}

export function Recommendations({ token, path, nickname, onEditNickname, onExpired, onChanged }: {
  token: string;
  path: string;
  nickname: string | null;
  onEditNickname: () => void;
  onExpired: () => void;
  onChanged: (count: number) => void;
}) {
  const [listing, setListing] = useState<{ count: number; items: Recommendation[] } | null>(null);
  const [note, setNote] = useState('');
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [unavailable, setUnavailable] = useState(false);
  const mine = listing?.items.find((item) => item.mine);

  useEffect(() => {
    const controller = new AbortController();
    void getRecommendations(token, path, controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setListing(result);
      setNote(result.items.find((item) => item.mine)?.note ?? '');
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else if (error instanceof ApiError && error.status === 404) setUnavailable(true);
      else setError(messageFor(error));
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [onExpired, path, revision, token]);

  function reload() {
    setError('');
    setLoading(true);
    setRevision((value) => value + 1);
  }

  async function change(next: string | null) {
    if (busy || loading) return;
    setError('');
    setBusy(true);
    try {
      const { count } = await saveRecommendation(token, path, next);
      onChanged(count);
      reload();
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  return <section className="cloud-panel" aria-label="推荐" aria-busy={loading || busy}>
    {unavailable ? <p>这篇内容当前不可推荐。</p> : <>
      {loading && <p role="status">正在读取推荐…</p>}
      {error && <><p className="error-banner" role="alert">{error}</p>
        <button type="button" className="btn sm" disabled={loading || busy} onClick={reload}>重新读取</button></>}
      {listing && <>
        <h2>{listing.count} 人推荐</h2>
        {listing.items.length > 0 && <ul className="cloud-recommenders">
          {listing.items.map((item) => <li key={item.nickname}>
            <strong>{item.nickname}{item.mine ? '（我）' : ''}</strong>{item.note && <span> · {item.note}</span>}
          </li>)}
        </ul>}
        {nickname === null ?
          <button type="button" className="btn sm" onClick={onEditNickname}>先设置公开昵称</button> :
          <form className="cloud-form" onSubmit={(event) => {
            event.preventDefault();
            void change(note.trim().normalize('NFC'));
          }}>
            <label htmlFor="cloud-recommend-note">推荐附言（可选，最多 140 个字符）</label>
            <input id="cloud-recommend-note" value={note} onChange={(event) => setNote(event.target.value)}
              disabled={busy || loading} />
            <div className="cloud-options">
              <button type="submit" className="btn primary sm"
                disabled={busy || loading || [...note.trim().normalize('NFC')].length > 140 || Boolean(mine && note === mine.note)}>
                {mine ? '保存附言' : '推荐到广场'}
              </button>
              {(mine || listing.count > listing.items.length) && <button type="button" className="btn sm" disabled={busy || loading}
                onClick={() => void change(null)}>撤回推荐</button>}
            </div>
          </form>}
      </>}
    </>}
  </section>;
}

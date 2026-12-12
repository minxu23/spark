import { Children, isValidElement, useCallback, useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { getCatalog, getLatest, getNote, getPublicFile, isUnauthorized, messageFor, register, setFollowing, signIn, signOut } from './api';
import type { CloudEntry, CloudSession, CloudSubscription } from './api';
import {
  episodeVersions, externalNoteLink, isEpisodeLinkRow, linkedPublicMarkdown, markdownBody, noteImagePath,
  subscriptionKind, subscriptionKinds, subscriptionLabel,
} from './reading';
import type { SubscriptionKind } from './reading';
import { NicknameForm, Recommendations, Square } from './CloudCommunity';
import CloudMine from './CloudMine';
import CloudWorkbench from './CloudWorkbench';
import CloudBookmarks from './CloudBookmarks';
import CloudReadingFlags from './CloudReadingFlags';
import './cloud.css';

const TABS = [
  ['latest', '我的最新'],
  ['catalog', '订阅目录'],
  ['square', '广场'],
  ['bookmarks', '收藏'],
  ['mine', '我的'],
] as const;

type Tab = typeof TABS[number][0];
type KindFilter = 'all' | SubscriptionKind;

function Login({ notice, onSignIn }: { notice: string; onSignIn: (session: CloudSession) => void }) {
  const [mode, setMode] = useState<'login' | 'register'>('login');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const inviting = mode === 'register';

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const values = new FormData(form);
    const email = String(values.get('email')).trim();
    const password = String(values.get('password'));
    const passwordInput = form.elements.namedItem('password');
    if (passwordInput instanceof HTMLInputElement) passwordInput.value = '';
    setBusy(true);
    setError('');
    try {
      const session = inviting
        ? await register(email, password, String(values.get('invite')).trim())
        : await signIn(email, password);
      onSignIn(session);
    } catch (error) {
      setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="cloud-login">
      <form className="cloud-login-card" key={mode} onSubmit={submit}>
        <h1>Spark Cloud</h1>
        <div className="cloud-options cloud-login-options" role="group" aria-label="账号操作">
          <button type="button" className="btn sm" aria-pressed={!inviting} disabled={busy}
            onClick={() => { setMode('login'); setError(''); }}>邮箱登录</button>
          <button type="button" className="btn sm" aria-pressed={inviting} disabled={busy}
            onClick={() => { setMode('register'); setError(''); }}>用邀请码注册</button>
        </div>
        {(error || notice) && <p className="error-banner" role="alert">{error || notice}</p>}
        <label htmlFor="cloud-email">邮箱</label>
        <input id="cloud-email" name="email" type="email" autoComplete="username" required />
        {inviting && <>
          <label htmlFor="cloud-invite">邀请码</label>
          <input id="cloud-invite" name="invite" type="text" autoComplete="off" required />
        </>}
        <label htmlFor="cloud-password">密码</label>
        <input id="cloud-password" name="password" type="password"
          autoComplete={inviting ? 'new-password' : 'current-password'}
          minLength={inviting ? 10 : undefined} required />
        <button className="btn primary" type="submit" disabled={busy}>
          {busy ? '请稍候…' : inviting ? '注册并登录' : '登录'}
        </button>
        {!inviting && <a href="/cloud-reset" className="cloud-reset-link" target="_blank" rel="noreferrer">找回密码</a>}
      </form>
    </main>
  );
}

function Note({ item, token, nickname, backLabel, onExpired, onBack, onEditNickname, onRecommendation }: {
  item: CloudEntry;
  token: string;
  nickname?: string | null;
  backLabel: string;
  onExpired: () => void;
  onBack: () => void;
  onEditNickname: () => void;
  onRecommendation: (count: number) => void;
}) {
  const [documents, setDocuments] = useState([item.path]);
  const path = documents[documents.length - 1];
  const [showRecommendations, setShowRecommendations] = useState(false);
  const versions = item.kind === 'episode' ? episodeVersions(item.path, item.episode_files) : [];
  const source = item.source ? externalNoteLink(item.source, window.location.origin) : null;

  return (
    <main className="container cloud-page cloud-note-page">
      <button type="button" className="btn" onClick={() => {
        if (documents.length > 1) setDocuments((open) => open.slice(0, -1));
        else onBack();
      }}>{documents.length > 1 ? '返回上一篇' : backLabel}</button>
      <h1>{item.title}</h1>
      <p className="cloud-muted">{[item.sub_name, item.date].filter(Boolean).join(' · ')}</p>
      {source && <p><a className="cloud-reset-link" href={source} target="_blank" rel="noreferrer">查看原文</a></p>}
      <div className="cloud-note-tools">
        {versions.length > 0 && <div className="cloud-options" role="group" aria-label="播客稿件">
          {versions.map((version) => <button type="button" className="btn sm" key={version.id}
            aria-pressed={path === version.path} onClick={() => setDocuments([version.path])}>{version.label}</button>)}
        </div>}
        {nickname !== undefined && <button type="button" className="btn sm" aria-expanded={showRecommendations}
          onClick={() => setShowRecommendations((visible) => !visible)}>
          推荐{item.rec_count === undefined ? '' : `（${item.rec_count}）`}
        </button>}
      </div>
      <div className="cloud-panel-heading">
        <CloudReadingFlags token={token} entry={{ title: item.title, scope: 'public', path: item.path }} onExpired={onExpired} />
      </div>
      {showRecommendations && nickname !== undefined && <Recommendations token={token} path={item.path}
        nickname={nickname} onEditNickname={onEditNickname} onExpired={onExpired} onChanged={onRecommendation} />}
      <NoteBody key={path} path={path} token={token} onExpired={onExpired} episode={item.kind === 'episode'}
        onOpenDocument={(next) => setDocuments((open) => [...open, next])} />
    </main>
  );
}

const IMAGE_TYPE = /^image\/(?:png|jpeg|gif|webp)$/iu;

function PublicImage({ token, path, alt, onExpired }: {
  token: string; path: string; alt: string; onExpired: () => void;
}) {
  const [url, setUrl] = useState('');
  const [error, setError] = useState('');
  useEffect(() => {
    let objectUrl = '';
    const controller = new AbortController();
    void getPublicFile(token, path, controller.signal).then(async (response) => {
      const blob = await response.blob();
      if (controller.signal.aborted) return;
      if (!IMAGE_TYPE.test(blob.type)) {
        setError('无法预览图片。');
        return;
      }
      objectUrl = URL.createObjectURL(blob);
      setUrl(objectUrl);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else setError('无法读取图片。');
    });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [onExpired, path, token]);

  if (error) return <span className="cloud-muted">{alt ? `${alt} · ${error}` : error}</span>;
  return url ? <img src={url} alt={alt} /> : <span className="cloud-muted">{alt || '正在读取图片…'}</span>;
}

function NoteBody({ path, token, onExpired, onOpenDocument, episode }: {
  path: string;
  token: string;
  onExpired: () => void;
  onOpenDocument: (path: string) => void;
  episode: boolean;
}) {
  const [content, setContent] = useState<string | null>(null);
  const [error, setError] = useState('');
  const markdown = /\.md$/iu.test(path);

  useEffect(() => {
    if (!markdown) return;
    const controller = new AbortController();
    void getNote(token, path, controller.signal).then((text) => {
      if (!controller.signal.aborted) setContent(text);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    });
    return () => controller.abort();
  }, [markdown, path, onExpired, token]);

  if (!markdown) return <p className="cloud-muted">这个文件无法在阅读器中预览。</p>;
  if (error) return <p className="error-banner" role="alert">{error}</p>;
  if (content === null) return <p role="status">正在读取笔记…</p>;
  return <article className="cloud-note">
    <Markdown remarkPlugins={[remarkGfm]} skipHtml components={{
      p({ node, children }) {
        if (!episode || !isEpisodeLinkRow(node)) return <p>{children}</p>;
        return <div className="cloud-episode-links" role="group" aria-label="稿件和来源">
          {Children.toArray(children).filter(isValidElement)}
        </div>;
      },
      img({ src, alt }) {
        const image = typeof src === 'string' ? noteImagePath(path, src, 'Spark') : null;
        return image ? <PublicImage key={image} token={token} path={image} alt={alt ?? ''} onExpired={onExpired} /> :
          <span className="cloud-muted">{alt || '外部图片'}</span>;
      },
      a({ href, children }) {
        if (!href) return <>{children}</>;
        if (href.startsWith('#')) return <a href={href}>{children}</a>;
        const origin = window.location.origin;
        const document = linkedPublicMarkdown(path, href, origin);
        if (document && document !== path) {
          return <button type="button" className="cloud-document-link" onClick={() => onOpenDocument(document)}>
            {children}
          </button>;
        }
        const external = externalNoteLink(href, origin);
        return external ? <a href={external} target="_blank" rel="noreferrer">{children}</a> : <>{children}</>;
      },
    }}>{markdownBody(content)}</Markdown>
  </article>;
}

function Workspace({ session, onEnd }: { session: CloudSession; onEnd: (notice?: string) => void }) {
  const { token } = session;
  const [tab, setTab] = useState<Tab>('latest');
  const [workbenchOpen, setWorkbenchOpen] = useState(false);
  const [kindFilter, setKindFilter] = useState<KindFilter>('all');
  const [catalog, setCatalog] = useState<CloudSubscription[]>([]);
  const [latest, setLatest] = useState<CloudEntry[]>([]);
  const [nextBefore, setNextBefore] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  const moreRequest = useRef<AbortController | null>(null);
  const fetched = useRef<{ catalog: number | null; latest: number | null }>({ catalog: null, latest: null });
  const [selected, setSelected] = useState<CloudEntry | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [followingId, setFollowingId] = useState('');
  const [signingOut, setSigningOut] = useState(false);
  const [nickname, setNickname] = useState(session.account.nickname);
  const [nicknameOpen, setNicknameOpen] = useState(false);
  const nicknameEditor = useRef<HTMLDivElement>(null);
  const onExpired = useCallback(() => onEnd('会话已过期，请重新登录。'), [onEnd]);
  const reportError = useCallback((error: unknown) => {
    if (isUnauthorized(error)) onExpired();
    else setError(messageFor(error));
  }, [onExpired]);

  useEffect(() => {
    if (tab !== 'catalog' && tab !== 'latest') return;
    const controller = new AbortController();
    setLoading(true);
    setLoadingMore(false);
    setError('');

    async function load() {
      try {
        // Reuse what this refresh round already fetched, so switching tabs does not ask the server again.
        const needCatalog = fetched.current.catalog !== refresh;
        const needLatest = tab === 'latest' && fetched.current.latest !== refresh;
        const [subscriptions, page] = await Promise.all([
          needCatalog ? getCatalog(token, controller.signal) : null,
          needLatest ? getLatest(token, controller.signal) : null,
        ]);
        if (controller.signal.aborted) return;
        if (subscriptions) {
          setCatalog(subscriptions);
          fetched.current.catalog = refresh;
        }
        if (page) {
          setLatest(page.items);
          setNextBefore(page.next_before);
          fetched.current.latest = refresh;
        }
      } catch (error) {
        if (!controller.signal.aborted) reportError(error);
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }

    void load();
    return () => {
      controller.abort();
      moreRequest.current?.abort();
      moreRequest.current = null;
    };
  }, [refresh, reportError, tab, token]);

  useEffect(() => {
    if (nicknameOpen) nicknameEditor.current?.querySelector('input')?.focus();
  }, [nicknameOpen]);

  async function loadMore() {
    if (!nextBefore || moreRequest.current || loading) return;
    const controller = new AbortController();
    moreRequest.current = controller;
    setLoadingMore(true);
    setError('');
    try {
      const page = await getLatest(token, controller.signal, nextBefore);
      if (controller.signal.aborted) return;
      setLatest((current) => {
        const existing = new Set(current.map((entry) => entry.path));
        return [...current, ...page.items.filter((entry) => !existing.has(entry.path))];
      });
      setNextBefore(page.next_before);
    } catch (error) {
      if (!controller.signal.aborted) reportError(error);
    } finally {
      if (moreRequest.current === controller) {
        moreRequest.current = null;
        setLoadingMore(false);
      }
    }
  }

  async function toggleFollow(sub: CloudSubscription) {
    setFollowingId(sub.id);
    setError('');
    const following = !sub.following;
    try {
      await setFollowing(token, sub.id, following);
      setCatalog((subscriptions) => subscriptions
        .filter((item) => item.id !== sub.id || following || !item.removed)
        .map((item) => item.id === sub.id ? { ...item, following } : item));
    } catch (error) {
      reportError(error);
    } finally {
      setFollowingId('');
    }
  }

  async function logout() {
    setSigningOut(true);
    try {
      await signOut(token);
      onEnd();
    } catch (error) {
      if (!isUnauthorized(error)) onEnd('已清除本机会话。云端退出请求未成功。');
      else onEnd();
    }
  }

  function chooseTab(next: Tab) {
    setSelected(null);
    setWorkbenchOpen(false);
    if (tab !== next) {
      setTab(next);
      setLoading(true);
    }
  }

  function updateRecommendation(count: number) {
    if (!selected) return;
    const { path } = selected;
    setSelected((current) => current?.path === path ? { ...current, rec_count: count } : current);
    setLatest((current) => current.map((entry) => entry.path === path ? { ...entry, rec_count: count } : entry));
  }

  const kindsBySubscription = new Map(catalog.map((item) => [item.id, item.kind]));
  const kindOfEntry = (item: CloudEntry) => subscriptionKind(kindsBySubscription.get(item.sub_id) ?? item.kind);
  const visibleCatalog = catalog.filter((item) => kindFilter === 'all' || subscriptionKind(item.kind) === kindFilter);
  const visibleLatest = latest.filter((item) => kindFilter === 'all' || kindOfEntry(item) === kindFilter);
  const hasOther = kindFilter === 'other' || catalog.some((item) => subscriptionKind(item.kind) === 'other')
    || (tab === 'latest' && latest.some((item) => kindOfEntry(item) === 'other'));

  return (
    <>
      <header className="topbar cloud-topbar">
        <div className="container cloud-topbar-inner">
          <span className="brand">Spark Cloud</span>
          <nav className="nav" aria-label="Spark Cloud">
            {TABS.map(([id, label]) => <button type="button" key={id}
              className={tab === id ? 'nav-item active' : 'nav-item'}
              aria-current={tab === id ? 'page' : undefined} onClick={() => chooseTab(id)}>{label}</button>)}
          </nav>
          <div className="cloud-account">
            <span className="cloud-muted">{session.account.email}</span>
            {nickname !== undefined && <button type="button" className="btn sm" aria-expanded={nicknameOpen}
              onClick={() => setNicknameOpen((open) => !open)}>{nickname ? `昵称 · ${nickname}` : '设置昵称'}</button>}
            <button type="button" className="btn sm" disabled={signingOut} onClick={() => void logout()}>退出登录</button>
          </div>
        </div>
      </header>
      {nicknameOpen && nickname !== undefined && <div className="container cloud-nickname" ref={nicknameEditor}>
        <NicknameForm token={token} nickname={nickname} onExpired={onExpired} onCancel={() => setNicknameOpen(false)}
          onSaved={(value) => { setNickname(value); setNicknameOpen(false); }} />
      </div>}

      {selected ? <Note key={selected.path} item={selected} token={token} nickname={nickname} onExpired={onExpired}
        backLabel={tab === 'square' ? '返回广场' : tab === 'bookmarks' ? '返回收藏' : '返回我的最新'} onBack={() => setSelected(null)}
        onEditNickname={() => setNicknameOpen(true)} onRecommendation={updateRecommendation} /> :
        tab === 'square' ? <Square token={token} onExpired={onExpired} onOpen={(entry) => {
          const podcast = latest.find((item) => item.path === entry.path);
          setSelected({ ...entry, sub_id: podcast?.sub_id ?? '', episode_files: podcast?.episode_files });
        }} /> :
        tab === 'mine' ? (
          workbenchOpen
            ? <CloudWorkbench token={token} onExpired={onExpired} onBack={() => setWorkbenchOpen(false)} />
            : <CloudMine token={token} onExpired={onExpired} onOpenWorkbench={() => setWorkbenchOpen(true)} />
        ) :
        tab === 'bookmarks' ? <CloudBookmarks token={token} onExpired={onExpired} onOpenPublic={(entry) => {
          const known = latest.find((item) => item.path === entry.path);
          setSelected(known ?? { path: entry.path, title: entry.title || entry.path, kind: 'article',
            sub_id: '', sub_name: '', date: '' });
        }} /> : (
        <main className="container cloud-page" aria-busy={loading}>
          <div className="cloud-page-heading">
            <h1>{tab === 'catalog' ? '订阅目录' : '我的最新'}</h1>
            <button type="button" className="btn" disabled={loading || loadingMore || Boolean(followingId)}
              onClick={() => setRefresh((value) => value + 1)}>刷新</button>
          </div>
          <div className="cloud-options cloud-kind-filter" role="group" aria-label="订阅分类">
            <button type="button" className="btn sm" aria-pressed={kindFilter === 'all'}
              onClick={() => setKindFilter('all')}>全部</button>
            {subscriptionKinds.filter(({ id }) => id !== 'other' || hasOther).map(({ id, label }) => (
              <button type="button" className="btn sm" key={id} aria-pressed={kindFilter === id}
                onClick={() => setKindFilter(id)}>{label}</button>
            ))}
          </div>
          {error && <p className="error-banner" role="alert">{error}</p>}
          {loading ? <p role="status">正在加载…</p> : tab === 'catalog' ? (
            visibleCatalog.length ? (
              <ul className="cloud-list">
                {visibleCatalog.map((sub) => (
                  <li className="cloud-list-item" key={sub.id}>
                    <div>
                      <h2>{sub.name}</h2>
                      {sub.description && <p>{sub.description}</p>}
                      <span className="cloud-muted">{sub.removed ? '已下架' : subscriptionLabel(sub.kind)}</span>
                    </div>
                    <button type="button" className="btn" disabled={Boolean(followingId) || (sub.removed && !sub.following)}
                      aria-label={`${sub.following ? '取消关注' : '关注'} ${sub.name}`}
                      onClick={() => void toggleFollow(sub)}>
                      {followingId === sub.id ? '请稍候…' : sub.following ? '取消关注' : '关注'}
                    </button>
                  </li>
                ))}
              </ul>
            ) : !error && <p className="empty-box">{catalog.length ? '这个分类还没有订阅。' : '云端还没有公共订阅。'}</p>
          ) : visibleLatest.length ? (
            <ul className="cloud-list">
              {visibleLatest.map((entry) => (
                <li key={entry.path}>
                  <button type="button" className="cloud-list-item cloud-entry" onClick={() => setSelected(entry)}>
                    <strong>{entry.title}</strong>
                    <span className="cloud-muted">{[entry.sub_name, entry.date].filter(Boolean).join(' · ')}</span>
                  </button>
                </li>
              ))}
            </ul>
          ) : !error && <div className="empty-box">
            <p>{kindFilter === 'all'
              ? '关注有内容的订阅后，已处理的笔记会出现在这里。'
              : nextBefore ? '当前没有这类笔记，可以继续加载。' : '这个分类还没有新的笔记。'}</p>
            {kindFilter === 'all' && !catalog.some((sub) => sub.following) &&
              <button type="button" className="btn" onClick={() => chooseTab('catalog')}>去订阅目录</button>}
          </div>}
          {tab === 'latest' && !loading && nextBefore && (
            <button type="button" className="btn cloud-load-more" disabled={loadingMore}
              onClick={() => void loadMore()}>{loadingMore ? '正在加载…' : '加载更多'}</button>
          )}
        </main>
      )}
    </>
  );
}

export default function CloudApp() {
  const [session, setSession] = useState<CloudSession | null>(null);
  const [notice, setNotice] = useState('');
  const endSession = useCallback((message = '') => {
    setSession(null);
    setNotice(message);
  }, []);

  return session ? <Workspace session={session} onEnd={endSession} /> :
    <Login notice={notice} onSignIn={setSession} />;
}

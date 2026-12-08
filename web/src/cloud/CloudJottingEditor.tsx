import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { getJotting, isUnauthorized, messageFor, saveJotting } from './api';
import type { PrivateFile } from './api';

export default function CloudJottingEditor({ token, path, onSaved, onCancel, onExpired }: {
  token: string;
  path?: string;
  onSaved: (file: PrivateFile) => void;
  onCancel: () => void;
  onExpired: () => void;
}) {
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [sha, setSha] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    void getJotting(token, path, controller.signal).then((draft) => {
      if (controller.signal.aborted) return;
      setTitle(draft.title);
      setBody(draft.body);
      setSha(draft.sha);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    });
    return () => controller.abort();
  }, [onExpired, path, token]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || (!title.trim() && !body.trim()) || (path && !sha)) return;
    setBusy(true);
    setError('');
    try {
      const file = await saveJotting(token, title, body, path ? { path, sha } : undefined);
      onSaved(file);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  return <form className="cloud-panel cloud-form" onSubmit={save}>
    <h2>{path ? '编辑随手记' : '写一条随手记'}</h2>
    {error && <p className="error-banner" role="alert">{error}</p>}
    <label htmlFor="jotting-title">标题</label>
    <input id="jotting-title" value={title} onChange={(event) => setTitle(event.target.value)}
      maxLength={200} disabled={busy || Boolean(path && !sha)} />
    <label htmlFor="jotting-body">正文</label>
    <textarea id="jotting-body" value={body} onChange={(event) => setBody(event.target.value)}
      maxLength={16000} rows={9} disabled={busy || Boolean(path && !sha)} />
    <div className="cloud-options">
      <button className="btn primary" disabled={busy || (!title.trim() && !body.trim()) || Boolean(path && !sha)}>
        {busy ? '正在保存…' : '保存'}
      </button>
      <button type="button" className="btn" disabled={busy} onClick={onCancel}>取消</button>
    </div>
  </form>;
}

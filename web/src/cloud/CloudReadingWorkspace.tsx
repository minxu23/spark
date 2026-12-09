import { useEffect, useState } from 'react';
import CloudMine, { PrivateReader } from './CloudMine';
import { isUnauthorized, messageFor, readAnnotations, saveReflection } from './api';
import type { PrivateAnnotations, PrivateFile } from './api';

function ReadingNote({ file, token, onExpired }: { file: PrivateFile; token: string; onExpired: () => void }) {
  const [note, setNote] = useState<PrivateAnnotations | null>(null);
  const [reflection, setReflection] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [showArticle, setShowArticle] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    void readAnnotations(token, file.path, controller.signal).then((data) => {
      if (!controller.signal.aborted) {
        setNote(data);
        setReflection(data.reflection);
      }
    }).catch((error) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    });
    return () => controller.abort();
  }, [file.path, onExpired, token]);

  async function save() {
    if (!note || busy) return;
    setBusy(true);
    setSaved(false);
    setError('');
    try {
      const updated = await saveReflection(token, file.path, note.sha, reflection);
      setNote(updated);
      setReflection(updated.reflection);
      setSaved(true);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  return <section className="cloud-panel cloud-form" aria-label="读书笔记">
    <h3>{file.path.split('/').at(-1)?.replace(/\.md$/iu, '')}</h3>
    {error && <p className="error-banner" role="alert">{error}</p>}
    {saved && <p role="status">已保存读后感。</p>}
    {!note && !error && <p>正在读取批注…</p>}
    {note && <>
      {note.items.map((item, i) => <div key={i}>
        {item.section && <h4>{item.section}</h4>}
        <blockquote>{item.mark}</blockquote>
        {item.notes.map((text, j) => <p key={j}>{text}</p>)}
      </div>)}
      {note.loose.map((text, i) => <p key={i}>{text}</p>)}
      <label htmlFor="cloud-reflection">读后感</label>
      <textarea id="cloud-reflection" rows={5} maxLength={6000} value={reflection} disabled={busy}
        onChange={(event) => { setReflection(event.target.value); setSaved(false); }} />
      <button type="button" className="btn primary" disabled={busy || reflection === note.reflection}
        onClick={() => void save()}>保存读后感</button>
    </>}
    <button type="button" className="btn sm" aria-expanded={showArticle}
      onClick={() => setShowArticle((old) => !old)}>{showArticle ? '收起原笔记' : '打开原笔记'}</button>
    {showArticle && <PrivateReader key={note?.sha ?? file.sha} path={file.path} token={token} onExpired={onExpired} />}
  </section>;
}

export default function CloudReadingWorkspace({ files, token, onExpired }: {
  files: PrivateFile[]; token: string; onExpired: () => void;
}) {
  const [view, setView] = useState<'reading' | 'jottings'>('reading');
  const [file, setFile] = useState<PrivateFile | null>(null);
  const [search, setSearch] = useState('');
  const shown = files.filter((item) => item.path.toLowerCase().includes(search.trim().toLowerCase())).slice(0, 60);
  return <section aria-label="批注随记">
    <h2>批注随记</h2>
    <div className="ws-nav cloud-source-switch" role="group" aria-label="笔记类型">
      <button type="button" aria-pressed={view === 'reading'} onClick={() => setView('reading')}>读书笔记</button>
      <button type="button" aria-pressed={view === 'jottings'} onClick={() => setView('jottings')}>随手记</button>
    </div>
    {view === 'jottings' ? <CloudMine token={token} onExpired={onExpired} tool="reading" /> : <>
      <div className="cloud-form">
        <label htmlFor="reading-note-search">在私有库选一篇笔记</label>
        <input id="reading-note-search" type="search" value={search}
          onChange={(event) => setSearch(event.target.value)} placeholder="按文件名或目录筛选" />
      </div>
      {shown.length ? <div className="cloud-report-sources">
        {shown.map((item) => <button type="button" key={item.path} className="btn sm" aria-pressed={file?.path === item.path}
          onClick={() => setFile(item)}>{item.path}</button>)}
      </div> : <p className="cloud-muted">没有匹配的私有笔记。</p>}
      {file && <ReadingNote key={file.path} file={file} token={token} onExpired={onExpired} />}
    </>}
  </section>;
}

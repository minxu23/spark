import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { ApiError } from '../api/client';
import {
  changeTrashItem, getPrivateFile, getPrivateFiles, getPrivateUsage, getTrash, isUnauthorized,
  messageFor, trashPrivateFile, uploadPrivateFile,
} from './api';
import type { PrivateFile, PrivateUsage, TrashListing } from './api';
import CloudReadingFlags from './CloudReadingFlags';
import CloudJottingEditor from './CloudJottingEditor';
import { markdownBody } from './reading';

const PRIVATE_ROOT = 'Spark';
const TOP_FOLDERS = ['会议', '播客', '信息', '剪藏', '论文', '笔记', '报告'];
const IMAGE_EXTENSION = /\.(?:png|jpe?g|gif|webp)$/iu;
const IMAGE_TYPE = /^image\/(?:png|jpeg|gif|webp)$/iu;

function fileName(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1);
}

function sizeLabel(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
}

function writableFolder(folder: string): boolean {
  const parts = folder.split('/');
  return parts[0] === PRIVATE_ROOT && TOP_FOLDERS.includes(parts[1]) && parts.length <= 13;
}

function PrivateImage({ token, path, alt, onExpired }: {
  token: string; path: string; alt: string; onExpired: () => void;
}) {
  const [url, setUrl] = useState('');
  const [error, setError] = useState('');
  useEffect(() => {
    let objectUrl = '';
    const controller = new AbortController();
    void getPrivateFile(token, path, controller.signal).then(async (response) => {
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

function relativeImage(notePath: string, src: string): string | null {
  if (!src || /^[\w+.-]+:|^\/|\\/u.test(src)) return null;
  try {
    const base = new URL(notePath.split('/').map(encodeURIComponent).join('/'), 'https://spark.invalid/');
    const path = decodeURIComponent(new URL(src, base).pathname.slice(1));
    return path.startsWith(PRIVATE_ROOT + '/') && IMAGE_EXTENSION.test(path) ? path : null;
  } catch {
    return null;
  }
}

export function PrivateReader({ path, token, onExpired, onOpenNote }: {
  path: string; token: string; onExpired: () => void; onOpenNote?: (path: string) => void;
}) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [downloading, setDownloading] = useState(false);
  const markdown = /\.md$/iu.test(path);
  useEffect(() => {
    if (!markdown) return;
    const controller = new AbortController();
    void getPrivateFile(token, path, controller.signal).then(async (response) => {
      const content = await response.text();
      if (!controller.signal.aborted) setText(content);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    });
    return () => controller.abort();
  }, [markdown, onExpired, path, token]);

  async function download() {
    if (downloading) return;
    setDownloading(true);
    setError('');
    try {
      const response = await getPrivateFile(token, path, AbortSignal.timeout(120000));
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = url;
      link.download = fileName(path);
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setDownloading(false);
    }
  }

  return <>
    <div className="cloud-options">
      <button type="button" className="btn sm" disabled={downloading}
        onClick={() => void download()}>{downloading ? '正在下载…' : '下载文件'}</button>
      {markdown && <CloudReadingFlags token={token} entry={{ title: fileName(path), scope: 'private', path }}
        onExpired={onExpired} />}
    </div>
    {error && <p className="error-banner" role="alert">{error}</p>}
    {markdown && (text !== null ? <article className="cloud-note">
      <Markdown remarkPlugins={[remarkGfm]} skipHtml components={{
        a({ href, children }) {
          if (onOpenNote && href && !/^(?:[a-z][a-z0-9+.-]*:|\/|#)/iu.test(href)) {
            try {
              const relative = decodeURIComponent(href);
              if (!relative.includes('/') && !relative.includes('\\') && /^\d{2} .+\.md$|^大会总结\.md$/u.test(relative)) {
                return <button type="button" className="cloud-document-link"
                  onClick={() => onOpenNote(path.slice(0, path.lastIndexOf('/') + 1) + relative)}>{children}</button>;
              }
            } catch {
              // Leave malformed URLs as regular reader links.
            }
          }
          return <a href={href} rel="noreferrer">{children}</a>;
        },
        img({ src, alt }) {
          const image = typeof src === 'string' ? relativeImage(path, src) : null;
          return image ? <PrivateImage key={image} token={token} path={image} alt={alt ?? ''} onExpired={onExpired} /> :
            <span className="cloud-muted">{alt || '外部图片'}</span>;
        },
      }}>{markdownBody(text)}</Markdown>
    </article> : !error && <p role="status">正在读取文件…</p>)}
    {IMAGE_EXTENSION.test(path) && <div className="cloud-note">
      <PrivateImage token={token} path={path} alt={fileName(path)} onExpired={onExpired} />
    </div>}
  </>;
}

export default function CloudMine({ token, onExpired, tool, onOpenWorkbench }: {
  token: string;
  onExpired: () => void;
  tool?: 'reading' | 'cleanup';
  onOpenWorkbench?: () => void;
}) {
  const [files, setFiles] = useState<PrivateFile[]>([]);
  const [usage, setUsage] = useState<PrivateUsage | null>(null);
  const [trash, setTrash] = useState<TrashListing | null>(null);
  const [editor, setEditor] = useState<{ path?: string } | null>(null);
  const [showTrash, setShowTrash] = useState(tool === 'cleanup');
  const [folder, setFolder] = useState(tool === 'reading' ? `${PRIVATE_ROOT}/笔记` : PRIVATE_ROOT);
  const [selected, setSelected] = useState<PrivateFile | null>(null);
  const [confirmPurge, setConfirmPurge] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const contents = showTrash
      ? getTrash(token, signal).then((result) => { if (!signal.aborted) setTrash(result); })
      : getPrivateFiles(token, signal).then((result) => { if (!signal.aborted) setFiles(result); });
    const space = getPrivateUsage(token, signal).then((result) => { if (!signal.aborted) setUsage(result); });

    void Promise.allSettled([contents, space]).then((results) => {
      if (signal.aborted) return;
      const failures = results.flatMap((result) => result.status === 'rejected' ? [result.reason] : []);
      if (failures.some(isUnauthorized)) onExpired();
      else if (failures.length > 0) setError(messageFor(failures[0]));
      setLoading(false);
    });
    return () => controller.abort();
  }, [onExpired, revision, showTrash, token]);

  function reload() {
    setLoading(true);
    setRevision((value) => value + 1);
  }

  function chooseView(nextTrash: boolean) {
    if (busy) return;
    setError('');
    setNotice('');
    setConfirmPurge(null);
    setSelected(null);
    setEditor(null);
    if (nextTrash !== showTrash) {
      setLoading(true);
      setShowTrash(nextTrash);
    }
  }

  async function mutate(action: () => Promise<void>, message: string, onDone: () => void) {
    if (busy || loading) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await action();
      onDone();
      setNotice(message);
      reload();
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else {
        setError(messageFor(error));
        if (error instanceof ApiError && (error.status === 404 || error.status === 412)) {
          setSelected(null);
          reload();
        }
      }
    } finally {
      setBusy(false);
    }
  }

  const uploadTypes = usage?.upload_types ?? { '.md': usage?.file_max_bytes ?? 8 * 1024 ** 2 };
  const uploadFolders = new Set(TOP_FOLDERS.map((name) => PRIVATE_ROOT + '/' + name));
  if (writableFolder(folder)) uploadFolders.add(folder);
  const folderParts = folder.split('/');
  const prefix = folder + '/';
  const children = new Set<string>(folder === PRIVATE_ROOT ? TOP_FOLDERS : []);
  const visibleFiles: PrivateFile[] = [];
  for (const file of files) {
    const parent = file.path.slice(0, file.path.lastIndexOf('/'));
    if (writableFolder(parent)) uploadFolders.add(parent);
    if (!file.path.startsWith(prefix)) continue;
    const child = file.path.slice(prefix.length);
    const slash = child.indexOf('/');
    if (slash >= 0) children.add(child.slice(0, slash));
    else visibleFiles.push(file);
  }

  function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const file = fields.get('file');
    const target = String(fields.get('folder'));
    setError('');
    setNotice('');
    if (!(file instanceof File) || !file.name) return;
    const name = file.name.normalize('NFC');
    const dot = name.lastIndexOf('.');
    const ext = dot < 0 ? '' : name.slice(dot).toLowerCase();
    const limit = Object.hasOwn(uploadTypes, ext) ? uploadTypes[ext] : undefined;
    if (!uploadFolders.has(target) || name.startsWith('.') ||
      /[/\\\p{Cc}]/u.test(name) || new TextEncoder().encode(name).length > 200) {
      setError('请检查目标文件夹和文件名。文件名最长 200 字节，且不能以点开头。');
      return;
    }
    if (limit === undefined || file.size > limit) {
      setError(limit === undefined ? '云端不支持此文件类型。' : `此类型文件最大 ${sizeLabel(limit)}。`);
      return;
    }
    void mutate(() => uploadPrivateFile(token, target + '/' + name, file), `已上传「${name}」。`, () => {
      setFolder(target);
      form.reset();
    });
  }

  const retentionDays = trash?.retention_days ?? usage?.trash?.retention_days;
  const Container = tool ? 'section' : 'main';
  return <Container className={tool ? 'cloud-embedded-tool' : 'container cloud-page'} aria-busy={loading || busy}>
    <div className="cloud-page-heading">
      {tool ? <h2>{tool === 'cleanup' ? '数据清理' : '批注随记'}</h2> : <h1>我的</h1>}
      {!editor && <div className="cloud-options">
        {!showTrash && !selected && <button type="button" className="btn primary" disabled={loading || busy}
          onClick={() => setEditor({})}>写随手记</button>}
        <button type="button" className="btn" disabled={loading || busy} onClick={() => {
          setError('');
          setNotice('');
          reload();
        }}>刷新</button>
      </div>}
    </div>
    <div className="cloud-options cloud-kind-filter" role="group" aria-label={onOpenWorkbench ? '我的页面' : '私有区'}>
      <button type="button" className="btn sm" aria-pressed={!showTrash} disabled={busy}
        onClick={() => chooseView(false)}>私有文件</button>
      {(usage?.trash || showTrash) && <button type="button" className="btn sm" aria-pressed={showTrash} disabled={busy}
        onClick={() => chooseView(true)}>回收区</button>}
      {onOpenWorkbench && <button type="button" className="btn sm" disabled={busy || Boolean(editor)}
        onClick={onOpenWorkbench}>工作台</button>}
    </div>
    {usage && <p className="cloud-muted">云端空间 {sizeLabel(usage.used_bytes)} / {sizeLabel(usage.quota_bytes)}</p>}
    {error && <p className="error-banner" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {loading && <p role="status">正在读取…</p>}
    {editor ? <CloudJottingEditor token={token} path={editor.path} onExpired={onExpired}
      onCancel={() => setEditor(null)} onSaved={(file) => {
        setEditor(null);
        setShowTrash(false);
        setFolder('Spark/笔记');
        setSelected(file);
        setNotice('已保存随手记。');
        reload();
      }} /> : showTrash ? <>
      {retentionDays !== undefined && <p>文件在移入回收区 {retentionDays} 天后自动清除。</p>}
      {trash?.truncated && <p className="cloud-muted">显示 {trash.items.length} / {trash.count} 项。</p>}
      {trash && (trash.items.length > 0 ? <ul className="cloud-list">
        {trash.items.map((item) => <li key={item.id} className="cloud-list-item cloud-private-row">
          <div>
            <h2>{item.name}</h2>
            <p className="cloud-muted">{item.path ?? '原位置不可用'}</p>
            <span className="cloud-muted">
              {sizeLabel(item.size)} · {new Date(item.expires_at * 1000).toLocaleDateString('zh-CN')} 到期
            </span>
          </div>
          {confirmPurge === item.id ? <div className="cloud-options">
            <button type="button" className="btn danger sm" disabled={busy || loading}
              aria-label={`确认彻底删除 ${item.name}`} onClick={() => void mutate(
                () => changeTrashItem(token, item.id, false), '已彻底删除。', () => setConfirmPurge(null),
              )}>确认彻底删除</button>
            <button type="button" className="btn sm" disabled={busy} onClick={() => setConfirmPurge(null)}>取消</button>
          </div> : <div className="cloud-options">
            {item.restorable && <button type="button" className="btn sm" disabled={busy || loading}
              aria-label={`恢复 ${item.name}`} onClick={() => void mutate(
                () => changeTrashItem(token, item.id, true), '已恢复到原位置。', () => setConfirmPurge(null),
              )}>恢复</button>}
            <button type="button" className="btn sm" disabled={busy || loading}
              aria-label={`彻底删除 ${item.name}`} onClick={() => setConfirmPurge(item.id)}>彻底删除</button>
          </div>}
        </li>)}
      </ul> : !loading && <p className="empty-box">回收区是空的。</p>)}
    </> : selected ? <section className="cloud-private-document" aria-label="私有文件阅读">
      <div className="cloud-options">
        <button type="button" className="btn sm" disabled={busy} onClick={() => setSelected(null)}>返回文件夹</button>
        {/^Spark\/笔记\/[^/]+\.md$/u.test(selected.path) && <button type="button" className="btn sm" disabled={busy}
          onClick={() => setEditor({ path: selected.path })}>编辑随手记</button>}
        {usage?.trash && <button type="button" className="btn sm" disabled={busy || loading}
          onClick={() => void mutate(() => trashPrivateFile(token, selected), '已移入回收区。', () => setSelected(null))}>
          移入回收区
        </button>}
      </div>
      <h2>{fileName(selected.path)}</h2>
      <p className="cloud-muted">{selected.path} · {sizeLabel(selected.size)}</p>
      <PrivateReader key={selected.path + ':' + selected.sha} path={selected.path} token={token} onExpired={onExpired} />
    </section> : <>
      {usage && <form className="cloud-panel cloud-upload" onSubmit={upload}>
        <div className="cloud-form">
          <label htmlFor="cloud-upload-folder">上传到</label>
          <select key={folder} id="cloud-upload-folder" name="folder"
            defaultValue={uploadFolders.has(folder) ? folder : 'Spark/笔记'} disabled={busy || loading}>
            {Array.from(uploadFolders).sort().map((destination) => <option key={destination}>{destination}</option>)}
          </select>
        </div>
        <div className="cloud-form">
          <label htmlFor="cloud-upload-file">选择文件</label>
          <input type="file" id="cloud-upload-file" name="file" accept={Object.keys(uploadTypes).join(',')}
            disabled={busy || loading} required />
        </div>
        <button type="submit" className="btn primary" disabled={busy || loading}>{busy ? '正在处理…' : '上传文件'}</button>
      </form>}
      <nav className="cloud-options cloud-kind-filter" aria-label="私有文件夹路径">
        {folderParts.map((label, index) => {
          const target = folderParts.slice(0, index + 1).join('/');
          return <button type="button" className="btn sm" key={target} aria-current={target === folder ? 'location' : undefined}
            disabled={busy} onClick={() => setFolder(target)}>{label}</button>;
        })}
      </nav>
      <ul className="cloud-list">
        {Array.from(children).sort().map((name) => <li key={prefix + name}>
          <button type="button" className="cloud-list-item cloud-entry" disabled={busy}
            onClick={() => setFolder(prefix + name)}><strong>{name}</strong><span className="cloud-muted">文件夹</span></button>
        </li>)}
        {visibleFiles.map((file) => <li key={file.path}>
          <button type="button" className="cloud-list-item cloud-entry" disabled={busy || loading}
            onClick={() => setSelected(file)}><strong>{fileName(file.path)}</strong>
            <span className="cloud-muted">{sizeLabel(file.size)}</span></button>
        </li>)}
      </ul>
      {!loading && !error && !children.size && !visibleFiles.length && <p className="empty-box">这个文件夹是空的。</p>}
    </>}
  </Container>;
}

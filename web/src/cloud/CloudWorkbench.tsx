import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { getPrivateFiles, getReports, isUnauthorized, messageFor, submitReport } from './api';
import type { PrivateFile, ReportJob, ReportListing } from './api';
import { PrivateReader } from './CloudMine';

const ACTIVE = new Set(['queued', 'running']);
const STATUS = { queued: '已排队', running: '正在生成', done: '已生成', failed: '失败' };

export default function CloudWorkbench({ token, onExpired }: { token: string; onExpired: () => void }) {
  const [listing, setListing] = useState<ReportListing | null>(null);
  const [files, setFiles] = useState<PrivateFile[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [filter, setFilter] = useState('');
  const [opened, setOpened] = useState<ReportJob | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [pollError, setPollError] = useState('');
  const [version, setVersion] = useState(0);
  const pending = Boolean(listing?.jobs.some((job) => ACTIVE.has(job.status)));

  useEffect(() => {
    const controller = new AbortController();
    async function load() {
      try {
        const reports = await getReports(token, controller.signal);
        const notes = reports.enabled ? await getPrivateFiles(token, controller.signal) : [];
        if (controller.signal.aborted) return;
        setListing(reports);
        setFiles(notes.filter((note) => /\.md$/i.test(note.path)));
      } catch (error) {
        if (controller.signal.aborted) return;
        if (isUnauthorized(error)) onExpired();
        else setError(messageFor(error));
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }
    void load();
    return () => controller.abort();
  }, [onExpired, token, version]);

  useEffect(() => {
    if (!pending) return;
    const controller = new AbortController();
    let timeout: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const reports = await getReports(token, controller.signal);
        if (controller.signal.aborted) return;
        setListing(reports);
        setPollError('');
        if (reports.jobs.some((job) => ACTIVE.has(job.status))) timeout = setTimeout(() => void poll(), 2500);
      } catch (error) {
        if (controller.signal.aborted) return;
        if (isUnauthorized(error)) onExpired();
        else {
          setPollError(messageFor(error));
          timeout = setTimeout(() => void poll(), 5000);
        }
      }
    }
    timeout = setTimeout(() => void poll(), 2500);
    return () => { controller.abort(); clearTimeout(timeout); };
  }, [onExpired, pending, token]);

  async function launch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || pending || !selected.length) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const sources = files.filter((file) => selected.includes(file.path)).map(({ path, sha }) => ({ path, sha }));
    if (sources.length !== selected.length) {
      setError('所选笔记已更新，请重新选择。');
      return;
    }
    const key = String(fields.get('apiKey') ?? '').trim();
    const input = form.elements.namedItem('apiKey');
    if (input instanceof HTMLInputElement) input.value = '';
    setError('');
    setBusy(true);
    try {
      const job = await submitReport(token, {
        kind: fields.get('kind') === 'review' ? 'review' : 'insight',
        title: String(fields.get('title') ?? '').trim(),
        api_key: key,
        sources,
        consent: fields.get('consent') === 'on',
      });
      setListing((current) => current ? { ...current, jobs: [job, ...current.jobs] } : current);
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  const shown = files.filter(({ path }) => path.toLowerCase().includes(filter.trim().toLowerCase())).slice(0, 100);
  const maxSources = listing?.max_sources ?? 0;

  return <main className="container cloud-page">
    <div className="cloud-page-heading">
      <h1>工作台</h1>
      {!opened && <button type="button" className="btn" disabled={loading || busy} onClick={() => {
        setError('');
        setPollError('');
        setLoading(true);
        setSelected([]);
        setVersion((current) => current + 1);
      }}>刷新</button>}
    </div>
    {(error || pollError) && <p className="error-banner" role="alert">{error || pollError}</p>}
    {loading && <p role="status">正在读取…</p>}
    {opened?.path ? <section className="cloud-private-document">
      <button type="button" className="btn sm" onClick={() => setOpened(null)}>返回工作台</button>
      <h2>{opened.title}</h2>
      <PrivateReader key={opened.path} path={opened.path} token={token} onExpired={onExpired} />
    </section> : <>
      {listing && !listing.enabled && <p className="empty-box">这台服务器尚未启用云端报告。</p>}
      {listing?.enabled && <form className="cloud-panel cloud-form" onSubmit={launch}>
        <label htmlFor="report-kind">报告类型</label>
        <select id="report-kind" name="kind" disabled={busy}>
          <option value="insight">洞察分析</option>
          <option value="review">综合复盘</option>
        </select>
        <label htmlFor="report-title">主题</label>
        <input id="report-title" name="title" maxLength={100} required disabled={busy} />
        <label htmlFor="report-search">从私有库选择 Markdown 笔记（{selected.length}/{maxSources}）</label>
        <input id="report-search" type="search" value={filter} onChange={(event) => setFilter(event.target.value)}
          placeholder="按文件名或目录筛选" disabled={busy} />
        <div className="cloud-report-sources" role="group" aria-label="报告材料">
          {shown.map(({ path }) => {
            const checked = selected.includes(path);
            return <label key={path}>
              <input type="checkbox" checked={checked} disabled={busy || (!checked && selected.length >= maxSources)}
                onChange={() => setSelected((current) => checked ? current.filter((item) => item !== path) : [...current, path])} />
              <span>{path}</span>
            </label>;
          })}
          {!shown.length && <p className="cloud-muted">没有匹配的笔记。可在「我的」上传 Markdown 文件。</p>}
        </div>
        <label htmlFor="report-api-key">本次使用的 OpenRouter API 密钥</label>
        <input id="report-api-key" name="apiKey" type="password" autoComplete="off" required disabled={busy || pending} />
        <label className="cloud-report-consent">
          <input type="checkbox" name="consent" required disabled={busy || pending} />
          我同意本次将所选材料交给 OpenRouter 生成报告，结果保存在我的私有库。
        </label>
        <button type="submit" className="btn primary" disabled={busy || pending || !selected.length}>
          {busy ? '正在提交…' : pending ? '已有任务在运行' : '生成报告'}
        </button>
      </form>}
      {listing && listing.jobs.length > 0 && <section aria-label="报告任务">
        <h2>报告任务</h2>
        <ul className="cloud-list">
          {listing.jobs.map((job) => <li key={job.id} className="cloud-list-item cloud-private-row">
            <div>
              <h3>{job.title}</h3>
              <p className="cloud-muted">{STATUS[job.status]}{job.error && ` · ${job.error}`}</p>
            </div>
            {job.path && <button type="button" className="btn sm" onClick={() => setOpened(job)}>查看报告</button>}
          </li>)}
        </ul>
      </section>}
    </>}
  </main>;
}

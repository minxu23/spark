import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { getPrivateFiles, getReports, isUnauthorized, messageFor, submitReport, submitTranscription } from './api';
import type { PrivateFile, ReportJob, ReportListing } from './api';
import { PrivateReader } from './CloudMine';
import CloudPrivateFeeds from './CloudPrivateFeeds';

const ACTIVE = new Set(['queued', 'running']);
const STATUS = { queued: '已排队', running: '正在生成', done: '已生成', failed: '失败' };

const MODES = { report: '报告与复盘', meeting: '会议整理', transcribe: '录音转写', subscriptions: '私人订阅' };
type Mode = keyof typeof MODES;
const JOB_KIND = { insight: '洞察分析', review: '综合复盘', meeting: '会议整理', transcribe: '录音转写' };

function clearKey(form: HTMLFormElement) {
  const field = form.elements.namedItem('api_key');
  if (field instanceof HTMLInputElement) field.value = '';
}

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
  const [mode, setMode] = useState<Mode>('report');
  const [transcript, setTranscript] = useState('');
  const isMeeting = mode === 'meeting';
  const pasted = isMeeting ? transcript.trim() : '';
  const maxSources = isMeeting ? 1 : (listing?.max_sources ?? 0);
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
        if (reports.jobs.some((job) => ACTIVE.has(job.status))) {
          timeout = setTimeout(() => void poll(), 2500);
        } else {
          setVersion((current) => current + 1);
        }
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
    if (busy || pending || (!pasted && !selected.length)) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const sources = files.filter((file) => selected.includes(file.path)).map(({ path, sha }) => ({ path, sha }));
    if (sources.length !== selected.length) {
      setError('所选笔记已更新，请重新选择。');
      return;
    }
    const key = String(fields.get('api_key') ?? '').trim();
    clearKey(form);
    setError('');
    setBusy(true);
    try {
      const job = await submitReport(token, {
        kind: isMeeting ? 'meeting' : fields.get('kind') === 'review' ? 'review' : 'insight',
        title: String(fields.get('title') ?? '').trim(),
        api_key: key,
        sources,
        ...(pasted ? { transcript: pasted } : {}),
        consent: fields.get('consent') === 'on',
      });
      setListing((current) => current ? { ...current, jobs: [job, ...current.jobs] } : current);
      setSelected([]);
      setTranscript('');
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  async function transcribe(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || pending || !listing?.audio_max_bytes) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const recording = fields.get('audio');
    const extension = recording instanceof File ? recording.name.toLowerCase().match(/\.[^.]+$/)?.[0] : undefined;
    if (!(recording instanceof File) || !recording.size || recording.size > listing.audio_max_bytes
      || !listing.audio_formats?.includes(extension ?? '')) {
      setError('请选择支持的录音格式，文件大小须在 24 MB 以内。');
      return;
    }
    fields.set('api_key', String(fields.get('api_key') ?? '').trim());
    clearKey(form);
    setBusy(true);
    setError('');
    try {
      const job = await submitTranscription(token, fields);
      setListing((current) => current ? { ...current, jobs: [job, ...current.jobs] } : current);
      form.reset();
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  const shown = files.filter(({ path }) => path.toLowerCase().includes(filter.trim().toLowerCase())).slice(0, 100);

  return <main className="container cloud-page">
    <div className="cloud-page-heading">
      <h1>工作台</h1>
      {!opened && mode !== 'subscriptions' && <button type="button" className="btn" disabled={loading || busy} onClick={() => {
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
      {listing?.audio_formats && <nav className="cloud-workbench-modes" aria-label="工作台功能">
        {(Object.keys(MODES) as Mode[]).map((tab) => <button key={tab} type="button"
          className={`btn ${mode === tab ? 'primary' : ''}`} aria-pressed={mode === tab} disabled={busy}
          onClick={() => {
            setMode(tab);
            setError('');
            setSelected([]);
            setTranscript('');
            setFilter('');
          }}>{MODES[tab]}</button>)}
      </nav>}
      {listing && !listing.enabled && <p className="empty-box">这台服务器尚未启用云端工作台。</p>}
      {mode === 'subscriptions' && <CloudPrivateFeeds token={token} onExpired={onExpired} enabled={Boolean(listing?.enabled)} />}
      {mode === 'transcribe' && listing?.enabled && <form className="cloud-panel cloud-form" onSubmit={transcribe}>
        <label htmlFor="audio-title">标题</label>
        <input id="audio-title" name="title" maxLength={100} required disabled={busy || pending} />
        <label htmlFor="audio-file">录音文件（最多 24 MB）</label>
        <input id="audio-file" name="audio" type="file" accept={listing.audio_formats?.join(',')}
          required disabled={busy || pending} />
        <label htmlFor="audio-key">本次使用的 OpenAI API 密钥</label>
        <input id="audio-key" name="api_key" type="password" autoComplete="off" required disabled={busy || pending} />
        <label className="cloud-report-consent">
          <input type="checkbox" name="consent" value="true" required disabled={busy || pending} />
          我同意将这份录音交给 OpenAI 转写。文字记录保存在我的私有库。
        </label>
        <button type="submit" className="btn primary" disabled={busy || pending}>
          {busy ? '正在上传…' : pending ? '已有任务在运行' : '开始转写'}
        </button>
      </form>}
      {(mode === 'report' || isMeeting) && listing?.enabled && <form key={mode} className="cloud-panel cloud-form" onSubmit={launch}>
        {!isMeeting && <>
          <label htmlFor="report-kind">报告类型</label>
          <select id="report-kind" name="kind" disabled={busy}>
            <option value="insight">洞察分析</option>
            <option value="review">综合复盘</option>
          </select>
        </>}
        <label htmlFor="report-title">{isMeeting ? '会议标题' : '主题'}</label>
        <input id="report-title" name="title" maxLength={100} required disabled={busy} />
        {isMeeting && <>
          <label htmlFor="meeting-transcript">粘贴会议文字记录，或从私有库选一篇</label>
          <textarea id="meeting-transcript" rows={6} maxLength={18000} disabled={busy} value={transcript}
            onChange={(event) => {
              setTranscript(event.target.value);
              if (event.target.value.trim()) setSelected([]);
            }} />
        </>}
        {!pasted && <>
          <label htmlFor="report-search">从私有库选择 Markdown 笔记（{selected.length}/{maxSources}）</label>
          <input id="report-search" type="search" value={filter} onChange={(event) => setFilter(event.target.value)}
            placeholder="按文件名或目录筛选" disabled={busy} />
          <div className="cloud-report-sources" role="group" aria-label={isMeeting ? '会议文字材料' : '报告材料'}>
            {shown.map(({ path }) => {
              const checked = selected.includes(path);
              return <label key={path}>
                <input type={isMeeting ? 'radio' : 'checkbox'} name={isMeeting ? 'meeting-source' : undefined}
                  checked={checked} disabled={busy || (!isMeeting && !checked && selected.length >= maxSources)}
                  onChange={() => setSelected((current) => isMeeting ? [path]
                    : checked ? current.filter((item) => item !== path) : [...current, path])} />
                <span>{path}</span>
              </label>;
            })}
            {!shown.length && <p className="cloud-muted">没有匹配的笔记。可在「我的」上传 Markdown 文件。</p>}
          </div>
        </>}
        <label htmlFor="report-api-key">本次使用的 OpenRouter API 密钥</label>
        <input id="report-api-key" name="api_key" type="password" autoComplete="off" required disabled={busy || pending} />
        <label className="cloud-report-consent">
          <input type="checkbox" name="consent" required disabled={busy || pending} />
          我同意本次将所选材料交给 OpenRouter，结果保存在我的私有库。
        </label>
        <button type="submit" className="btn primary" disabled={busy || pending || (!pasted && !selected.length)}>
          {busy ? '正在提交…' : pending ? '已有任务在运行' : isMeeting ? '生成会议纪要' : '生成报告'}
        </button>
      </form>}
      {mode !== 'subscriptions' && listing && listing.jobs.length > 0 && <section aria-label="生成任务">
        <h2>生成任务</h2>
        <ul className="cloud-list">
          {listing.jobs.map((job) => <li key={job.id} className="cloud-list-item cloud-private-row">
            <div>
              <h3>{job.title}</h3>
              <p className="cloud-muted">{JOB_KIND[job.kind]} · {STATUS[job.status]}{job.error && ` · ${job.error}`}</p>
            </div>
            {job.path && <button type="button" className="btn sm" onClick={() => setOpened(job)}>查看结果</button>}
          </li>)}
        </ul>
      </section>}
    </>}
  </main>;
}

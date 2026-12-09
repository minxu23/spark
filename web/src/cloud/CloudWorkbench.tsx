import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { getPrivateFiles, getReports, isUnauthorized, messageFor, submitReport } from './api';
import type { PrivateFile, ReportJob, ReportListing } from './api';
import { PrivateReader } from './CloudMine';
import CloudPrivateFeeds from './CloudPrivateFeeds';
import CloudTranscriptionQueue from './CloudTranscriptionQueue';
import '../../../static/common/spark-nav.css';

const ACTIVE = new Set(['queued', 'running']);
const STATUS = { queued: '已排队', running: '正在生成', done: '已生成', failed: '失败' };

const MODES = { meeting: '会议整理', podcast: '播客订阅', track: '信息订阅', transcribe: '转写队列', report: '报告与复盘' };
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
  const [opened, setOpened] = useState<{ path: string; title: string } | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [pollError, setPollError] = useState('');
  const [version, setVersion] = useState(0);
  const [mode, setMode] = useState<Mode>('meeting');
  const [transcript, setTranscript] = useState('');
  const [linkText, setLinkText] = useState('');
  const [meetingSource, setMeetingSource] = useState<'notes' | 'links'>('notes');
  const isMeeting = mode === 'meeting';
  const isLinked = isMeeting && meetingSource === 'links';
  const pasted = isMeeting && !isLinked ? transcript.trim() : '';
  const isSubscription = mode === 'podcast' || mode === 'track';
  const hasMaterial = isLinked ? Boolean(linkText.trim()) : Boolean(pasted || selected.length);
  const maxSources = isMeeting ? 1 : (listing?.max_sources ?? 0);
  const pending = Boolean(listing?.jobs.some((job) => job.kind !== 'transcribe' && ACTIVE.has(job.status)));
  function polling(list: ReportListing) {
    return list.jobs.some((job) => ACTIVE.has(job.status)
      && (job.kind !== 'transcribe' || job.status === 'running' || !list.transcription_queue?.paused));
  }
  const hasRunning = listing ? polling(listing) : false;
  const visibleJobs = listing?.jobs.filter((job) => (mode === 'meeting' ? job.kind === 'meeting'
    : job.kind === 'insight' || job.kind === 'review')) ?? [];

  function addJob(job: ReportJob) {
    setListing((current) => current ? { ...current, jobs: [job, ...current.jobs] } : current);
  }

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
    if (!hasRunning && mode !== 'transcribe') return;
    const controller = new AbortController();
    let timeout: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const reports = await getReports(token, controller.signal);
        if (controller.signal.aborted) return;
        setListing(reports);
        setPollError('');
        const running = polling(reports);
        if (hasRunning && !running) setVersion((current) => current + 1);
        if (running || mode === 'transcribe') timeout = setTimeout(() => void poll(), running ? 2500 : 8000);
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
  }, [onExpired, hasRunning, mode, token]);

  async function launch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || pending || !hasMaterial) return;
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
        ...(isLinked ? { link_text: linkText.trim() } : pasted ? { transcript: pasted } : {}),
        consent: fields.get('consent') === 'on',
      });
      addJob(job);
      setSelected([]);
      setTranscript('');
      setLinkText('');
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
      {!opened && !isSubscription && <button type="button" className="btn" disabled={loading || busy} onClick={() => {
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
      <div className="cloud-workbench-layout">
        {listing?.audio_formats && <nav className="cloud-workbench-sidebar" aria-label="工作台功能">
          {(['采集与处理', '思考与整理'] as const).map((group) => <section key={group}>
            <h2>{group}</h2>
            {(Object.keys(MODES) as Mode[]).filter((tab) => (tab === 'report') === (group === '思考与整理'))
              .map((tab) => <button key={tab} type="button" className="btn"
                aria-current={mode === tab ? 'page' : undefined} disabled={busy} onClick={() => {
                  setMode(tab);
                  setError('');
                  setSelected([]);
                  setTranscript('');
                  setLinkText('');
                  setFilter('');
                }}>{MODES[tab]}</button>)}
          </section>)}
        </nav>}
        <div className="cloud-workbench-content">
          {listing && !listing.enabled && <p className="empty-box">这台服务器尚未启用云端工作台。</p>}
          {isSubscription && <CloudPrivateFeeds key={mode} kind={mode} token={token} onExpired={onExpired}
            enabled={Boolean(listing?.enabled)} onOpenNote={(path, title) => setOpened({ path, title })} />}
          {mode === 'transcribe' && listing?.enabled && <CloudTranscriptionQueue listing={listing} token={token}
            onExpired={onExpired} onJob={addJob} onOpenNote={(path, title) => setOpened({ path, title })}
            onRefresh={() => setVersion((current) => current + 1)} onQueueChange={(queue) => {
              setListing((previous) => previous ? { ...previous, transcription_queue: queue } : previous);
            }} />}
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
            {isMeeting && Boolean(listing.max_links) && <div className="ws-nav cloud-source-switch" role="group" aria-label="会议材料来源">
              <button type="button" aria-pressed={isLinked} disabled={busy}
                onClick={() => { setMeetingSource('links'); setSelected([]); setTranscript(''); }}>导入链接</button>
              <button type="button" aria-pressed={!isLinked} disabled={busy}
                onClick={() => { setMeetingSource('notes'); setLinkText(''); }}>文字记录</button>
            </div>}
            {isLinked && <>
              <label htmlFor="meeting-links">会议链接（最多 {listing.max_links} 条）</label>
              <textarea id="meeting-links" rows={5} maxLength={18000} value={linkText} disabled={busy}
                onChange={(event) => setLinkText(event.target.value)}
                placeholder="粘贴含链接的文字。支持 YouTube 视频、播放列表、会议正文页和字幕文件。" />
            </>}
            {isMeeting && !isLinked && <>
              <label htmlFor="meeting-transcript">粘贴会议文字记录，或从私有库选一篇</label>
              <textarea id="meeting-transcript" rows={6} maxLength={18000} disabled={busy} value={transcript}
                onChange={(event) => {
                  setTranscript(event.target.value);
                  if (event.target.value.trim()) setSelected([]);
                }} />
            </>}
            {!pasted && !isLinked && <>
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
            <button type="submit" className="btn primary" disabled={busy || pending || !hasMaterial}>
              {busy ? '正在提交…' : pending ? '已有任务在运行' : isMeeting ? '生成会议纪要' : '生成报告'}
            </button>
          </form>}
          {(mode === 'report' || isMeeting) && visibleJobs.length > 0 && <section aria-label="生成任务">
            <h2>生成任务</h2>
            <ul className="cloud-list">
              {visibleJobs.map((job) => <li key={job.id} className="cloud-list-item cloud-private-row">
                <div>
                  <h3>{job.title}</h3>
                  <p className="cloud-muted">{JOB_KIND[job.kind]} · {STATUS[job.status]}{job.error && ` · ${job.error}`}</p>
                </div>
                {job.path && <button type="button" className="btn sm" onClick={() => {
                  if (job.path) setOpened({ path: job.path, title: job.title });
                }}>查看结果</button>}
              </li>)}
            </ul>
          </section>}
        </div>
      </div>
    </>}
  </main>;
}

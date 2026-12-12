import { useState } from 'react';
import type { FormEvent } from 'react';
import {
  cancelTranscription, isUnauthorized, messageFor, setTranscriptionPaused, submitTranscription,
  submitTranscriptionLink,
} from './api';
import type { ReportJob, ReportListing, TranscriptionQueue } from './api';

interface Props {
  token: string;
  listing: ReportListing;
  onExpired: () => void;
  onJob: (job: ReportJob) => void;
  onQueueChange: (queue: TranscriptionQueue) => void;
  onRefresh: () => void;
  onOpenNote: (path: string, title: string) => void;
}

const STATUS = { queued: '待转写', running: '转写中', done: '已转写', failed: '未完成' };

export default function CloudTranscriptionQueue({
  token, listing, onExpired, onJob, onQueueChange, onRefresh, onOpenNote,
}: Props) {
  const [source, setSource] = useState<'file' | 'link'>('file');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [view, setView] = useState<'all' | 'pending' | 'history'>('all');
  const queue = listing.transcription_queue;
  const jobs = listing.jobs.filter(({ kind }) => kind === 'transcribe');
  const waiting = jobs.filter(({ status }) => status === 'queued').length;
  const running = jobs.some(({ status }) => status === 'running');
  const finished = jobs.filter(({ status }) => status === 'done' || status === 'failed').length;
  const cap = queue?.max_pending ?? 1;
  const available = Math.max(0, cap - waiting - Number(running));
  const maxBytes = listing.audio_max_bytes ?? 24000000;
  const supported = listing.audio_formats ?? [];

  function showError(error: unknown) {
    if (isUnauthorized(error)) onExpired();
    else setError(messageFor(error));
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !available) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const files = fields.getAll('audio').filter((entry): entry is File => entry instanceof File && entry.size > 0);
    if (source === 'file' && (!files.length || files.length > available || files.some((file) => {
      const ext = file.name.toLowerCase().match(/\.[^.]+$/)?.[0] ?? '';
      return file.size > maxBytes || !supported.includes(ext);
    }))) {
      setError(`最多还能排队 ${available} 个文件。请选择支持的音视频格式，每个最多 24 MB。`);
      return;
    }
    const key = String(fields.get('api_key') ?? '').trim();
    const keyInput = form.elements.namedItem('api_key');
    if (keyInput instanceof HTMLInputElement) keyInput.value = '';
    const title = String(fields.get('title') ?? '').trim();
    setBusy(true);
    setError('');
    setNotice('');
    let submitted = 0;
    try {
      if (source === 'link') {
        onJob(await submitTranscriptionLink(token, {
          title, url: String(fields.get('url') ?? '').trim(), api_key: key, consent: true,
        }));
        submitted++;
      } else {
        for (const file of files) {
          const form = new FormData();
          const name = file.name.replace(/\.[^.]+$/, '').replace(/\s+/g, ' ').trim() || '录音';
          form.set('title', (files.length > 1 && title ? `${title} · ${name}` : title || name).slice(0, 100));
          form.set('api_key', key);
          form.set('consent', 'true');
          form.set('audio', file);
          onJob(await submitTranscription(token, form));
          submitted++;
        }
      }
      form.reset();
      setView('all');
    } catch (error) {
      showError(error);
    } finally {
      if (submitted) setNotice(`已加入 ${submitted} 项转写任务。`);
      setBusy(false);
    }
  }

  async function change(queueAction: 'pause' | 'resume' | 'stop', jobId?: string) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      if (jobId) {
        await cancelTranscription(token, jobId);
        onRefresh();
      } else {
        onQueueChange(await setTranscriptionPaused(token, queueAction));
      }
    } catch (error) {
      showError(error);
      onRefresh();
    } finally {
      setBusy(false);
    }
  }

  return <section aria-label="转写队列">
    {error && <p className="error-banner" role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    <div className="cloud-page-heading">
      <h2>转写队列</h2>
      {queue && <div className="cloud-options">
        <button type="button" className="btn" onClick={onRefresh} disabled={busy}>刷新队列</button>
        <button type="button" className="btn primary" disabled={busy} onClick={() =>
          void change(queue.paused ? 'resume' : 'pause')}>{queue.stopped ? '开始转写' : queue.paused ? '续跑' : '暂停'}</button>
        {listing.workbench_tools && !queue.stopped && <button type="button" className="btn" disabled={busy || (!waiting && !running)}
          onClick={() => void change('stop')}>停止这一批</button>}
      </div>}
    </div>
    {queue && <p className="cloud-muted" aria-live="polite">
      {queue.stopped ? (running ? '当前录音完成后停止' : '已停止，待转写项目保留')
        : queue.paused ? (running ? '当前录音完成后暂停' : '已暂停') : (running ? '正在转写' : '队列已开启')}
      {waiting > 0 && ` · 待转写 ${waiting} 项`}
    </p>}
    <div className="ws-nav cloud-source-switch" role="group" aria-label="录音来源">
      <button type="button" aria-pressed={source === 'file'} disabled={busy}
        onClick={() => setSource('file')}>上传录音</button>
      {queue && <button type="button" aria-pressed={source === 'link'} disabled={busy}
        onClick={() => setSource('link')}>录音链接</button>}
    </div>
    <form className="cloud-panel cloud-form" onSubmit={submit} key={source}>
      <label htmlFor="audio-title">{source === 'link' ? '标题' : '标题（可选）'}</label>
      <input id="audio-title" name="title" maxLength={100} required={source === 'link'} disabled={busy} />
      {source === 'link' ? <>
        <label htmlFor="audio-url">音视频文件的 HTTPS 直链</label>
        <input id="audio-url" name="url" type="url" maxLength={2048} required disabled={busy} />
      </> : <>
        <label htmlFor="audio-file">录音文件（每个最多 24 MB）</label>
        <input id="audio-file" name="audio" type="file" accept={supported.join(',')}
          multiple={Boolean(queue)} required disabled={busy} />
      </>}
      <label htmlFor="audio-key">OpenAI API 密钥{listing.settings?.openai.configured ? '（留空使用已保存的密钥）' : ''}</label>
      <input id="audio-key" name="api_key" type="password" autoComplete="off"
        required={!listing.settings?.openai.configured} disabled={busy} />
      <label className="cloud-report-consent">
        <input type="checkbox" name="consent" value="true" required disabled={busy} />
        我同意将这些录音交给 OpenAI 转写。文字记录会保存到我的私有库。
      </label>
      <button type="submit" className="btn primary" disabled={busy || !available}>
        {busy ? '正在提交…' : available ? '加入转写队列' : '转写队列已满'}
      </button>
    </form>
    <div className="cloud-options" role="group" aria-label="转写任务列表">
      <button type="button" className="btn sm" aria-pressed={view === 'all'} onClick={() => setView('all')}>全部</button>
      <button type="button" className="btn sm" aria-pressed={view === 'pending'} onClick={() => setView('pending')}>
        队列（{waiting + Number(running)}）</button>
      <button type="button" className="btn sm" aria-pressed={view === 'history'} onClick={() => setView('history')}>
        转写历史（{finished}）</button>
    </div>
    {jobs.length > 0 && <ul className="cloud-list">
      {jobs.filter(({ status }) => view === 'all' || (status === 'queued' || status === 'running') === (view === 'pending'))
        .map((job) => <li key={job.id} className="cloud-list-item cloud-private-row">
        <div>
          <h3>{job.title}</h3>
          <p className="cloud-muted">{STATUS[job.status]}{job.error && ` · ${job.error}`}</p>
        </div>
        {job.path && <button type="button" className="btn sm" onClick={() => {
          if (job.path) onOpenNote(job.path, job.title);
        }}>查看文字记录</button>}
        {queue && job.status === 'queued' && <button type="button" className="btn sm" disabled={busy}
          aria-label={`移出队列 ${job.title}`} onClick={() => void change('stop', job.id)}>移出队列</button>}
      </li>)}
    </ul>}
  </section>;
}

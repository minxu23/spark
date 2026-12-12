import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { getPrivateFile, getPrivateFiles, getReports, isUnauthorized, messageFor, previewMeeting, submitReport } from './api';
import type { MeetingOutput, MeetingPreview, PrivateFile, ReportJob, ReportListing } from './api';
import CloudMine, { PrivateReader } from './CloudMine';
import CloudFeedWorkspace from './CloudFeedWorkspace';
import CloudReadingWorkspace from './CloudReadingWorkspace';
import CloudPrivateFeeds from './CloudPrivateFeeds';
import CloudWorkbenchSettings from './CloudWorkbenchSettings';
import CloudModelField from './CloudModelField';
import CloudTranscriptionQueue from './CloudTranscriptionQueue';
import '../../../static/common/spark-nav.css';

const ACTIVE = new Set(['queued', 'running']);
const STATUS = { queued: '已排队', running: '正在生成', done: '已生成', failed: '失败' };

const MODES = {
  meeting: '会议整理', podcast: '播客订阅', track: '信息订阅', transcribe: '转写队列',
  insight: '洞察分析', review: '定期复盘', reading: '批注随记', cleanup: '数据清理', settings: '系统设置',
};
// One sentence per sub-page: what it is for and what to do first.
const PURPOSE: Record<keyof typeof MODES, string> = {
  meeting: '把会议链接或文字稿整理成纪要和大会总结。先贴会议链接，或选一份已有的文字记录。',
  podcast: '订阅播客，新单集自动转写并写小结，存进「我的」。先填播客链接和订阅名称。',
  track: '订阅网站或 RSS，新文章自动整理进「我的」。先填网站链接和订阅名称。',
  transcribe: '上传录音，转成文字记录并存进「我的」。先选录音文件，每个最多 24 MB。',
  insight: '选几篇笔记，让模型写一份洞察分析。先在下面勾选材料。',
  review: '按时间或专题回看自己的笔记，生成复盘。先选复盘范围，再勾选材料。',
  reading: '给私有笔记写批注和读后感。先在列表里选一篇笔记。',
  cleanup: '查看占用空间，清理文件和回收区。先看下面的文件列表。',
  settings: '查看工作台状态、设置默认模型、重设密码。',
};
const GROUPS = [
  ['采集与处理', ['meeting', 'podcast', 'track', 'transcribe']],
  ['思考与整理', ['insight', 'review', 'reading']],
  ['系统', ['cleanup', 'settings']],
] as const;
const REVIEW_TYPES = {
  reading: '阅读复盘', topic: '主题来龙去脉', claims: '观点检验', clips: '剪藏复盘', picked: '剪藏综合小结', discuss: '讨论',
};
type Mode = keyof typeof MODES;
const MEETING_OUTPUTS = {
  transcript: '文字记录', summary: '议题小结', speech: '整理稿', overall: '大会总结',
} satisfies Record<MeetingOutput, string>;
const JOB_KIND = { insight: '洞察分析', review: '综合复盘', meeting: '会议整理', transcribe: '录音转写' };

function clearKey(form: HTMLFormElement) {
  const field = form.elements.namedItem('api_key');
  if (field instanceof HTMLInputElement) field.value = '';
}

export default function CloudWorkbench({ token, onExpired, onBack }: {
  token: string; onExpired: () => void; onBack: () => void;
}) {
  const [listing, setListing] = useState<ReportListing | null>(null);
  const [files, setFiles] = useState<PrivateFile[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [filter, setFilter] = useState('');
  const [opened, setOpened] = useState<{ path: string; title: string; parent?: string } | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [pollError, setPollError] = useState('');
  const [version, setVersion] = useState(0);
  const [mode, setMode] = useState<Mode>('meeting');
  const [transcript, setTranscript] = useState('');
  const [linkText, setLinkText] = useState('');
  const [agendaUrl, setAgendaUrl] = useState('');
  const [meeting, setMeeting] = useState<MeetingPreview | null>(null);
  const [meetingTitle, setMeetingTitle] = useState('');
  const [topics, setTopics] = useState<string[]>([]);
  const [track, setTrack] = useState('');
  const [lookingUp, setLookingUp] = useState(false);
  const [outputs, setOutputs] = useState<MeetingOutput[]>(['transcript', 'overall']);
  const [meetingSource, setMeetingSource] = useState<'notes' | 'links'>('links');
  const [reviewType, setReviewType] = useState<keyof typeof REVIEW_TYPES>('reading');
  const [searchText, setSearchText] = useState('');
  const [matches, setMatches] = useState<PrivateFile[] | null>(null);
  const [days, setDays] = useState(30);
  const isReport = mode === 'insight' || mode === 'review';
  const advanced = Boolean(listing?.workbench_tools);
  const modelOptions = listing?.openrouter_models;
  const accountModel = listing?.settings?.openrouter.model;
  const defaultModelLabel = accountModel ? `使用账号默认模型（${accountModel}）` : '使用服务器默认模型';
  const isMeeting = mode === 'meeting';
  const isLinked = isMeeting && meetingSource === 'links';
  const pasted = isMeeting && !isLinked ? transcript.trim() : '';
  const isSubscription = mode === 'podcast' || mode === 'track';
  const detailedMeeting = isMeeting && Boolean(listing?.meeting_preview);
  const requiresModel = !detailedMeeting || outputs.some((type) => type !== 'transcript');
  const maxTopics = listing?.max_links ?? 6;
  const hasMaterial = isLinked
    ? (detailedMeeting ? topics.length > 0 : Boolean(linkText.trim()))
    : Boolean(pasted || selected.length);
  const maxSources = isMeeting ? 1 : (listing?.max_sources ?? 0);
  const pending = Boolean(listing?.jobs.some((job) => job.kind !== 'transcribe' && ACTIVE.has(job.status)));
  function polling(list: ReportListing) {
    return list.jobs.some((job) => ACTIVE.has(job.status)
      && (job.kind !== 'transcribe' || job.status === 'running' || !list.transcription_queue?.paused));
  }
  const hasRunning = listing ? polling(listing) : false;
  const visibleJobs = listing?.jobs.filter((job) => job.kind === mode) ?? [];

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

  function clearMeetingLinks() {
    setLinkText('');
    setAgendaUrl('');
    setMeeting(null);
    setTopics([]);
    setTrack('');
  }

  async function loadMeetingTopics(orderByAgenda: boolean) {
    if (busy || !linkText.trim()) return;
    setError('');
    setBusy(true);
    setLookingUp(true);
    try {
      const next = await previewMeeting(token, linkText.trim(), orderByAgenda ? agendaUrl.trim() : '');
      setMeeting(next);
      setTopics((old) => {
        const retained = next.entries.filter(({ url }) => old.includes(url)).map(({ url }) => url);
        return retained.length ? retained : next.entries.filter((item) => !item.full_session)
          .slice(0, maxTopics).map(({ url }) => url);
      });
      if (!meetingTitle.trim() && next.title) setMeetingTitle(next.title);
      if (orderByAgenda && !next.agenda_matched) setError('官网议程没有匹配到这些议题，已保留来源顺序。');
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
      setLookingUp(false);
    }
  }

  async function searchPrivateNotes() {
    if (busy || !searchText.trim()) return;
    setBusy(true);
    setError('');
    const terms = searchText.toLocaleLowerCase().trim().split(/\s+/u);
    const results: Array<{ file: PrivateFile; score: number }> = [];
    const candidates = [...files].sort((a, b) => b.mtime_ms - a.mtime_ms).slice(0, 60);
    try {
      for (let index = 0; index < candidates.length; index += 4) {
        await Promise.all(candidates.slice(index, index + 4).map(async (file) => {
          const response = await getPrivateFile(token, file.path, AbortSignal.timeout(10000));
          const reader = response.body?.getReader();
          const decoder = new TextDecoder();
          let opening = '';
          if (reader) {
            try {
              while (opening.length < 24000) {
                const { done, value } = await reader.read();
                if (done) break;
                opening += decoder.decode(value, { stream: true });
              }
            } finally {
              await reader.cancel();
            }
          }
          const text = opening.slice(0, 24000).toLocaleLowerCase();
          const name = file.path.toLocaleLowerCase();
          const score = terms.reduce((sum, term) => sum + (name.includes(term) ? 5 : 0) + (text.includes(term) ? 1 : 0), 0);
          if (score) results.push({ file, score });
        }));
      }
      setMatches(results.sort((a, b) => b.score - a.score || b.file.mtime_ms - a.file.mtime_ms).map((item) => item.file));
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  async function launch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || pending || !hasMaterial || (detailedMeeting && !outputs.length)) return;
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
        kind: isMeeting ? 'meeting' : mode === 'review' ? 'review' : 'insight',
        title: String(fields.get('title') ?? '').trim(),
        api_key: key,
        sources,
        ...(isLinked ? (detailedMeeting
          ? { links: meeting?.entries.filter(({ url }) => topics.includes(url)).map(({ url }) => url) }
          : { link_text: linkText.trim() }) : pasted ? { transcript: pasted } : {}),
        ...(detailedMeeting ? { meeting_options: {
          outputs,
          summary_length: String(fields.get('summary-length') ?? 'medium'),
          speech_language: String(fields.get('speech-language') ?? 'original'),
          subtitle: String(fields.get('subtitle') ?? 'auto'),
          ...(modelOptions?.length && requiresModel ? { model: String(fields.get('model') ?? '').trim() } : {}),
        } } : {}),
        ...(isReport && advanced ? { report_options: {
          variant: reviewType,
          focus: String(fields.get('focus') ?? '').trim(),
          depth: String(fields.get('depth') ?? 'brief'),
          model: String(fields.get('model') ?? '').trim(),
          days, months: Number(fields.get('months') ?? 6),
        } } : {}),
        consent: fields.get('consent') === 'on',
      });
      addJob(job);
      setSelected([]);
      setTranscript('');
      if (!detailedMeeting) clearMeetingLinks();
    } catch (error) {
      if (isUnauthorized(error)) onExpired();
      else setError(messageFor(error));
    } finally {
      setBusy(false);
    }
  }

  const cutoff = Date.now() - days * 86400000;
  const shown = (mode === 'insight' && matches ? matches : files).filter(({ path, mtime_ms }) =>
    path.toLowerCase().includes(filter.trim().toLowerCase()) &&
    (!(mode === 'review' && advanced && (reviewType === 'reading' || reviewType === 'clips')) || mtime_ms >= cutoff))
    .slice(0, 100);
  const FeedTool = advanced ? CloudFeedWorkspace : CloudPrivateFeeds;

  return <main className="container cloud-page">
    <div className="cloud-page-heading">
      <h1>工作台</h1>
      <div className="cloud-options">
        <button type="button" className="btn" disabled={busy} onClick={onBack}>返回我的</button>
        {!opened && !isSubscription && <button type="button" className="btn" disabled={loading || busy} onClick={() => {
          setError('');
          setPollError('');
          setLoading(true);
          setSelected([]);
          setVersion((current) => current + 1);
        }}>刷新</button>}
      </div>
    </div>
    {(error || pollError) && <p className="error-banner" role="alert">{error || pollError}</p>}
    {loading && <p role="status">正在读取…</p>}
    {opened?.path ? <section className="cloud-private-document">
      <button type="button" className="btn sm"
        onClick={() => setOpened(opened.parent ? { path: opened.parent, title: '会议导览' } : null)}>
        {opened.parent ? '返回会议导览' : '返回工作台'}
      </button>
      <h2>{opened.title}</h2>
      <PrivateReader key={opened.path} path={opened.path} token={token} onExpired={onExpired}
        onOpenNote={opened.path.endsWith('/会议导览.md') ? (path) =>
          setOpened({ path, title: path.split('/').at(-1)?.replace(/\.md$/u, '') ?? '会议稿件', parent: opened.path })
          : undefined} />
    </section> : <>
      <div className="cloud-workbench-layout">
        {listing?.audio_formats && <nav className="cloud-workbench-sidebar" aria-label="工作台功能">
          {GROUPS.map(([group, tools]) => <section key={group}>
            <h2>{group}</h2>
            {tools.map((tab) => <button key={tab} type="button" className="btn"
                aria-current={mode === tab ? 'page' : undefined} disabled={busy} onClick={() => {
                  setMode(tab);
                  setError('');
                  setSelected([]);
                  setTranscript('');
                  clearMeetingLinks();
                  setFilter('');
                  setMatches(null);
                }}>{MODES[tab]}</button>)}
          </section>)}
        </nav>}
        <div className="cloud-workbench-content">
          <p className="cloud-muted cloud-workbench-purpose">{PURPOSE[mode]}</p>
          {listing && !listing.enabled && <p className="empty-box">这台服务器尚未启用云端工作台。</p>}
          {isSubscription && <FeedTool key={mode} kind={mode} token={token} onExpired={onExpired}
            enabled={Boolean(listing?.enabled)} onOpenNote={(path, title) => setOpened({ path, title })} />}
          {mode === 'transcribe' && listing?.enabled && <CloudTranscriptionQueue listing={listing} token={token}
            onExpired={onExpired} onJob={addJob} onOpenNote={(path, title) => setOpened({ path, title })}
            onRefresh={() => setVersion((current) => current + 1)} onQueueChange={(queue) => {
              setListing((previous) => previous ? { ...previous, transcription_queue: queue } : previous);
            }} />}
          {mode === 'reading' && <CloudReadingWorkspace files={files} token={token} onExpired={onExpired} />}
          {mode === 'cleanup' && <CloudMine key={mode} tool={mode} token={token} onExpired={onExpired} />}
          {mode === 'settings' && <CloudWorkbenchSettings token={token} settings={listing?.settings} models={modelOptions}
            enabled={Boolean(listing?.enabled)} onExpired={onExpired}
            onSaved={(settings) => setListing((current) => current ? { ...current, settings } : current)} />}
          {(isReport || isMeeting) && listing?.enabled && <form key={mode} className="cloud-panel cloud-form" onSubmit={launch}>
            {isReport && <h2>{MODES[mode]}</h2>}
            {mode === 'review' && advanced && <>
              <label htmlFor="review-type">复盘方式</label>
              <select id="review-type" value={reviewType} disabled={busy} onChange={(event) => {
                setReviewType(event.target.value as keyof typeof REVIEW_TYPES);
                setSelected([]);
              }}>
                {Object.entries(REVIEW_TYPES).map(([type, name]) => <option key={type} value={type}>{name}</option>)}
              </select>
              {(reviewType === 'reading' || reviewType === 'clips') && <>
                <label htmlFor="review-days">按最近修改时间筛选材料</label>
                <select id="review-days" value={days} onChange={(event) => {
                  setDays(Number(event.target.value)); setSelected([]);
                }}>
                  <option value={7}>最近 7 天</option><option value={30}>最近 30 天</option>
                  <option value={90}>最近 90 天</option><option value={365}>最近一年</option>
                </select>
              </>}
              {reviewType === 'claims' && <>
                <label htmlFor="review-months">检验多久以前的判断</label>
                <select id="review-months" name="months" defaultValue="6">
                  <option value="3">3 个月</option><option value="6">6 个月</option><option value="12">12 个月</option>
                </select>
                <p className="cloud-muted">请选择带日期的早期判断和后续证据。</p>
              </>}
            </>}
            {mode === 'insight' && advanced && <>
              <label htmlFor="insight-search">按主题查找私有资料</label>
              <input id="insight-search" value={searchText} onChange={(event) => setSearchText(event.target.value)}
                disabled={busy} placeholder="输入关键字，先找材料再勾选" />
              <div className="cloud-options">
                <button type="button" className="btn sm" disabled={busy || !searchText.trim()}
                  onClick={() => void searchPrivateNotes()}>查找资料</button>
                {matches && <button type="button" className="btn sm" disabled={busy} onClick={() => setMatches(null)}>查看全部资料</button>}
              </div>
              <label htmlFor="report-depth">报告深度</label>
              <select id="report-depth" name="depth" defaultValue="brief" disabled={busy}>
                <option value="brief">简报</option><option value="standard">标准</option><option value="deep">深度</option>
              </select>
            </>}
            {isReport && advanced && <>
              <label htmlFor="report-focus">{mode === 'review' && reviewType === 'discuss' ? '想讨论的问题' : '关注点（可选）'}</label>
              <textarea id="report-focus" name="focus" rows={3} maxLength={1500} disabled={busy} />
              <CloudModelField id="report-model" label="OpenRouter 模型" options={modelOptions}
                fallback={defaultModelLabel} disabled={busy || pending} />
            </>}
            <label htmlFor="report-title">{isMeeting ? '会议标题' : '主题'}</label>
            {isMeeting ? <input id="report-title" name="title" maxLength={100} required disabled={busy}
              value={meetingTitle} onChange={(event) => setMeetingTitle(event.target.value)} />
              : <input id="report-title" name="title" maxLength={100} required disabled={busy} />}
            {isMeeting && Boolean(listing.max_links) && <div className="ws-nav cloud-source-switch" role="group" aria-label="会议材料来源">
              <button type="button" aria-pressed={isLinked} disabled={busy}
                onClick={() => { setMeetingSource('links'); setSelected([]); setTranscript(''); }}>导入链接</button>
              <button type="button" aria-pressed={!isLinked} disabled={busy}
                onClick={() => { setMeetingSource('notes'); clearMeetingLinks(); }}>文字记录</button>
            </div>}
            {isLinked && <>
              <label htmlFor="meeting-links">会议链接（最多 {listing.max_links} 条）</label>
              <textarea id="meeting-links" rows={5} maxLength={18000} value={linkText} disabled={busy}
                onChange={(event) => {
                  setLinkText(event.target.value);
                  setMeeting(null);
                  setTopics([]);
                  setTrack('');
                }}
                placeholder="支持 YouTube 视频和播放列表、OCP 录像目录、会议正文页和字幕文件" />
              {detailedMeeting && <>
                <div className="cloud-options">
                  <button type="button" className="btn" disabled={busy || !linkText.trim()}
                    onClick={() => void loadMeetingTopics(false)}>
                    {lookingUp ? '正在读取议题…' : '获取议题列表'}
                  </button>
                  <button type="button" className="btn sm" disabled={busy} onClick={() => {
                    clearMeetingLinks();
                    setMeetingTitle('');
                    setError('');
                  }}>重置</button>
                </div>
                <details className="cloud-meeting-agenda">
                  <summary>官网议程排序</summary>
                  <label htmlFor="meeting-agenda">会议官网议程链接</label>
                  <input id="meeting-agenda" type="url" placeholder="https://" value={agendaUrl} disabled={busy}
                    onChange={(event) => setAgendaUrl(event.target.value)} />
                  <button type="button" className="btn sm" disabled={busy || !agendaUrl.trim() || !linkText.trim()}
                    onClick={() => void loadMeetingTopics(true)}>按议程重新排序</button>
                </details>
                {meeting && <section aria-label="选择议题" className="cloud-meeting-topics">
                  <div className="cloud-options">
                    <h3>选择议题（{topics.length}/{maxTopics}）</h3>
                    {meeting.entries.some((item) => item.track) && <select aria-label="筛选专题" value={track}
                      onChange={(event) => setTrack(event.target.value)}>
                      <option value="">全部专题</option>
                      {[...new Set(meeting.entries.map((item) => item.track).filter(Boolean))]
                        .map((name) => <option key={name}>{name}</option>)}
                    </select>}
                    <button type="button" className="btn sm" disabled={busy} onClick={() =>
                      setTopics(meeting.entries.filter((item) => !item.full_session && (!track || item.track === track))
                        .slice(0, maxTopics).map(({ url }) => url))
                    }>选前 {maxTopics} 个独立议题</button>
                    <button type="button" className="btn sm" disabled={busy || !topics.length}
                      onClick={() => setTopics([])}>取消全选</button>
                  </div>
                  {meeting.missing.length > 0 && <p className="cloud-muted">
                    无法读取第 {meeting.missing.join('、')} 条链接。
                  </p>}
                  {meeting.truncated && <p className="cloud-muted">已展示前 {listing.meeting_preview} 个议题。</p>}
                  {meeting.agenda_matched > 0 && <p className="cloud-muted">按官网议程匹配了 {meeting.agenda_matched} 个议题。</p>}
                  <div className="cloud-report-sources" role="group" aria-label="待处理议题">
                    {meeting.entries.filter((item) => !track || item.track === track).map((item) => {
                      const checked = topics.includes(item.url);
                      const duration = item.duration === null ? '' : `${Math.max(1, Math.round(item.duration / 60))} 分钟`;
                      const details = [item.day, item.time, item.track, item.speaker, duration,
                        item.full_session ? '完整场次录像' : ''].filter(Boolean).join(' · ');
                      return <label key={item.url}>
                        <input type="checkbox" checked={checked} disabled={busy || (!checked && topics.length >= maxTopics)}
                          onChange={() => setTopics((old) => checked ? old.filter((url) => url !== item.url) : [...old, item.url])} />
                        <span>{item.title}{details && <small className="cloud-muted">{details}</small>}</span>
                      </label>;
                    })}
                  </div>
                </section>}
              </>}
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
            {detailedMeeting && <fieldset className="cloud-meeting-outputs" disabled={busy || pending}>
              <legend>生成内容</legend>
              <div className="cloud-options">
                {(Object.keys(MEETING_OUTPUTS) as MeetingOutput[]).map((type) => <label key={type} className="cloud-report-consent">
                  <input type="checkbox" checked={outputs.includes(type)} onChange={() => setOutputs((old) =>
                    old.includes(type) ? old.filter((value) => value !== type) : [...old, type])} />
                  {MEETING_OUTPUTS[type]}
                </label>)}
              </div>
              {isLinked && <>
                <label htmlFor="meeting-subtitle">字幕语言</label>
                <select id="meeting-subtitle" name="subtitle">
                  <option value="auto">自动选择</option>
                  <option value="zh">中文</option>
                  <option value="en">英文</option>
                </select>
              </>}
              {outputs.includes('summary') && <>
                <label htmlFor="summary-length">议题小结篇幅</label>
                <select id="summary-length" name="summary-length" defaultValue="medium">
                  <option value="short">简洁</option>
                  <option value="medium">标准</option>
                  <option value="detailed">详细</option>
                </select>
              </>}
              {outputs.includes('speech') && <>
                <label htmlFor="speech-language">整理稿语言</label>
                <select id="speech-language" name="speech-language">
                  <option value="original">保留原文</option>
                  <option value="zh">中文</option>
                  <option value="bilingual">中英文对照</option>
                  <option value="separate">中英文分开保存</option>
                </select>
              </>}
            </fieldset>}
            {requiresModel && <>
              {detailedMeeting && Boolean(modelOptions?.length) && <CloudModelField id="meeting-model"
                label="OpenRouter 模型" options={modelOptions} fallback={defaultModelLabel} disabled={busy || pending} />}
              <label htmlFor="report-api-key">OpenRouter API 密钥{listing.settings?.openrouter.configured ? '（留空使用已保存的密钥）' : ''}</label>
              <input id="report-api-key" name="api_key" type="password" autoComplete="off"
                required={!listing.settings?.openrouter.configured} disabled={busy || pending} />
              <label className="cloud-report-consent">
                <input type="checkbox" name="consent" required disabled={busy || pending} />
                我同意本次将所选材料交给 OpenRouter，结果保存在我的私有库。
              </label>
            </>}
            <button type="submit" className="btn primary"
              disabled={busy || pending || !hasMaterial || (detailedMeeting && !outputs.length)}>
              {lookingUp ? '正在获取议题…' : busy ? '正在提交…' : pending ? '已有任务在运行'
                : detailedMeeting ? '开始生成' : isMeeting ? '生成会议纪要' : mode === 'review' ? '生成复盘' : '生成报告'}
            </button>
          </form>}
          {(isReport || isMeeting) && visibleJobs.length > 0 && <section aria-label="生成任务">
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

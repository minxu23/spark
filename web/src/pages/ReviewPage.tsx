import { useCallback, useEffect, useRef, useState } from 'react';
import {
  fetchInsightReports,
  fetchReviewList,
  fetchReviewProgress,
  fetchReviewStats,
  fetchTagItems,
  fetchTags,
  startDiscuss,
  startReview,
} from '../api/client';
import type {
  DiscussResult,
  InsightReportRow,
  ReviewItem,
  ReviewStats,
  TagCount,
  TagLinkedItem,
} from '../api/types';
import { Modal } from '../components/Modal';
import { navigate, openDoc, type RouteLocation } from '../router';

export type ReviewTab = 'reports' | 'insights' | 'notes' | 'topics' | 'discuss';

const REVIEW_TABS: { key: ReviewTab; label: string; dotColor: string }[] = [
  { key: 'reports', label: '复盘报告', dotColor: 'var(--c-report)' },
  { key: 'insights', label: '洞察长报告', dotColor: 'var(--c-paper)' },
  { key: 'notes', label: '读后感与批注', dotColor: 'var(--c-note)' },
  { key: 'topics', label: '主题脉络', dotColor: 'var(--c-summit)' },
  { key: 'discuss', label: '笔记库讨论', dotColor: 'var(--c-series)' },
];

const VALID_TABS = new Set<ReviewTab>(REVIEW_TABS.map((t) => t.key));

export function parseReviewTab(pathname: string): ReviewTab {
  const seg = pathname.replace(/^\/review\/?/, '').split('/')[0] as ReviewTab;
  return VALID_TABS.has(seg) ? seg : 'reports';
}

const REVIEW_KIND_LABELS: Record<string, string> = {
  reading: '阅读复盘',
  topic: '主题来龙去脉',
  claims: '观点检验',
  tag: '主题综述',
  clips: '剪藏复盘',
  picked: '综合小结',
  discuss: '笔记库讨论',
};

interface DiscussTurn {
  question: string;
  result?: DiscussResult;
  error?: string;
  stage?: string;
}

interface ReviewPageProps {
  loc: RouteLocation;
}

export function ReviewPage({ loc }: ReviewPageProps) {
  const tab = parseReviewTab(loc.pathname);

  const [reviews, setReviews] = useState<ReviewItem[]>([]);
  const [insights, setInsights] = useState<InsightReportRow[]>([]);
  const [tags, setTags] = useState<TagCount[]>([]);
  const [selectedTag, setSelectedTag] = useState('');
  const [tagFilter, setTagFilter] = useState('');
  const [tagItems, setTagItems] = useState<TagLinkedItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');

  // Quick discuss bar + multi-turn discuss state
  const [quickPrompt, setQuickPrompt] = useState('');
  const [discussInput, setDiscussInput] = useState('');
  const [discussTag, setDiscussTag] = useState('');
  const [turns, setTurns] = useState<DiscussTurn[]>([]);
  const [discussBusy, setDiscussBusy] = useState(false);

  // Create review modal
  const [createOpen, setCreateOpen] = useState(false);
  const [createKind, setCreateKind] = useState<'reading' | 'topic' | 'claims'>('reading');
  const [days, setDays] = useState(30);
  const [topic, setTopic] = useState('');
  const [months, setMonths] = useState(6);
  const [stats, setStats] = useState<ReviewStats | null>(null);
  const [reviewJobId, setReviewJobId] = useState<string | null>(null);
  const [reviewStage, setReviewStage] = useState('');
  const [reviewErr, setReviewErr] = useState('');
  const [createdResult, setCreatedResult] = useState<{ url: string; rel?: string } | null>(null);

  const notesFrameRef = useRef<HTMLIFrameElement | null>(null);

  const loadReports = useCallback(async () => {
    setLoading(true);
    setErr('');
    try {
      const [revList, insRes] = await Promise.all([fetchReviewList(), fetchInsightReports()]);
      setReviews(revList || []);
      setInsights(insRes.reports || []);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '加载复盘列表失败');
    } finally {
      setLoading(false);
    }
  }, []);

  const loadTags = useCallback(async () => {
    setLoading(true);
    setErr('');
    try {
      const res = await fetchTags(2);
      setTags(res.tags || []);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '加载主题标签失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (tab === 'reports' || tab === 'insights') {
      void loadReports();
    } else if (tab === 'topics') {
      void loadTags();
    }
  }, [tab, loadReports, loadTags]);

  useEffect(() => {
    if (!createOpen || createKind !== 'reading') return;
    let alive = true;
    void fetchReviewStats(days)
      .then((s) => {
        if (alive) setStats(s);
      })
      .catch(() => {
        if (alive) setStats(null);
      });
    return () => {
      alive = false;
    };
  }, [createOpen, createKind, days]);

  useEffect(() => {
    if (!reviewJobId) return;
    let alive = true;
    const timer = window.setInterval(async () => {
      try {
        const p = await fetchReviewProgress(reviewJobId);
        if (!alive) return;
        setReviewStage(p.stage || '正在整理…');
        if (p.done) {
          setReviewJobId(null);
          if (p.ok && p.result && typeof p.result === 'object') {
            const res = p.result as { url?: string; rel?: string };
            if (res.url) setCreatedResult({ url: res.url, rel: res.rel });
            void loadReports();
          } else {
            setReviewErr(p.error || '生成复盘失败');
          }
        }
      } catch (e) {
        if (!alive) return;
        setReviewJobId(null);
        setReviewErr(e instanceof Error ? e.message : '查询进度失败');
      }
    }, 1500);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [reviewJobId, loadReports]);

  const handleSelectTag = async (tag: string) => {
    setSelectedTag(tag);
    setErr('');
    try {
      const res = await fetchTagItems(tag);
      setTagItems(res.items || []);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '加载标签条目失败');
    }
  };

  const submitQuestion = async (questionText: string) => {
    const q = questionText.trim();
    if (!q || discussBusy) return;
    if (tab !== 'discuss') navigate('/review/discuss');

    const history = turns
      .filter((t) => t.result?.answer)
      .map((t) => ({ q: t.question, a: t.result!.answer }));

    const idx = turns.length;
    setTurns((prev) => [...prev, { question: q, stage: '正在检索笔记库…' }]);
    setDiscussInput('');
    setQuickPrompt('');
    setDiscussBusy(true);

    try {
      const { job_id } = await startDiscuss(q, history, discussTag.trim() || undefined);
      for (let i = 0; i < 160; i += 1) {
        await new Promise((r) => window.setTimeout(r, 1200));
        const p = await fetchReviewProgress(job_id);
        if (p.done) {
          if (p.ok && p.result) {
            setTurns((prev) =>
              prev.map((t, j) => (j === idx ? { ...t, stage: undefined, result: p.result as DiscussResult } : t)),
            );
          } else {
            setTurns((prev) =>
              prev.map((t, j) => (j === idx ? { ...t, stage: undefined, error: p.error || '回答失败' } : t)),
            );
          }
          break;
        }
        setTurns((prev) =>
          prev.map((t, j) => (j === idx ? { ...t, stage: p.stage || '思考中…' } : t)),
        );
      }
    } catch (error) {
      const msg = error instanceof Error ? error.message : '请求失败';
      setTurns((prev) =>
        prev.map((t, j) => (j === idx ? { ...t, stage: undefined, error: msg } : t)),
      );
    } finally {
      setDiscussBusy(false);
    }
  };

  const handleStartReview = async (e: React.FormEvent) => {
    e.preventDefault();
    if (reviewJobId) return;
    setReviewErr('');
    setCreatedResult(null);
    setReviewStage('正在提交…');
    try {
      const payload =
        createKind === 'reading'
          ? { kind: 'reading' as const, days }
          : createKind === 'topic'
            ? { kind: 'topic' as const, topic: topic.trim(), months }
            : { kind: 'claims' as const, months };
      const res = await startReview(payload);
      setReviewJobId(res.job_id);
    } catch (error) {
      setReviewErr(error instanceof Error ? error.message : '发起复盘失败');
      setReviewStage('');
    }
  };

  const handleNotesFrameLoad = () => {
    const iframe = notesFrameRef.current;
    const doc = iframe?.contentDocument;
    if (!doc) return;
    doc.documentElement.classList.add('in-app');
    if (!doc.getElementById('spark-web-inapp-style')) {
      const style = doc.createElement('style');
      style.id = 'spark-web-inapp-style';
      style.textContent = `
        .in-app .bar, .in-app .home, .in-app .crumbs, .in-app h1 { display: none !important; }
        .in-app main { max-width: 912px !important; padding: 8px 0 64px !important; }
      `;
      doc.head.appendChild(style);
    }
    doc.addEventListener('click', (e) => {
      const a = (e.target as HTMLElement | null)?.closest('a');
      if (!a) return;
      const href = a.getAttribute('href') || '';
      if (href.startsWith('/read/f/') || href.startsWith('/read/r/')) {
        e.preventDefault();
        openDoc({
          url: href,
          title: a.textContent?.trim() || '文档',
          from: '/review/notes',
          fromLabel: '返回读后感与批注',
        });
      }
    });
  };

  const filteredTags = tags.filter((t) =>
    !tagFilter.trim() ? true : t.tag.toLowerCase().includes(tagFilter.trim().toLowerCase()),
  );

  return (
    <main className="container canvas">
      <div className="page-header">
        <div>
          <h1>复盘</h1>
          <div className="page-sub">
            把读过的论文、播客与批注沉淀成长期判断 · 点任意报告进入整页阅读
          </div>
        </div>
        <div className="header-actions">
          <a
            href="/insight/"
            target="_blank"
            rel="noreferrer"
            className="btn"
            title="打开 Notes2Insight 生成跨文档报告或演示"
          >
            新建洞察长报告 ↗
          </a>
          <button
            type="button"
            className="btn primary"
            onClick={() => {
              setReviewErr('');
              setCreatedResult(null);
              setCreateOpen(true);
            }}
          >
            生成复盘
          </button>
        </div>
      </div>

      <div className="strip-row">
        <div className="pill-strip" role="tablist" aria-label="复盘子视图">
          {REVIEW_TABS.map((t) => (
            <button
              key={t.key}
              type="button"
              className={`cat-pill${tab === t.key ? ' active' : ''}`}
              onClick={() => navigate(`/review/${t.key}`)}
            >
              <span className="cat-dot" style={{ background: t.dotColor }} aria-hidden="true" />
              <span>{t.label}</span>
              {t.key === 'reports' && reviews.length > 0 ? (
                <span className="cnt">{reviews.length}</span>
              ) : null}
              {t.key === 'insights' && insights.length > 0 ? (
                <span className="cnt">{insights.length}</span>
              ) : null}
              {t.key === 'topics' && tags.length > 0 ? (
                <span className="cnt">{tags.length}</span>
              ) : null}
            </button>
          ))}
        </div>
      </div>

      {tab !== 'discuss' ? (
        <form
          className="chat-bar"
          onSubmit={(e) => {
            e.preventDefault();
            void submitQuestion(quickPrompt);
          }}
        >
          <span className="chat-badge">笔记库讨论</span>
          <input
            type="text"
            className="chat-quick-input"
            placeholder="向整个笔记库提问，例如「近三个月关于推理成本的观点有哪些变化？」…"
            value={quickPrompt}
            onChange={(e) => setQuickPrompt(e.target.value)}
          />
          <button type="submit" className="btn sm" disabled={!quickPrompt.trim() || discussBusy}>
            提问
          </button>
        </form>
      ) : null}

      {err ? <div className="error-banner">{err}</div> : null}

      {tab === 'reports' ? (
        loading ? (
          <div className="empty-box">正在加载复盘报告…</div>
        ) : (
          <>
            <div className="section-label">
              <span>周期复盘与主题演变</span>
              <span>共 {reviews.length} 份 · 全部存为 Markdown</span>
            </div>

            {reviews.length === 0 ? (
              <div className="empty-box" style={{ marginBottom: 28 }}>
                还没有生成过复盘报告，点击右上角「生成复盘」即可开始。
              </div>
            ) : (
              <div className="grid-2">
                {reviews.map((r) => (
                  <button
                    key={r.url}
                    type="button"
                    className="show-card"
                    onClick={() =>
                      openDoc({
                        url: r.url,
                        title: r.title,
                        show: REVIEW_KIND_LABELS[r.kind] || '复盘报告',
                        from: '/review/reports',
                        fromLabel: '返回复盘',
                      })
                    }
                  >
                    <div className="sc-top">
                      <span
                        className="sc-name"
                        style={{ color: 'var(--c-report)', fontSize: 12.5, fontWeight: 600 }}
                      >
                        <span className="cat-dot" style={{ background: 'var(--c-report)' }} aria-hidden="true" />
                        {REVIEW_KIND_LABELS[r.kind] || '复盘报告'}
                      </span>
                      <span style={{ fontSize: 12, color: 'var(--ink-3)' }}>
                        {new Date(r.mtime * 1000).toLocaleDateString('zh-CN')}
                      </span>
                    </div>
                    <div style={{ fontSize: 16, fontWeight: 650, lineHeight: 1.4, color: 'var(--ink)' }}>
                      {r.title}
                    </div>
                  </button>
                ))}
              </div>
            )}

            {insights.length > 0 ? (
              <>
                <div className="section-label">
                  <span>近期洞察长报告（Notes2Insight）</span>
                  <button
                    type="button"
                    className="mini-pill btn-link"
                    onClick={() => navigate('/review/insights')}
                  >
                    查看全部 {insights.length} 份
                  </button>
                </div>
                <div className="entry-list">
                  {insights.slice(0, 4).map((rep) => (
                    <article key={rep.path} className="entry-card">
                      <div className="e-meta">
                        <span className="cat-dot" style={{ background: 'var(--c-paper)' }} aria-hidden="true" />
                        <span className="e-show">洞察长报告</span>
                        <div className="e-right">
                          {rep.has_deck ? <span className="badge-deck">含幻灯片</span> : null}
                          <span>{new Date(rep.mtime * 1000).toLocaleDateString('zh-CN')}</span>
                        </div>
                      </div>
                      <button
                        type="button"
                        className="e-title-btn"
                        onClick={() =>
                          openDoc({
                            url: rep.url,
                            title: rep.name.replace(/\.md$/i, ''),
                            show: '洞察长报告',
                            from: '/review/reports',
                            fromLabel: '返回复盘',
                          })
                        }
                      >
                        {rep.name.replace(/\.md$/i, '')}
                      </button>
                      {rep.deckUrl ? (
                        <div className="e-foot">
                          <a href={rep.deckUrl} target="_blank" rel="noreferrer" className="mini-pill btn-link">
                            打开交互幻灯片 ↗
                          </a>
                        </div>
                      ) : null}
                    </article>
                  ))}
                </div>
              </>
            ) : null}
          </>
        )
      ) : null}

      {tab === 'insights' ? (
        loading ? (
          <div className="empty-box">正在加载洞察长报告…</div>
        ) : insights.length === 0 ? (
          <div className="empty-box">output/ 目录下暂无洞察长报告。</div>
        ) : (
          <div className="entry-list">
            {insights.map((rep) => (
              <article key={rep.path} className="entry-card">
                <div className="e-meta">
                  <span className="cat-dot" style={{ background: 'var(--c-paper)' }} aria-hidden="true" />
                  <span className="e-show">Notes2Insight</span>
                  <span>· {(rep.size / 1024).toFixed(0)} KB</span>
                  <div className="e-right">
                    {rep.has_deck ? <span className="badge-deck">含幻灯片</span> : null}
                    {rep.has_pptx ? <span className="mini-pill">PPTX</span> : null}
                    <span>{new Date(rep.mtime * 1000).toLocaleDateString('zh-CN')}</span>
                  </div>
                </div>
                <button
                  type="button"
                  className="e-title-btn"
                  onClick={() =>
                    openDoc({
                      url: rep.url,
                      title: rep.name.replace(/\.md$/i, ''),
                      show: '洞察长报告',
                      from: '/review/insights',
                      fromLabel: '返回洞察长报告',
                    })
                  }
                >
                  {rep.name.replace(/\.md$/i, '')}
                </button>
                {rep.deckUrl ? (
                  <div className="e-foot">
                    <a href={rep.deckUrl} target="_blank" rel="noreferrer" className="mini-pill btn-link">
                      打开演示幻灯片 ↗
                    </a>
                  </div>
                ) : null}
              </article>
            ))}
          </div>
        )
      ) : null}

      {tab === 'notes' ? (
        <iframe
          ref={notesFrameRef}
          src="/read/notes"
          title="读后感与批注"
          onLoad={handleNotesFrameLoad}
          style={{
            width: '100%',
            minHeight: '75vh',
            border: 0,
            background: 'var(--paper)',
          }}
        />
      ) : null}

      {tab === 'topics' ? (
        loading ? (
          <div className="empty-box">正在加载主题脉络…</div>
        ) : (
          <>
            <div className="section-label">
              <span>高频主题标签（{filteredTags.length}）</span>
              <input
                type="search"
                className="input filter-input"
                placeholder="筛选主题…"
                value={tagFilter}
                onChange={(e) => setTagFilter(e.target.value)}
              />
            </div>

            <div className="tag-cloud">
              {filteredTags.slice(0, 80).map((t) => (
                <button
                  key={t.tag}
                  type="button"
                  className={`tag-chip${selectedTag === t.tag ? ' active' : ''}`}
                  onClick={() => void handleSelectTag(t.tag)}
                >
                  <span>#{t.tag}</span>
                  <span className="cnt">{t.count}</span>
                </button>
              ))}
            </div>

            {selectedTag ? (
              <>
                <div className="section-label">
                  <span>标签「{selectedTag}」相关内容（{tagItems.length}）</span>
                </div>
                <div className="entry-list">
                  {tagItems.map((it) => (
                    <article key={it.path} className="entry-card">
                      <div className="e-meta">
                        <span className="cat-dot" style={{ background: 'var(--c-summit)' }} aria-hidden="true" />
                        <span className="e-show">{it.source || it.type || '笔记'}</span>
                        <span className="e-right">{it.date}</span>
                      </div>
                      <button
                        type="button"
                        className="e-title-btn"
                        onClick={() =>
                          openDoc({
                            url: it.url,
                            title: it.title,
                            show: it.source || selectedTag,
                            from: '/review/topics',
                            fromLabel: '返回主题脉络',
                          })
                        }
                      >
                        {it.title}
                      </button>
                      {it.summary ? <p className="e-tldr">{it.summary}</p> : null}
                    </article>
                  ))}
                </div>
              </>
            ) : (
              <div className="empty-box">点选上方任意主题标签，查看跨分类关联的笔记与演讲。</div>
            )}
          </>
        )
      ) : null}

      {tab === 'discuss' ? (
        <div className="discuss-panel">
          <form
            className="settings-card"
            onSubmit={(e) => {
              e.preventDefault();
              void submitQuestion(discussInput);
            }}
          >
            <textarea
              className="textarea"
              rows={3}
              placeholder="基于笔记库做跨文档问答与观点梳理…"
              value={discussInput}
              onChange={(e) => setDiscussInput(e.target.value)}
            />
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
              <input
                type="text"
                className="input"
                style={{ maxWidth: 220, height: 32 }}
                placeholder="限定标签（可选）"
                value={discussTag}
                onChange={(e) => setDiscussTag(e.target.value)}
              />
              <button
                type="submit"
                className="btn primary"
                disabled={discussBusy || !discussInput.trim()}
              >
                {discussBusy ? '检索与生成中…' : '发送提问'}
              </button>
            </div>
          </form>

          {turns.map((turn, i) => (
            <div key={i} className="turn-card">
              <div className="turn-q">{turn.question}</div>
              {turn.stage ? <div className="page-sub">{turn.stage}</div> : null}
              {turn.error ? <div className="error-banner" style={{ marginBottom: 0 }}>{turn.error}</div> : null}
              {turn.result ? (
                <>
                  <div className="turn-a">{turn.result.answer}</div>
                  {turn.result.sources && turn.result.sources.length > 0 ? (
                    <div className="e-foot">
                      {turn.result.sources.map((src) => (
                        <button
                          key={src.n}
                          type="button"
                          className="mini-pill btn-link"
                          onClick={() =>
                            openDoc({
                              url: src.url,
                              title: src.title,
                              show: src.source || src.kind,
                              from: '/review/discuss',
                              fromLabel: '返回讨论',
                            })
                          }
                        >
                          [{src.n}] {src.title}
                        </button>
                      ))}
                    </div>
                  ) : null}
                </>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}

      <Modal open={createOpen} title="生成新复盘报告" onClose={() => setCreateOpen(false)}>
        <form onSubmit={(e) => void handleStartReview(e)} style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div className="seg-group" style={{ alignSelf: 'flex-start' }}>
            <button
              type="button"
              className={`seg-btn${createKind === 'reading' ? ' active' : ''}`}
              onClick={() => setCreateKind('reading')}
            >
              阅读复盘
            </button>
            <button
              type="button"
              className={`seg-btn${createKind === 'topic' ? ' active' : ''}`}
              onClick={() => setCreateKind('topic')}
            >
              主题来龙去脉
            </button>
            <button
              type="button"
              className={`seg-btn${createKind === 'claims' ? ' active' : ''}`}
              onClick={() => setCreateKind('claims')}
            >
              观点检验
            </button>
          </div>

          {createKind === 'reading' ? (
            <div>
              <label style={{ display: 'block', fontSize: 13, marginBottom: 6, color: 'var(--ink-2)' }}>
                统计天数（近 {days} 天）
              </label>
              <input
                type="number"
                className="input"
                min={1}
                max={366}
                value={days}
                onChange={(e) => setDays(Math.max(1, Math.min(366, Number(e.target.value) || 7)))}
              />
              {stats ? (
                <div className="page-sub">
                  近 {stats.days} 天已记录阅读 {stats.total} 篇（电脑 {stats.desktop} · 手机 {stats.phone}）
                </div>
              ) : null}
            </div>
          ) : null}

          {createKind === 'topic' ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              <input
                type="text"
                className="input"
                required
                placeholder="输入关注主题，例如：推理成本、端侧模型…"
                value={topic}
                onChange={(e) => setTopic(e.target.value)}
              />
              <input
                type="number"
                className="input"
                min={1}
                max={36}
                value={months}
                onChange={(e) => setMonths(Math.max(1, Number(e.target.value) || 6))}
              />
            </div>
          ) : null}

          {createKind === 'claims' ? (
            <div>
              <label style={{ display: 'block', fontSize: 13, marginBottom: 6, color: 'var(--ink-2)' }}>
                回溯月数
              </label>
              <input
                type="number"
                className="input"
                min={1}
                max={36}
                value={months}
                onChange={(e) => setMonths(Math.max(1, Number(e.target.value) || 6))}
              />
            </div>
          ) : null}

          {reviewStage ? <div className="mini-pill" style={{ alignSelf: 'flex-start' }}>{reviewStage}</div> : null}
          {reviewErr ? <div className="error-banner" style={{ marginBottom: 0 }}>{reviewErr}</div> : null}

          {createdResult ? (
            <div className="banner" style={{ marginBottom: 0 }}>
              <div className="banner-title">复盘已生成</div>
              <button
                type="button"
                className="btn primary sm"
                onClick={() => {
                  setCreateOpen(false);
                  openDoc({
                    url: createdResult.url,
                    title: '新生成的复盘报告',
                    show: '复盘报告',
                    from: '/review/reports',
                    fromLabel: '返回复盘',
                  });
                }}
              >
                打开阅读
              </button>
            </div>
          ) : null}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <button type="button" className="btn" onClick={() => setCreateOpen(false)}>
              关闭
            </button>
            <button type="submit" className="btn primary" disabled={Boolean(reviewJobId)}>
              {reviewJobId ? '生成中…' : '开始生成'}
            </button>
          </div>
        </form>
      </Modal>
    </main>
  );
}

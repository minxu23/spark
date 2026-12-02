import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  addClipLink,
  addPaperLink,
  checkAllSubscriptions,
  fetchClipJob,
  fetchItems,
  inferItemCategory,
  saveJotting,
  toggleFlag,
  uploadPaperPdf,
} from '../api/client';
import type { CategoryKey, LibraryItem, ShowRow } from '../api/types';
import { EntryCard } from '../components/EntryCard';
import { Modal } from '../components/Modal';
import { SubscriptionsModal } from '../components/SubscriptionsModal';
import { TranscribeBanner } from '../components/TranscribeBanner';
import { navigate, openDoc, type RouteLocation } from '../router';

export type LibrarySection =
  | 'starred'
  | 'later'
  | 'note'
  | 'clip'
  | 'paper'
  | 'summit'
  | 'series'
  | 'track';

interface LibraryPageProps {
  loc: RouteLocation;
  shows: ShowRow[];
  showsByRel: Map<string, ShowRow>;
  onRefreshShows: () => void;
}

const SECTION_TABS: { key: LibrarySection; label: string; dotColor?: string }[] = [
  { key: 'starred', label: '★ 星标' },
  { key: 'later', label: '稍后再读' },
  { key: 'note', label: '随手记', dotColor: 'var(--c-note)' },
  { key: 'clip', label: '剪藏', dotColor: 'var(--c-clip)' },
  { key: 'paper', label: '论文', dotColor: 'var(--c-paper)' },
  { key: 'summit', label: '会议', dotColor: 'var(--c-summit)' },
  { key: 'series', label: '播客', dotColor: 'var(--c-series)' },
  { key: 'track', label: '信息', dotColor: 'var(--c-track)' },
];

const VALID_SECTIONS = new Set<LibrarySection>(SECTION_TABS.map((s) => s.key));

export function parseLibrarySection(pathname: string): LibrarySection {
  const seg = pathname.replace(/^\/library\/?/, '').split('/')[0] as LibrarySection;
  return VALID_SECTIONS.has(seg) ? seg : 'series';
}

export function LibraryPage({ loc, shows, showsByRel, onRefreshShows }: LibraryPageProps) {
  const section = parseLibrarySection(loc.pathname);
  const selectedShowRel = loc.params.get('show') || '';
  const selectedShow = useMemo(
    () => (selectedShowRel ? showsByRel.get(selectedShowRel) || null : null),
    [selectedShowRel, showsByRel],
  );

  const [items, setItems] = useState<LibraryItem[]>([]);
  const [unfiled, setUnfiled] = useState<LibraryItem[]>([]);
  const [showHomeUrl, setShowHomeUrl] = useState('');
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');

  const [sortBy, setSortBy] = useState<'clipped' | 'published'>('clipped');
  const [selectedTag, setSelectedTag] = useState('');
  const [showFilter, setShowFilter] = useState('');

  const [subModalKind, setSubModalKind] = useState<'podcast' | 'track' | null>(null);
  const [checkingAll, setCheckingAll] = useState(false);
  const [actionNotice, setActionNotice] = useState('');

  const [jotOpen, setJotOpen] = useState(false);
  const [jotTitle, setJotTitle] = useState('');
  const [jotBody, setJotBody] = useState('');
  const [jotBusy, setJotBusy] = useState(false);
  const [jotErr, setJotErr] = useState('');

  const [captureOpen, setCaptureOpen] = useState<'clip' | 'paper' | null>(null);
  const [captureUrl, setCaptureUrl] = useState('');
  const [captureBusy, setCaptureBusy] = useState(false);
  const [captureMsg, setCaptureMsg] = useState('');
  const [captureErr, setCaptureErr] = useState('');
  const pdfInputRef = useRef<HTMLInputElement | null>(null);

  const seriesShows = useMemo(() => shows.filter((s) => s.kind === 'series'), [shows]);
  const summitShows = useMemo(() => shows.filter((s) => s.kind === 'summit'), [shows]);
  const trackShows = useMemo(() => shows.filter((s) => s.kind === 'track'), [shows]);

  const seriesTotal = useMemo(() => seriesShows.reduce((acc, s) => acc + (s.n || 0), 0), [seriesShows]);
  const summitTotal = useMemo(() => summitShows.reduce((acc, s) => acc + (s.n || 0), 0), [summitShows]);
  const trackTotal = useMemo(() => trackShows.reduce((acc, s) => acc + (s.n || 0), 0), [trackShows]);

  const [counts, setCounts] = useState<Partial<Record<LibrarySection, number>>>({});

  const loadSection = useCallback(async () => {
    setErr('');
    setActionNotice('');
    setSelectedTag('');

    if (selectedShowRel) {
      setLoading(true);
      try {
        const res = await fetchItems(selectedShowRel, sortBy);
        setItems(res.items || []);
        setUnfiled(res.unfiled || []);
        setShowHomeUrl(res.home || '');
      } catch (e) {
        setErr(e instanceof Error ? e.message : '加载节目内容失败');
      } finally {
        setLoading(false);
      }
      return;
    }

    setUnfiled([]);
    setShowHomeUrl('');

    if (section === 'summit' || section === 'track') {
      // Directory view uses shows list directly; latest episodes only needed on series overview
      setItems([]);
      setLoading(false);
      return;
    }

    setLoading(true);
    try {
      if (section === 'series') {
        const res = await fetchItems('latest');
        const seriesItems = (res.items || []).filter(
          (it) => inferItemCategory(it, showsByRel) === 'series',
        );
        setItems(seriesItems);
      } else {
        const placeMap: Record<Exclude<LibrarySection, 'summit' | 'series' | 'track'>, string> = {
          starred: 'starred',
          later: 'later',
          note: '笔记',
          clip: 'clips',
          paper: 'papers',
        };
        const place = placeMap[section];
        const useSort = section === 'clip' || section === 'paper' ? sortBy : undefined;
        const res = await fetchItems(place, useSort);
        const list = res.items || [];
        setItems(list);
        setCounts((prev) => ({ ...prev, [section]: list.length }));
      }
    } catch (e) {
      setErr(e instanceof Error ? e.message : '加载失败');
    } finally {
      setLoading(false);
    }
  }, [section, selectedShowRel, sortBy, showsByRel]);

  useEffect(() => {
    void loadSection();
  }, [loadSection]);

  const sectionCount = (key: LibrarySection): number | undefined => {
    if (key === 'series') return seriesTotal || undefined;
    if (key === 'summit') return summitTotal || undefined;
    if (key === 'track') return trackTotal || undefined;
    return counts[key];
  };

  const tagOptions = useMemo(() => {
    if (section !== 'clip' && section !== 'paper' && !selectedShowRel) return [];
    const map = new Map<string, number>();
    for (const it of items) {
      for (const t of new Set(it.tags || [])) {
        map.set(t, (map.get(t) || 0) + 1);
      }
    }
    return [...map.entries()].sort((a, b) => b[1] - a[1]).slice(0, 18);
  }, [items, section, selectedShowRel]);

  const filteredItems = useMemo(() => {
    if (!selectedTag) return items;
    return items.filter((it) => (it.tags || []).includes(selectedTag));
  }, [items, selectedTag]);

  const currentPath = `${loc.pathname}${loc.search}`;

  const handleFlagToggle = async (item: LibraryItem, key: 'starred' | 'later', nextOn: boolean) => {
    setItems((prev) => {
      const updated = prev.map((r) => (r.id === item.id ? { ...r, [key]: nextOn } : r));
      if ((section === 'starred' && key === 'starred' && !nextOn) ||
          (section === 'later' && key === 'later' && !nextOn)) {
        return updated.filter((r) => r.id !== item.id);
      }
      return updated;
    });

    try {
      await toggleFlag(item.id, key, nextOn);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '更新状态失败');
      void loadSection();
    }
  };

  const handleCheckAll = async (kind: 'podcast' | 'track') => {
    setCheckingAll(true);
    setErr('');
    setActionNotice('');
    try {
      const res = await checkAllSubscriptions(kind);
      setActionNotice(
        `已完成检查：${res.results.length} 个订阅源已探测${res.skipped ? `（跳过 ${res.skipped} 个手动源）` : ''}`,
      );
      onRefreshShows();
      void loadSection();
    } catch (e) {
      setErr(e instanceof Error ? e.message : '检查更新失败');
    } finally {
      setCheckingAll(false);
    }
  };

  const pollClip = async (jobId: string) => {
    for (let i = 0; i < 45; i += 1) {
      await new Promise((r) => window.setTimeout(r, 1500));
      const st = await fetchClipJob(jobId);
      if (st.done) {
        if (st.error) {
          setCaptureErr(st.error);
          setCaptureMsg('');
        } else {
          setCaptureMsg(`已完成：${st.title || '已保存'}`);
          void loadSection();
        }
        return;
      }
    }
  };

  const handleCaptureUrl = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!captureUrl.trim() || captureBusy || !captureOpen) return;
    setCaptureBusy(true);
    setCaptureErr('');
    setCaptureMsg('');
    try {
      const res =
        captureOpen === 'paper'
          ? await addPaperLink(captureUrl.trim(), true)
          : await addClipLink(captureUrl.trim());
      setCaptureUrl('');
      setCaptureMsg('已加入后台抓取队列…');
      if (res.id) await pollClip(res.id);
    } catch (error) {
      setCaptureErr(error instanceof Error ? error.message : '保存失败');
    } finally {
      setCaptureBusy(false);
    }
  };

  const handlePdfUpload = async (file: File) => {
    setCaptureBusy(true);
    setCaptureErr('');
    setCaptureMsg('正在上传 PDF…');
    try {
      const res = await uploadPaperPdf(file, true);
      setCaptureMsg('PDF 已上传，正在解析与整理…');
      if (res.id) await pollClip(res.id);
    } catch (error) {
      setCaptureErr(error instanceof Error ? error.message : '上传 PDF 失败');
      setCaptureMsg('');
    } finally {
      setCaptureBusy(false);
    }
  };

  const handleSaveJotting = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!jotBody.trim() && !jotTitle.trim()) return;
    setJotBusy(true);
    setJotErr('');
    try {
      const res = await saveJotting(jotTitle.trim(), jotBody.trim());
      setJotOpen(false);
      setJotTitle('');
      setJotBody('');
      void loadSection();
      openDoc({
        url: res.url,
        title: jotTitle.trim() || '随手记',
        show: '随手记',
        from: '/library/note',
        fromLabel: '返回随手记',
      });
    } catch (error) {
      setJotErr(error instanceof Error ? error.message : '保存失败');
    } finally {
      setJotBusy(false);
    }
  };

  const activeDirectoryShows = useMemo(() => {
    const base =
      section === 'series'
        ? seriesShows
        : section === 'summit'
          ? summitShows
          : section === 'track'
            ? trackShows
            : [];
    const q = showFilter.trim().toLowerCase();
    if (!q) return base;
    return base.filter((s) => s.name.toLowerCase().includes(q) || s.rel.toLowerCase().includes(q));
  }, [section, seriesShows, summitShows, trackShows, showFilter]);

  const headerInfo = (() => {
    if (selectedShow) {
      return {
        title: selectedShow.name,
        sub: `${selectedShow.count} · 点任意条目进入整页沉浸阅读`,
      };
    }
    switch (section) {
      case 'starred':
        return { title: '星标', sub: '所有文章、单集与随手记中加过星标的收藏' };
      case 'later':
        return { title: '稍后再读', sub: '按加入时刻由新到旧排列，阅读后可随时移出' };
      case 'note':
        return { title: '随手记', sub: '日常记录的短笔记（Spark/笔记/）' };
      case 'clip':
        return { title: '剪藏', sub: '保存的网页文章与双语摘要（支持按标签与时间查看）' };
      case 'paper':
        return { title: '论文', sub: '支持从链接存入或上传本地 PDF，含导读与全文双栏' };
      case 'summit':
        return { title: '会议', sub: `${summitShows.length} 场会议与大会专题 · ${summitTotal} 个议题` };
      case 'series':
        return { title: '播客', sub: `${seriesShows.length} 档订阅节目 · ${seriesTotal} 期已整理 · 点任意一期进入整页阅读` };
      case 'track':
        return { title: '信息', sub: `${trackShows.length} 个关注信息源 · ${trackTotal} 篇文章` };
    }
  })();

  const itemCategory = (it: LibraryItem): CategoryKey => {
    if (selectedShow) {
      if (selectedShow.kind === 'summit') return 'summit';
      if (selectedShow.kind === 'series') return 'series';
      if (selectedShow.kind === 'track') return 'track';
    }
    if (section === 'note' || section === 'clip' || section === 'paper' || section === 'summit' || section === 'series' || section === 'track') {
      return section;
    }
    return inferItemCategory(it, showsByRel);
  };

  return (
    <main className="container canvas">
      <div className="page-header">
        <div>
          {selectedShow ? (
            <button
              type="button"
              className="back-btn"
              style={{ marginBottom: 6 }}
              onClick={() => navigate(`/library/${section}`)}
            >
              ← 返回{SECTION_TABS.find((t) => t.key === section)?.label || '书架'}
            </button>
          ) : null}
          <h1>{headerInfo.title}</h1>
          <div className="page-sub">{headerInfo.sub}</div>
        </div>

        <div className="header-actions">
          {selectedShow && showHomeUrl ? (
            <button
              type="button"
              className="btn"
              onClick={() =>
                openDoc({
                  url: showHomeUrl,
                  title: `${selectedShow.name} 总览`,
                  show: selectedShow.name,
                  from: currentPath,
                  fromLabel: `返回 ${selectedShow.name}`,
                })
              }
            >
              打开总览页
            </button>
          ) : null}

          {!selectedShow && section === 'series' ? (
            <>
              <button type="button" className="btn" onClick={() => setSubModalKind('podcast')}>
                订阅管理
              </button>
              <button
                type="button"
                className="btn primary"
                disabled={checkingAll}
                onClick={() => void handleCheckAll('podcast')}
              >
                {checkingAll ? '正在检查…' : '检查新单集'}
              </button>
            </>
          ) : null}

          {!selectedShow && section === 'track' ? (
            <>
              <button type="button" className="btn" onClick={() => setSubModalKind('track')}>
                订阅管理
              </button>
              <button
                type="button"
                className="btn primary"
                disabled={checkingAll}
                onClick={() => void handleCheckAll('track')}
              >
                {checkingAll ? '正在检查…' : '检查更新'}
              </button>
            </>
          ) : null}

          {!selectedShow && section === 'note' ? (
            <button
              type="button"
              className="btn primary"
              onClick={() => {
                setJotErr('');
                setJotOpen(true);
              }}
            >
              + 新建随手记
            </button>
          ) : null}

          {!selectedShow && (section === 'clip' || section === 'paper') ? (
            <button
              type="button"
              className="btn primary"
              onClick={() => {
                setCaptureErr('');
                setCaptureMsg('');
                setCaptureOpen(section);
              }}
            >
              {section === 'paper' ? '+ 添加论文' : '+ 存入剪藏链接'}
            </button>
          ) : null}
        </div>
      </div>

      <div className="strip-row">
        <div className="pill-strip" role="tablist" aria-label="书架分类">
          {SECTION_TABS.map((tab) => {
            const cnt = sectionCount(tab.key);
            return (
              <button
                key={tab.key}
                type="button"
                className={`cat-pill${section === tab.key ? ' active' : ''}`}
                onClick={() => {
                  setShowFilter('');
                  navigate(`/library/${tab.key}`);
                }}
              >
                {tab.dotColor ? (
                  <span className="cat-dot" style={{ background: tab.dotColor }} aria-hidden="true" />
                ) : null}
                <span>{tab.label}</span>
                {cnt !== undefined ? <span className="cnt">{cnt}</span> : null}
              </button>
            );
          })}
        </div>
      </div>

      {actionNotice ? (
        <div className="banner" style={{ padding: '10px 16px' }}>
          <div className="banner-sub">{actionNotice}</div>
          <button type="button" className="btn sm" onClick={() => setActionNotice('')}>
            知道了
          </button>
        </div>
      ) : null}

      {err ? (
        <div className="error-banner">
          <span>{err}</span>
          <button type="button" className="btn sm" onClick={() => void loadSection()}>
            重试
          </button>
        </div>
      ) : null}

      {(section === 'series' || section === 'summit') && !selectedShow ? (
        <TranscribeBanner onFinished={loadSection} />
      ) : null}

      {/* 目录卡片区：播客 / 会议 / 信息 未进入子文件夹时显示 */}
      {!selectedShow && (section === 'series' || section === 'summit' || section === 'track') ? (
        <>
          <div className="section-label">
            <span>
              {section === 'series' ? '已订阅节目' : section === 'summit' ? '会议专题文件夹' : '已订阅信息源'}
              （{activeDirectoryShows.length}）
            </span>
            {activeDirectoryShows.length > 6 || showFilter ? (
              <input
                type="search"
                className="input filter-input"
                placeholder="过滤名称…"
                value={showFilter}
                onChange={(e) => setShowFilter(e.target.value)}
              />
            ) : null}
          </div>

          {activeDirectoryShows.length === 0 ? (
            <div className="empty-box" style={{ marginBottom: 24 }}>
              {showFilter ? '没有匹配的条目。' : '暂无内容。'}
            </div>
          ) : (
            <div className="grid-3">
              {activeDirectoryShows.map((s) => (
                <button
                  key={s.rel}
                  type="button"
                  className="show-card"
                  onClick={() => navigate(`/library/${section}?show=${encodeURIComponent(s.rel)}`)}
                >
                  <div className="sc-top">
                    <div className="sc-name">
                      <span
                        className="cat-dot"
                        style={{
                          background:
                            s.kind === 'summit'
                              ? 'var(--c-summit)'
                              : s.kind === 'track'
                                ? 'var(--c-track)'
                                : 'var(--c-series)',
                        }}
                        aria-hidden="true"
                      />
                      <span>{s.name}</span>
                    </div>
                    <span className="sc-cnt">{s.count}</span>
                  </div>
                  <div className="sc-meta">
                    {s.eventDates?.text
                      ? s.eventDates.text
                      : `最近更新 · ${new Date(s.latest * 1000).toLocaleDateString('zh-CN')}`}
                  </div>
                </button>
              ))}
            </div>
          )}
        </>
      ) : null}

      {/* 排序与标签过滤条 */}
      {(selectedShow || section === 'clip' || section === 'paper') && !loading ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12, marginBottom: 16 }}>
          {(section === 'clip' || section === 'paper' || selectedShow?.kind === 'track') ? (
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
              <div className="seg-group">
                <button
                  type="button"
                  className={`seg-btn${sortBy === 'clipped' ? ' active' : ''}`}
                  onClick={() => setSortBy('clipped')}
                >
                  按收录时间
                </button>
                <button
                  type="button"
                  className={`seg-btn${sortBy === 'published' ? ' active' : ''}`}
                  onClick={() => setSortBy('published')}
                >
                  按发表时间
                </button>
              </div>
              <span className="page-sub" style={{ marginTop: 0 }}>
                共 {filteredItems.length} 篇
              </span>
            </div>
          ) : null}

          {tagOptions.length > 0 ? (
            <div className="pill-strip">
              <button
                type="button"
                className={`cat-pill${selectedTag === '' ? ' active' : ''}`}
                onClick={() => setSelectedTag('')}
              >
                全部标签 <span className="cnt">{items.length}</span>
              </button>
              {tagOptions.map(([tag, cnt]) => (
                <button
                  key={tag}
                  type="button"
                  className={`cat-pill${selectedTag === tag ? ' active' : ''}`}
                  onClick={() => setSelectedTag(tag === selectedTag ? '' : tag)}
                >
                  {tag} <span className="cnt">{cnt}</span>
                </button>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}

      {/* 文章 / 单集列表区 */}
      {selectedShow || (section !== 'summit' && section !== 'track') ? (
        <>
          {!selectedShow && section === 'series' ? (
            <div className="section-label">
              <span>最近播客单集</span>
              <span>按发布时间倒序</span>
            </div>
          ) : null}

          {loading ? (
            <div className="empty-box">正在加载条目…</div>
          ) : filteredItems.length === 0 ? (
            <div className="empty-box">这一分类下暂时没有内容。</div>
          ) : (
            <div className="entry-list">
              {filteredItems.map((it) => (
                <EntryCard
                  key={it.id}
                  item={it}
                  category={itemCategory(it)}
                  from={currentPath}
                  fromLabel={selectedShow ? `返回 ${selectedShow.name}` : `返回${SECTION_TABS.find((t) => t.key === section)?.label || '书架'}`}
                  showCategoryLabel={section === 'starred' || section === 'later'}
                  onFlagToggle={handleFlagToggle}
                />
              ))}
            </div>
          )}

          {unfiled.length > 0 ? (
            <div style={{ marginTop: 28 }}>
              <div className="section-label">
                <span>未归档散文档（{unfiled.length}）</span>
              </div>
              <div className="entry-list">
                {unfiled.map((it) => (
                  <EntryCard
                    key={it.id}
                    item={it}
                    category={itemCategory(it)}
                    from={currentPath}
                    fromLabel={`返回 ${selectedShow?.name || '书架'}`}
                    onFlagToggle={handleFlagToggle}
                  />
                ))}
              </div>
            </div>
          ) : null}
        </>
      ) : null}

      <SubscriptionsModal
        open={subModalKind !== null}
        kind={subModalKind || 'podcast'}
        onClose={() => setSubModalKind(null)}
        onChanged={() => {
          onRefreshShows();
          void loadSection();
        }}
      />

      <Modal open={jotOpen} title="新建随手记" onClose={() => setJotOpen(false)}>
        <form onSubmit={(e) => void handleSaveJotting(e)} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <input
            type="text"
            className="input"
            placeholder="标题（可留空自动提炼）"
            value={jotTitle}
            onChange={(e) => setJotTitle(e.target.value)}
          />
          <textarea
            className="textarea"
            rows={8}
            required
            placeholder="写下你的随手记…"
            value={jotBody}
            onChange={(e) => setJotBody(e.target.value)}
          />
          {jotErr ? <div className="error-banner" style={{ marginBottom: 0 }}>{jotErr}</div> : null}
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <button type="button" className="btn" onClick={() => setJotOpen(false)}>
              取消
            </button>
            <button type="submit" className="btn primary" disabled={jotBusy}>
              {jotBusy ? '保存中…' : '保存'}
            </button>
          </div>
        </form>
      </Modal>

      <Modal
        open={captureOpen !== null}
        title={captureOpen === 'paper' ? '添加论文' : '存入剪藏链接'}
        onClose={() => setCaptureOpen(null)}
      >
        <form onSubmit={(e) => void handleCaptureUrl(e)} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <input
            type="url"
            className="input"
            placeholder={captureOpen === 'paper' ? 'https://arxiv.org/abs/... 或 PDF 链接' : '粘贴文章网址…'}
            value={captureUrl}
            onChange={(e) => setCaptureUrl(e.target.value)}
          />
          {captureErr ? <div className="error-banner" style={{ marginBottom: 0 }}>{captureErr}</div> : null}
          {captureMsg ? <div className="mini-pill" style={{ alignSelf: 'flex-start' }}>{captureMsg}</div> : null}

          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10 }}>
            {captureOpen === 'paper' ? (
              <>
                <input
                  ref={pdfInputRef}
                  type="file"
                  accept="application/pdf,.pdf"
                  hidden
                  onChange={(e) => {
                    const file = e.target.files?.[0];
                    if (file) void handlePdfUpload(file);
                  }}
                />
                <button
                  type="button"
                  className="btn"
                  disabled={captureBusy}
                  onClick={() => pdfInputRef.current?.click()}
                >
                  选择本地 PDF 文件
                </button>
              </>
            ) : <span />}

            <div style={{ display: 'flex', gap: 8 }}>
              <button type="button" className="btn" onClick={() => setCaptureOpen(null)}>
                关闭
              </button>
              <button type="submit" className="btn primary" disabled={captureBusy || !captureUrl.trim()}>
                {captureBusy ? '处理中…' : '提交'}
              </button>
            </div>
          </div>
        </form>
      </Modal>
    </main>
  );
}

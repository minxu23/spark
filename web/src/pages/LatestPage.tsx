import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  addClipLink,
  addPaperLink,
  fetchClipJob,
  fetchItems,
  inferItemCategory,
  saveJotting,
  toggleFlag,
} from '../api/client';
import { CATEGORIES, type CategoryKey, type LibraryItem, type ShowRow } from '../api/types';
import { EntryCard } from '../components/EntryCard';
import { Modal } from '../components/Modal';
import { openDoc } from '../router';

interface LatestPageProps {
  showsByRel: Map<string, ShowRow>;
}

export function LatestPage({ showsByRel }: LatestPageProps) {
  const [items, setItems] = useState<LibraryItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');
  const [activeCategory, setActiveCategory] = useState<'all' | CategoryKey>('all');
  const [unreadOnly, setUnreadOnly] = useState(false);

  const [jotOpen, setJotOpen] = useState(false);
  const [jotTitle, setJotTitle] = useState('');
  const [jotBody, setJotBody] = useState('');
  const [jotBusy, setJotBusy] = useState(false);
  const [jotErr, setJotErr] = useState('');

  const [linkOpen, setLinkOpen] = useState(false);
  const [linkKind, setLinkKind] = useState<'clip' | 'paper'>('clip');
  const [linkUrl, setLinkUrl] = useState('');
  const [linkBusy, setLinkBusy] = useState(false);
  const [linkMsg, setLinkMsg] = useState('');
  const [linkErr, setLinkErr] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    setErr('');
    try {
      const res = await fetchItems('latest');
      setItems(res.items || []);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '加载失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const categorized = useMemo(
    () =>
      items.map((item) => ({
        item,
        category: inferItemCategory(item, showsByRel),
      })),
    [items, showsByRel],
  );

  const categoryCounts = useMemo(() => {
    const counts: Record<string, number> = { all: categorized.length };
    for (const c of CATEGORIES) counts[c.key] = 0;
    for (const entry of categorized) {
      counts[entry.category] = (counts[entry.category] || 0) + 1;
    }
    return counts;
  }, [categorized]);

  const visible = useMemo(
    () =>
      categorized.filter((entry) => {
        if (activeCategory !== 'all' && entry.category !== activeCategory) return false;
        if (unreadOnly && entry.item.read) return false;
        return true;
      }),
    [categorized, activeCategory, unreadOnly],
  );

  const unreadCount = useMemo(
    () => categorized.filter((entry) => !entry.item.read).length,
    [categorized],
  );

  const handleFlagToggle = async (item: LibraryItem, key: 'starred' | 'later', nextOn: boolean) => {
    setItems((prev) =>
      prev.map((row) => (row.id === item.id ? { ...row, [key]: nextOn } : row)),
    );
    try {
      await toggleFlag(item.id, key, nextOn);
    } catch (e) {
      setItems((prev) =>
        prev.map((row) => (row.id === item.id ? { ...row, [key]: !nextOn } : row)),
      );
      setErr(e instanceof Error ? e.message : '操作失败');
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
      await load();
      openDoc({
        url: res.url,
        title: jotTitle.trim() || '随手记',
        show: '随手记',
        from: '/latest',
        fromLabel: '返回最新',
      });
    } catch (error) {
      setJotErr(error instanceof Error ? error.message : '保存失败');
    } finally {
      setJotBusy(false);
    }
  };

  const handleSaveLink = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!linkUrl.trim() || linkBusy) return;
    setLinkBusy(true);
    setLinkErr('');
    setLinkMsg('');
    try {
      const res =
        linkKind === 'paper'
          ? await addPaperLink(linkUrl.trim(), true)
          : await addClipLink(linkUrl.trim());
      setLinkMsg('已提交后台抓取与整理，正在跟踪进度…');
      setLinkUrl('');
      const pollId = res.id;
      if (pollId) {
        for (let i = 0; i < 40; i += 1) {
          await new Promise((r) => window.setTimeout(r, 1500));
          const st = await fetchClipJob(pollId);
          if (st.done) {
            if (st.error) {
              setLinkErr(st.error);
              setLinkMsg('');
            } else {
              setLinkMsg(`已完成：${st.title || '已加入稍后再读'}`);
              void load();
            }
            break;
          }
        }
      }
    } catch (error) {
      setLinkErr(error instanceof Error ? error.message : '提交失败');
    } finally {
      setLinkBusy(false);
    }
  };

  return (
    <main className="container canvas">
      <div className="page-header">
        <div>
          <h1>最新</h1>
          <div className="page-sub">
            共 {items.length} 条近期更新 · {unreadCount} 条未读 · 点任意标题进入整页沉浸阅读
          </div>
        </div>
        <div className="header-actions">
          <button
            type="button"
            className="btn"
            onClick={() => {
              setLinkErr('');
              setLinkMsg('');
              setLinkOpen(true);
            }}
          >
            存入链接
          </button>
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
        </div>
      </div>

      <div className="strip-row">
        <div className="pill-strip" role="tablist" aria-label="内容分类筛选">
          <button
            type="button"
            className={`cat-pill${activeCategory === 'all' ? ' active' : ''}`}
            onClick={() => setActiveCategory('all')}
          >
            全部 <span className="cnt">{categoryCounts.all || 0}</span>
          </button>
          {CATEGORIES.map((cat) => (
            <button
              key={cat.key}
              type="button"
              className={`cat-pill${activeCategory === cat.key ? ' active' : ''}`}
              onClick={() => setActiveCategory(cat.key)}
            >
              <span className="cat-dot" style={{ background: cat.dotColor }} aria-hidden="true" />
              <span>{cat.label}</span>
              <span className="cnt">{categoryCounts[cat.key] || 0}</span>
            </button>
          ))}
        </div>

        <button
          type="button"
          className={`cat-pill${unreadOnly ? ' active' : ''}`}
          aria-pressed={unreadOnly}
          onClick={() => setUnreadOnly((v) => !v)}
        >
          仅看未读
        </button>
      </div>

      {err ? (
        <div className="error-banner">
          <span>{err}</span>
          <button type="button" className="btn sm" onClick={() => void load()}>
            重试
          </button>
        </div>
      ) : null}

      {loading ? (
        <div className="empty-box">正在从笔记库加载最新更新…</div>
      ) : visible.length === 0 ? (
        <div className="empty-box">当前筛选条件下暂无内容。</div>
      ) : (
        <div className="entry-list">
          {visible.map(({ item, category }) => (
            <EntryCard
              key={item.id}
              item={item}
              category={category}
              from="/latest"
              fromLabel="返回最新"
              showCategoryLabel
              onFlagToggle={handleFlagToggle}
            />
          ))}
        </div>
      )}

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
            placeholder="写下你的想法、摘录或备忘，直接存为 Spark/笔记 Markdown 文件…"
            value={jotBody}
            onChange={(e) => setJotBody(e.target.value)}
          />
          {jotErr ? <div className="error-banner" style={{ marginBottom: 0 }}>{jotErr}</div> : null}
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <button type="button" className="btn" onClick={() => setJotOpen(false)}>
              取消
            </button>
            <button type="submit" className="btn primary" disabled={jotBusy}>
              {jotBusy ? '保存中…' : '存为随手记'}
            </button>
          </div>
        </form>
      </Modal>

      <Modal open={linkOpen} title="存入文章或论文链接" onClose={() => setLinkOpen(false)}>
        <form onSubmit={(e) => void handleSaveLink(e)} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div className="seg-group" style={{ alignSelf: 'flex-start' }}>
            <button
              type="button"
              className={`seg-btn${linkKind === 'clip' ? ' active' : ''}`}
              onClick={() => setLinkKind('clip')}
            >
              文章剪藏
            </button>
            <button
              type="button"
              className={`seg-btn${linkKind === 'paper' ? ' active' : ''}`}
              onClick={() => setLinkKind('paper')}
            >
              论文（arXiv / PDF）
            </button>
          </div>

          <input
            type="url"
            className="input"
            required
            placeholder={linkKind === 'paper' ? 'https://arxiv.org/abs/... 或 PDF 链接' : '网页文章链接，后台自动抓正文并加入稍后再读'}
            value={linkUrl}
            onChange={(e) => setLinkUrl(e.target.value)}
          />

          {linkErr ? <div className="error-banner" style={{ marginBottom: 0 }}>{linkErr}</div> : null}
          {linkMsg ? <div className="mini-pill" style={{ alignSelf: 'flex-start' }}>{linkMsg}</div> : null}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
            <button type="button" className="btn" onClick={() => setLinkOpen(false)}>
              关闭
            </button>
            <button type="submit" className="btn primary" disabled={linkBusy}>
              {linkBusy ? '抓取中…' : '存入并加入稍后再读'}
            </button>
          </div>
        </form>
      </Modal>
    </main>
  );
}

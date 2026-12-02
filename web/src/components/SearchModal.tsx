import { useEffect, useRef, useState } from 'react';
import { inferItemCategory, searchDocs } from '../api/client';
import { CATEGORY_MAP, type LibraryItem, type ShowRow } from '../api/types';
import { openDoc } from '../router';

interface SearchModalProps {
  open: boolean;
  onClose: () => void;
  showsByRel?: Map<string, ShowRow>;
  currentPath: string;
}

export function SearchModal({ open, onClose, showsByRel, currentPath }: SearchModalProps) {
  const [query, setQuery] = useState('');
  const [items, setItems] = useState<LibraryItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    setActiveIdx(0);
    const id = window.setTimeout(() => inputRef.current?.focus(), 20);
    return () => window.clearTimeout(id);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const trimmed = query.trim();
    if (!trimmed) {
      setItems([]);
      setErr('');
      setLoading(false);
      return;
    }
    let alive = true;
    const timer = window.setTimeout(async () => {
      setLoading(true);
      setErr('');
      try {
        const res = await searchDocs(trimmed);
        if (!alive) return;
        setItems(res.items || []);
        setActiveIdx(0);
      } catch (e) {
        if (!alive) return;
        setErr(e instanceof Error ? e.message : '搜索失败');
      } finally {
        if (alive) setLoading(false);
      }
    }, 220);

    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [open, query]);

  if (!open) return null;

  const pick = (item: LibraryItem) => {
    const file = item.files?.[0];
    if (!file) return;
    onClose();
    openDoc({
      url: file.url,
      title: item.title,
      show: item.show,
      id: item.id,
      starred: item.starred,
      later: item.later,
      files: item.files,
      from: currentPath,
      fromLabel: '返回',
    });
  };

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-label="搜索全文"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="modal-panel" style={{ maxWidth: 640 }}>
        <div className="modal-head">
          <div className="modal-title">搜索笔记库</div>
          <button type="button" className="btn sm" onClick={onClose}>
            Esc
          </button>
        </div>

        <div className="modal-body">
          <input
            ref={inputRef}
            type="search"
            className="input"
            placeholder="输入标题、关键词、多词用空格隔开…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                onClose();
              } else if (e.key === 'ArrowDown') {
                e.preventDefault();
                setActiveIdx((i) => Math.min(i + 1, Math.max(0, items.length - 1)));
              } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                setActiveIdx((i) => Math.max(i - 1, 0));
              } else if (e.key === 'Enter' && items[activeIdx]) {
                e.preventDefault();
                pick(items[activeIdx]);
              }
            }}
          />

          {err ? <div className="error-banner">{err}</div> : null}
          {loading ? <div className="page-sub">正在检索…</div> : null}

          {!loading && query.trim() && items.length === 0 && !err ? (
            <div className="page-sub">没有找到包含「{query.trim()}」的文档。</div>
          ) : null}

          {items.length > 0 ? (
            <div className="search-results">
              {items.map((it, idx) => {
                const cat = inferItemCategory(it, showsByRel);
                const meta = CATEGORY_MAP[cat];
                return (
                  <button
                    key={`${it.id}-${idx}`}
                    type="button"
                    className={`search-hit${idx === activeIdx ? ' active' : ''}`}
                    onMouseEnter={() => setActiveIdx(idx)}
                    onClick={() => pick(it)}
                  >
                    <div className="e-meta" style={{ marginBottom: 4 }}>
                      <span className="cat-dot" style={{ background: meta.dotColor }} aria-hidden="true" />
                      <span className="e-show">{it.show || meta.label}</span>
                      <span className="e-right">{it.date}</span>
                    </div>
                    <div style={{ fontWeight: 620, fontSize: 14.5, marginBottom: it.snippet ? 4 : 0 }}>
                      {it.title}
                    </div>
                    {it.snippet ? (
                      <div style={{ fontSize: 12.5, color: 'var(--ink-2)', lineHeight: 1.55 }}>
                        {it.snippet}
                      </div>
                    ) : null}
                  </button>
                );
              })}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}

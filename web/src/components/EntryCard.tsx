import { useState } from 'react';
import { CATEGORY_MAP, type CategoryKey, type LibraryItem } from '../api/types';
import { openDoc } from '../router';

interface EntryCardProps {
  item: LibraryItem;
  category: CategoryKey;
  from: string;
  fromLabel: string;
  onFlagToggle?: (item: LibraryItem, key: 'starred' | 'later', nextOn: boolean) => Promise<void>;
  showCategoryLabel?: boolean;
}

export function EntryCard({
  item,
  category,
  from,
  fromLabel,
  onFlagToggle,
  showCategoryLabel = false,
}: EntryCardProps) {
  const [busyKey, setBusyKey] = useState<'starred' | 'later' | null>(null);
  const catMeta = CATEGORY_MAP[category];
  const primaryFile = item.files?.[0];
  const extraFiles = item.files?.slice(1) || [];

  const handleOpen = (fileUrl?: string) => {
    const targetUrl = fileUrl || primaryFile?.url;
    if (!targetUrl) return;
    openDoc({
      url: targetUrl,
      title: item.title,
      show: item.show || catMeta.label,
      id: item.id,
      starred: item.starred,
      later: item.later,
      files: item.files,
      from,
      fromLabel,
    });
  };

  const handleToggle = async (key: 'starred' | 'later') => {
    if (!onFlagToggle || busyKey) return;
    setBusyKey(key);
    try {
      await onFlagToggle(item, key, key === 'starred' ? !item.starred : !item.later);
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <article className={`entry-card${!item.read ? ' unread' : ''}`}>
      <div className="e-meta">
        <span className="cat-dot" style={{ background: catMeta.dotColor }} aria-hidden="true" />
        <span className="e-show">{item.show || catMeta.label}</span>
        {showCategoryLabel && item.show && item.show !== catMeta.label ? (
          <span>· {catMeta.label}</span>
        ) : null}
        {primaryFile && item.files.length > 1 ? (
          <span>· {primaryFile.label}</span>
        ) : null}
        {!item.read ? <span className="mini-pill">未读</span> : null}
        {item.stub ? <span className="mini-pill">待补全文</span> : null}
        <div className="e-right">
          {item.date ? <span>{item.date}</span> : null}
        </div>
      </div>

      <button type="button" className="e-title-btn" onClick={() => handleOpen()}>
        {item.title}
      </button>

      {item.snippet ? <p className="e-tldr">{item.snippet}</p> : null}

      <div className="e-foot">
        <button
          type="button"
          className={`flag-btn${item.starred ? ' active' : ''}`}
          disabled={busyKey !== null}
          aria-pressed={item.starred}
          onClick={() => void handleToggle('starred')}
        >
          {item.starred ? '★ 星标' : '☆ 星标'}
        </button>

        <button
          type="button"
          className={`flag-btn${item.later ? ' active' : ''}`}
          disabled={busyKey !== null}
          aria-pressed={item.later}
          onClick={() => void handleToggle('later')}
        >
          稍后再读
        </button>

        {extraFiles.map((f) => (
          <button
            key={f.url}
            type="button"
            className="mini-pill btn-link"
            onClick={() => handleOpen(f.url)}
          >
            {f.label}
          </button>
        ))}

        {(item.tags || []).slice(0, 4).map((tag) => (
          <span key={tag} className="mini-pill">
            #{tag}
          </span>
        ))}
      </div>
    </article>
  );
}

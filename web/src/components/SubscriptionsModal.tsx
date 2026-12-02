import { useEffect, useState } from 'react';
import {
  addSubscription,
  checkSubscription,
  deleteSubscription,
  fetchSubscriptions,
} from '../api/client';
import type { SubscriptionRow } from '../api/types';
import { Modal } from './Modal';

interface SubscriptionsModalProps {
  open: boolean;
  kind: 'podcast' | 'track';
  onClose: () => void;
  onChanged?: () => void;
}

export function SubscriptionsModal({ open, kind, onClose, onChanged }: SubscriptionsModalProps) {
  const [rows, setRows] = useState<SubscriptionRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [url, setUrl] = useState('');
  const [name, setName] = useState('');
  const [category, setCategory] = useState(kind === 'podcast' ? 'Podcast' : '');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');

  const title = kind === 'podcast' ? '播客订阅管理' : '信息源订阅管理';

  const load = async () => {
    setLoading(true);
    setErr('');
    try {
      const list = await fetchSubscriptions(kind);
      setRows(list || []);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '读取订阅失败');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (!open) return;
    setCategory(kind === 'podcast' ? 'Podcast' : '');
    setMsg('');
    setErr('');
    void load();
  }, [open, kind]);

  const handleAdd = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!url.trim() || adding) return;
    setAdding(true);
    setErr('');
    setMsg('');
    try {
      await addSubscription({
        kind,
        url: url.trim(),
        name: name.trim() || undefined,
        category: category.trim() || undefined,
      });
      setUrl('');
      setName('');
      setMsg('已添加订阅');
      await load();
      onChanged?.();
    } catch (error) {
      setErr(error instanceof Error ? error.message : '添加失败');
    } finally {
      setAdding(false);
    }
  };

  const handleCheck = async (sub: SubscriptionRow) => {
    setBusyId(sub.id);
    setErr('');
    setMsg('');
    try {
      const res = await checkSubscription(sub.id);
      const count = typeof res.new_count === 'number' ? res.new_count : null;
      setMsg(count !== null ? `「${sub.name}」检查完成，发现 ${count} 条新内容` : `「${sub.name}」检查完成`);
      await load();
    } catch (error) {
      setErr(error instanceof Error ? error.message : '检查失败');
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (sub: SubscriptionRow) => {
    if (!window.confirm(`确定移除订阅「${sub.name}」？（已保存的笔记文件不会删除）`)) return;
    setBusyId(sub.id);
    setErr('');
    setMsg('');
    try {
      await deleteSubscription(sub.id);
      setMsg(`已移除「${sub.name}」`);
      await load();
      onChanged?.();
    } catch (error) {
      setErr(error instanceof Error ? error.message : '删除失败');
    } finally {
      setBusyId(null);
    }
  };

  return (
    <Modal open={open} title={title} onClose={onClose} maxWidth={640}>
      <form onSubmit={(e) => void handleAdd(e)} style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <input
          type="url"
          className="input"
          required
          placeholder={kind === 'podcast' ? 'Substack 播客、YouTube 节目频道或 RSS 链接' : 'RSS / Atom / 博客 / YouTube 频道链接'}
          value={url}
          onChange={(e) => setUrl(e.target.value)}
        />
        <div style={{ display: 'flex', gap: 8 }}>
          <input
            type="text"
            className="input"
            placeholder="自定义名称（可留空自动识别）"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
          <input
            type="text"
            className="input"
            style={{ maxWidth: 150 }}
            placeholder="分组标签"
            value={category}
            onChange={(e) => setCategory(e.target.value)}
          />
          <button type="submit" className="btn primary" disabled={adding}>
            {adding ? '探测中…' : '添加订阅'}
          </button>
        </div>
      </form>

      {err ? <div className="error-banner" style={{ marginBottom: 0 }}>{err}</div> : null}
      {msg ? <div className="mini-pill" style={{ alignSelf: 'flex-start' }}>{msg}</div> : null}

      {loading ? (
        <div className="page-sub">正在读取订阅列表…</div>
      ) : rows.length === 0 ? (
        <div className="page-sub">暂无订阅。</div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxHeight: 380, overflowY: 'auto' }}>
          {rows.map((sub) => (
            <div
              key={sub.id}
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
                padding: '10px 12px',
                borderRadius: 10,
                border: '1px solid var(--line)',
                background: 'var(--surface)',
              }}
            >
              <div style={{ minWidth: 0, flex: 1 }}>
                <div style={{ fontWeight: 600, fontSize: 13.5, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {sub.name}
                  {sub.category ? (
                    <span className="mini-pill" style={{ marginLeft: 8 }}>{sub.category}</span>
                  ) : null}
                </div>
                <div style={{ fontSize: 12, color: 'var(--ink-3)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {sub.url}
                </div>
              </div>
              <div style={{ display: 'flex', gap: 6, flexShrink: 0 }}>
                <button
                  type="button"
                  className="btn sm"
                  disabled={busyId !== null}
                  onClick={() => void handleCheck(sub)}
                >
                  {busyId === sub.id ? '处理中…' : '检查'}
                </button>
                <button
                  type="button"
                  className="btn sm danger"
                  disabled={busyId !== null}
                  onClick={() => void handleDelete(sub)}
                >
                  移除
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </Modal>
  );
}

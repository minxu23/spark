import { useEffect, useState } from 'react';
import {
  fetchTranscribeQueue,
  fetchTranscribeStatus,
  startTranscribeQueue,
  stopTranscribeQueue,
} from '../api/client';
import type { TranscribeJobStatus, TranscribeQueueInfo } from '../api/types';

interface TranscribeBannerProps {
  onFinished?: () => void;
}

export function TranscribeBanner({ onFinished }: TranscribeBannerProps) {
  const [queue, setQueue] = useState<TranscribeQueueInfo | null>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [status, setStatus] = useState<TranscribeJobStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  const loadQueue = async () => {
    try {
      const info = await fetchTranscribeQueue();
      setQueue(info);
      if (info.job_id) setJobId(info.job_id);
    } catch {
      // Quietly ignore when backend is unreachable; page shows main offline state
    }
  };

  useEffect(() => {
    void loadQueue();
  }, []);

  useEffect(() => {
    if (!jobId) return;
    let alive = true;
    const poll = async () => {
      try {
        const s = await fetchTranscribeStatus(jobId);
        if (!alive) return;
        setStatus(s);
        if (s.done) {
          setJobId(null);
          void loadQueue();
          onFinished?.();
        }
      } catch {
        if (alive) setJobId(null);
      }
    };
    void poll();
    const timer = window.setInterval(poll, 1600);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [jobId, onFinished]);

  const handleStart = async () => {
    setBusy(true);
    setErr('');
    try {
      const res = await startTranscribeQueue();
      setJobId(res.job_id);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '启动转写失败');
    } finally {
      setBusy(false);
    }
  };

  const handleStop = async () => {
    if (!jobId) return;
    try {
      await stopTranscribeQueue(jobId);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '停止转写失败');
    }
  };

  if (!queue || (queue.count === 0 && !jobId)) {
    return null;
  }

  return (
    <div className="banner">
      <div>
        <div className="banner-title">
          {jobId
            ? `正在转写：${status?.stage || status?.current || '准备中…'}`
            : queue.text || `${queue.count} 条音视频等待转写`}
        </div>
        <div className="banner-sub">
          {err ? (
            <span style={{ color: 'var(--danger)' }}>{err}</span>
          ) : jobId && status?.total ? (
            `进度：${status.current || ''}（共 ${status.total} 条）`
          ) : (
            `点击开始后将按队列完成转写与双语整理稿生成${queue.auto ? '（已开启自动转写）' : ''}`
          )}
        </div>
      </div>

      {jobId ? (
        <button type="button" className="btn danger" onClick={() => void handleStop()}>
          停止转写
        </button>
      ) : (
        <button type="button" className="btn" disabled={busy} onClick={() => void handleStart()}>
          {busy ? '启动中…' : '开始转写'}
        </button>
      )}
    </div>
  );
}

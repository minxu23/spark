import type {
  ActivityStatus,
  CategoryKey,
  InsightReportRow,
  LibraryItem,
  ReviewItem,
  ReviewProgress,
  ReviewStats,
  SettingsDescribe,
  ShowItemsResponse,
  ShowRow,
  SubscriptionRow,
  SyncStatus,
  TagCount,
  TagLinkedItem,
  TranscribeJobStatus,
  TranscribeQueueInfo,
} from './types';

export class ApiError extends Error {
  status: number;
  offline: boolean;

  constructor(message: string, status = 0, offline = false) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.offline = offline;
  }
}

export function encodeVaultPath(rel: string): string {
  return rel
    .replace(/^\/+/, '')
    .split('/')
    .map((seg) => encodeURIComponent(seg))
    .join('/');
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(url, init);
  } catch {
    throw new ApiError('无法连接到 Spark Web 服务，请确认服务仍在运行', 0, true);
  }

  let data: Record<string, unknown> | null = null;
  try {
    data = (await res.json()) as Record<string, unknown>;
  } catch {
    data = null;
  }

  if (res.status === 502) {
    const msg = (data?.error as string) || '无法连接到 Spark 后端服务（:8760），请确认 python3 spark.py 已启动';
    throw new ApiError(msg, 502, true);
  }

  if (!res.ok) {
    const msg = (data?.error as string) || `请求失败（HTTP ${res.status}）`;
    throw new ApiError(msg, res.status, false);
  }

  return (data as unknown as T);
}

function postJson<T>(url: string, body: unknown): Promise<T> {
  return requestJson<T>(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}

export function inferItemCategory(
  item: Pick<LibraryItem, 'id' | 'show'>,
  showsByRel?: Map<string, ShowRow>,
): CategoryKey {
  const id = item.id || '';
  if (id.startsWith('笔记/') || item.show === '随手记') return 'note';
  if (id.startsWith('剪藏/') || item.show === '剪藏') return 'clip';
  if (id.startsWith('论文/') || item.show === '论文') return 'paper';
  if (item.show === '报告' || id.startsWith('复盘/') || id.startsWith('../output/')) return 'report';
  if (id.startsWith('信息跟进/')) return 'track';

  if (showsByRel) {
    for (const [rel, show] of showsByRel.entries()) {
      if (id.startsWith(`${rel}/`) || item.show === show.name) {
        if (show.kind === 'summit') return 'summit';
        if (show.kind === 'series') return 'series';
        if (show.kind === 'track') return 'track';
      }
    }
  }

  return 'note';
}

export function fetchActivity(): Promise<ActivityStatus> {
  return requestJson<ActivityStatus>('/api/activity');
}

export function fetchLibrary(): Promise<{ shows: ShowRow[] }> {
  return requestJson<{ shows: ShowRow[] }>('/read/api/library');
}

export function fetchItems(place: string, sort?: string): Promise<ShowItemsResponse> {
  const q = new URLSearchParams({ place });
  if (sort) q.set('sort', sort);
  return requestJson<ShowItemsResponse>(`/read/api/items?${q.toString()}`);
}

export function searchDocs(query: string): Promise<{ items: LibraryItem[] }> {
  const q = new URLSearchParams({ q: query });
  return requestJson<{ items: LibraryItem[] }>(`/read/api/search?${q.toString()}`);
}

export function toggleFlag(
  path: string,
  key: 'starred' | 'later' | 'pinned',
  on: boolean,
): Promise<{ ok: boolean; path?: string; starred?: boolean; later?: boolean; laterAt?: string }> {
  return postJson('/read/api/flag', { path, key, on });
}

export function saveJotting(
  title: string,
  body: string,
): Promise<{ ok: boolean; path: string; url: string; base: string }> {
  return postJson('/read/api/jottings/save', { title, body });
}

export function addClipLink(url: string, note = ''): Promise<{ id: string; status?: string }> {
  return postJson('/read/api/clips', { url, note, later: true });
}

export function addPaperLink(url: string, later = true): Promise<{ id: string; status?: string }> {
  return postJson('/read/api/papers', { url, later });
}

export function uploadPaperPdf(file: File, later = true): Promise<{ id: string; status?: string }> {
  const form = new FormData();
  form.append('file', file);
  if (later) form.append('later', 'true');
  return requestJson('/read/api/papers/upload', { method: 'POST', body: form });
}

export function fetchClipJob(jobId: string): Promise<{
  id: string;
  done?: boolean;
  ok?: boolean;
  status?: string;
  error?: string;
  title?: string;
}> {
  return requestJson(`/read/api/clips/${encodeURIComponent(jobId)}`);
}

export function fetchTags(min = 2): Promise<{ tags: TagCount[]; total: number }> {
  return requestJson(`/read/api/tags?min=${encodeURIComponent(String(min))}`);
}

export async function fetchTagItems(tag: string): Promise<{ tag: string; items: TagLinkedItem[] }> {
  const raw = await requestJson<{ tag: string; items: Omit<TagLinkedItem, 'url'>[] }>(
    `/read/api/tags/items?tag=${encodeURIComponent(tag)}`,
  );
  return {
    tag: raw.tag,
    items: (raw.items || []).map((it) => ({
      ...it,
      url: `/read/f/${encodeVaultPath(it.path)}`,
    })),
  };
}

export function fetchSubscriptions(kind: 'podcast' | 'track'): Promise<SubscriptionRow[]> {
  return requestJson<SubscriptionRow[]>(`/summit/api/subscriptions?kind=${encodeURIComponent(kind)}`);
}

export function addSubscription(payload: {
  kind: 'podcast' | 'track';
  url: string;
  name?: string;
  category?: string;
}): Promise<SubscriptionRow> {
  return postJson<SubscriptionRow>('/summit/api/subscriptions', payload);
}

export function deleteSubscription(id: string): Promise<{ ok: boolean }> {
  return requestJson<{ ok: boolean }>(`/summit/api/subscriptions/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
}

export function checkSubscription(id: string): Promise<Record<string, unknown>> {
  return postJson(`/summit/api/subscriptions/${encodeURIComponent(id)}/check`, {});
}

export function checkAllSubscriptions(kind: 'podcast' | 'track'): Promise<{
  results: unknown[];
  skipped: number;
}> {
  return postJson('/summit/api/subscriptions/check_all', { kind });
}

export function fetchTranscribeQueue(): Promise<TranscribeQueueInfo> {
  return requestJson<TranscribeQueueInfo>('/summit/api/transcribe_queue');
}

export function startTranscribeQueue(): Promise<{ job_id: string }> {
  return postJson('/summit/api/transcribe_queue/start', {});
}

export function fetchTranscribeStatus(jobId: string): Promise<TranscribeJobStatus> {
  return requestJson<TranscribeJobStatus>(`/summit/api/transcribe_queue/status/${encodeURIComponent(jobId)}`);
}

export function stopTranscribeQueue(jobId: string): Promise<{ ok: boolean }> {
  return postJson(`/summit/api/transcribe_queue/stop/${encodeURIComponent(jobId)}`, {});
}

export function fetchReviewList(): Promise<ReviewItem[]> {
  return requestJson<ReviewItem[]>('/review/api/list');
}

export function fetchReviewStats(days: number): Promise<ReviewStats> {
  return requestJson<ReviewStats>(`/review/api/stats?days=${encodeURIComponent(String(days))}`);
}

export function startReview(payload: {
  kind: 'reading' | 'topic' | 'claims';
  days?: number;
  topic?: string;
  months?: number;
}): Promise<{ job_id: string }> {
  return postJson<{ job_id: string }>('/review/api/run', payload);
}

export function fetchReviewProgress(jobId: string): Promise<ReviewProgress> {
  return requestJson<ReviewProgress>(`/review/api/progress/${encodeURIComponent(jobId)}`);
}

export function startDiscuss(
  question: string,
  history: { q: string; a: string }[],
  tag?: string,
): Promise<{ job_id: string }> {
  return postJson<{ job_id: string }>('/review/api/discuss', {
    question,
    history,
    tag: tag || undefined,
  });
}

export async function fetchInsightReports(): Promise<{ output_dir: string; reports: InsightReportRow[] }> {
  const raw = await requestJson<{
    output_dir: string;
    reports: { name: string; path: string; size: number; mtime: number; has_deck: boolean; has_pptx: boolean }[];
  }>('/insight/api/reports');
  return {
    output_dir: raw.output_dir,
    reports: (raw.reports || []).map((r) => ({
      ...r,
      url: `/read/r/${encodeVaultPath(r.name)}`,
      deckUrl: r.has_deck ? `/read/r/${encodeVaultPath(r.name.replace(/\.md$/i, '.deck.html'))}` : undefined,
    })),
  };
}

export function fetchSettings(): Promise<SettingsDescribe> {
  return requestJson<SettingsDescribe>('/api/settings');
}

export function saveSettings(settings: Record<string, unknown>): Promise<SettingsDescribe> {
  return postJson<SettingsDescribe>('/api/settings', { settings });
}

export function fetchSyncStatus(): Promise<SyncStatus> {
  return requestJson<SyncStatus>('/api/sync');
}

export function startSync(): Promise<SyncStatus> {
  return postJson<SyncStatus>('/api/sync', {});
}

export function stopSync(): Promise<SyncStatus> {
  return postJson<SyncStatus>('/api/sync/stop', {});
}

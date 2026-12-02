export type CategoryKey =
  | 'note'
  | 'clip'
  | 'paper'
  | 'summit'
  | 'series'
  | 'track'
  | 'report';

export interface CategoryMeta {
  key: CategoryKey;
  label: string;
  dotColor: string;
}

export const CATEGORIES: CategoryMeta[] = [
  { key: 'note', label: '随手记', dotColor: 'var(--c-note)' },
  { key: 'clip', label: '剪藏', dotColor: 'var(--c-clip)' },
  { key: 'paper', label: '论文', dotColor: 'var(--c-paper)' },
  { key: 'summit', label: '会议', dotColor: 'var(--c-summit)' },
  { key: 'series', label: '播客', dotColor: 'var(--c-series)' },
  { key: 'track', label: '信息', dotColor: 'var(--c-track)' },
  { key: 'report', label: '报告', dotColor: 'var(--c-report)' },
];

export const CATEGORY_MAP: Record<CategoryKey, CategoryMeta> = Object.fromEntries(
  CATEGORIES.map((c) => [c.key, c]),
) as Record<CategoryKey, CategoryMeta>;

export interface ActivityStatus {
  jobs: number;
  syncing: boolean;
  syncs: string[];
  phone: {
    device?: string;
    device_id?: string;
    at?: string;
    ok?: boolean;
    error?: string;
    saved?: number;
    tasks?: number;
    checking?: boolean;
  };
  phone_tasks: boolean;
}

export interface ShowRow {
  rel: string;
  name: string;
  kind: 'series' | 'summit' | 'track' | 'other';
  count: string;
  latest: number;
  n: number;
  eventDates?: {
    start?: string;
    end?: string;
    source?: string;
    label?: string;
    text?: string;
  } | null;
}

export interface DocFile {
  label: string;
  url: string;
}

export interface LibraryItem {
  id: string;
  title: string;
  date: string;
  show: string;
  files: DocFile[];
  read: boolean;
  starred: boolean;
  later: boolean;
  laterAt?: string;
  snippet?: string;
  tags?: string[];
  published?: string;
  publishedAt?: string;
  clippedAt?: string;
  stub?: boolean;
  needs?: boolean;
  origin?: string;
  saved?: boolean;
}

export interface ShowItemsResponse {
  items: LibraryItem[];
  home?: string;
  unfiled?: LibraryItem[];
}

export interface SubscriptionRow {
  id: string;
  kind: 'podcast' | 'track';
  name: string;
  url: string;
  category: string;
  source_type?: string;
  auto_check?: boolean;
  last_checked_at?: string;
  host_name?: string;
  folder?: string;
}

export interface TranscribeQueueInfo {
  count: number;
  seconds: number;
  unknown: number;
  text: string;
  job_id: string | null;
  auto: boolean;
}

export interface TranscribeJobStatus {
  log?: string[];
  stage?: string;
  current?: string;
  total?: number;
  done: boolean;
  error?: string;
  result?: unknown;
  stop_requested?: boolean;
}

export interface ReviewItem {
  title: string;
  kind: string;
  mtime: number;
  url: string;
}

export interface ReviewStats {
  days: number;
  total: number;
  desktop: number;
  phone: number;
}

export interface ReviewProgress {
  done: boolean;
  ok: boolean;
  stage: string;
  error: string;
  kind: string;
  result?: unknown;
}

export interface DiscussSource {
  n: number;
  title: string;
  path: string;
  kind: string;
  date: string;
  source: string;
  url: string;
}

export interface DiscussResult {
  answer: string;
  sources: DiscussSource[];
  terms?: string[];
}

export interface InsightReportRow {
  name: string;
  path: string;
  size: number;
  mtime: number;
  has_deck: boolean;
  has_pptx: boolean;
  url: string;
  deckUrl?: string;
}

export interface TagCount {
  tag: string;
  count: number;
  kind?: string;
}

export interface TagLinkedItem {
  title: string;
  date: string;
  path: string;
  source?: string;
  summary?: string;
  tags?: string[];
  type?: string;
  url: string;
}

export interface KeyStatusRow {
  label: string;
  set: boolean;
  source?: string;
}

export interface SettingsDescribe {
  path: string;
  exists: boolean;
  backends?: Record<string, string>;
  asr_backends?: Record<string, string>;
  summary_lengths?: string[];
  speech_lang_modes?: string[];
  keys?: Record<string, KeyStatusRow>;
  asr_keys?: Record<string, KeyStatusRow>;
  fields?: Record<string, { value?: string; source?: string; default?: string; env_var?: string; saved?: string }>;
  settings: {
    version?: number;
    storage?: {
      vault_root?: string;
      podcast_output_dir?: string;
      summit_output_dir?: string;
      track_output_dir?: string;
      notes_output_dir?: string;
    };
    ai?: {
      backend?: string;
      models?: Record<string, string>;
      overall_models?: Record<string, string>;
      api_bases?: Record<string, string>;
      summary_length?: string;
      speech_lang_mode?: string;
    };
    asr?: {
      backend?: string;
      api_base?: string;
      model?: string;
      auto_transcribe?: boolean;
      allow_cloud_upload?: boolean;
    };
    sync?: {
      github_repo?: string;
      auto?: string;
      remote_tasks?: string;
      remote_tasks_minutes?: string;
    };
    youtube?: {
      cookies_browser?: string;
    };
  };
}

export interface SyncStatus {
  repo?: string;
  running?: boolean;
  phase?: string;
  auto?: boolean;
  scheduled?: boolean;
  dirs?: string[];
  git_dir?: string;
  last?: {
    ok?: boolean;
    error?: string;
    finished_at?: number;
    repo?: string;
  };
  remote_tasks?: {
    enabled?: boolean;
    checking?: boolean;
    has_token?: boolean;
    last_error?: string;
    mode?: string;
    minutes?: number;
  };
}

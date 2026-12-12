import { ApiError } from '../api/client';

export interface CloudSession {
  token: string;
  account: { email: string; nickname?: string | null };
}

export interface CloudSubscription {
  id: string;
  name: string;
  kind: string;
  description: string;
  following: boolean;
  removed: boolean;
}

export interface CloudEntry {
  sub_id: string;
  title: string;
  sub_name: string;
  kind: string;
  date: string;
  path: string;
  episode_files?: unknown;
  rec_count?: number;
  source?: string;
}

export interface CloudLatestPage {
  items: CloudEntry[];
  next_before: string | null;
}

export interface Recommendation {
  nickname: string;
  note: string;
  at: number;
  mine: boolean;
}

export interface SquareEntry extends Omit<CloudEntry, 'sub_id'> {
  rec_count: number;
  recommenders: Omit<Recommendation, 'mine'>[];
}

export interface PrivateFile {
  path: string;
  sha: string;
  size: number;
  mtime_ms: number;
}

export interface PrivateUsage {
  used_bytes: number;
  quota_bytes: number;
  file_max_bytes: number;
  upload_types?: Record<string, number>;
  trash?: { retention_days: number };
}

export interface TrashItem {
  id: string;
  path: string | null;
  name: string;
  size: number;
  expires_at: number;
  restorable: boolean;
}

export interface TrashListing {
  items: TrashItem[];
  count: number;
  retention_days: number;
  truncated?: boolean;
}

export function messageFor(error: unknown): string {
  return error instanceof ApiError ? error.message : '无法读取 Spark Cloud 的响应';
}

export function isUnauthorized(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401;
}

function pathQuery(path: string): string {
  return '?' + new URLSearchParams({ path });
}

function jsonBody(method: string, body: object): RequestInit {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
}

async function request(path: string, init: RequestInit = {}, token?: string): Promise<Response> {
  const headers = new Headers(init.headers);
  if (token) headers.set('Authorization', `Bearer ${token}`);

  let response: Response;
  try {
    response = await fetch(`/cloud-api${path}`, {
      ...init,
      headers,
      credentials: 'omit',
      redirect: 'error',
      signal: init.signal ?? AbortSignal.timeout(30000),
    });
  } catch {
    throw new ApiError('无法连接 Spark Cloud，请检查本机代理和网络', 0, true);
  }

  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const message = typeof body?.error === 'string' ? body.error : body?.error?.message;
    throw new ApiError(message || `请求失败（HTTP ${response.status}）`, response.status);
  }

  return response;
}

export async function signIn(email: string, password: string): Promise<CloudSession> {
  const response = await request('/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password, device_name: 'Spark Web' }),
  });
  return response.json();
}

export async function register(email: string, password: string, inviteCode: string): Promise<CloudSession> {
  const response = await request('/auth/register', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password, invite_code: inviteCode, device_name: 'Spark Web' }),
  });
  return response.json();
}

export async function signOut(token: string): Promise<void> {
  await request('/auth/logout', { method: 'POST' }, token);
}

export async function getCatalog(token: string, signal: AbortSignal): Promise<CloudSubscription[]> {
  const response = await request('/catalog', { signal }, token);
  const data: { subscriptions: CloudSubscription[] } = await response.json();
  return data.subscriptions;
}

export async function getLatest(token: string, signal: AbortSignal, before?: string): Promise<CloudLatestPage> {
  const suffix = before ? `?${new URLSearchParams({ before })}` : '';
  const response = await request(`/latest${suffix}`, { signal }, token);
  return response.json();
}

export async function setFollowing(token: string, id: string, following: boolean): Promise<void> {
  await request(`/follows/${encodeURIComponent(id)}`, {
    method: following ? 'PUT' : 'DELETE',
  }, token);
}

export function getPublicFile(token: string, path: string, signal: AbortSignal): Promise<Response> {
  return request('/public/file' + pathQuery(path), { signal }, token);
}

export async function getNote(token: string, path: string, signal: AbortSignal): Promise<string> {
  const response = await request('/public/file' + pathQuery(path), { signal }, token);
  return response.text();
}

export async function getSquare(token: string, signal: AbortSignal, cursor?: string):
Promise<{ items: SquareEntry[]; next_cursor: string | null }> {
  const query = cursor ? '?' + new URLSearchParams({ cursor }) : '';
  return (await request('/square' + query, { signal }, token)).json();
}

export async function getRecommendations(token: string, path: string, signal: AbortSignal):
Promise<{ count: number; items: Recommendation[] }> {
  return (await request('/recommendations' + pathQuery(path), { signal }, token)).json();
}

export async function saveNickname(token: string, nickname: string): Promise<{ nickname: string }> {
  return (await request('/account/nickname', jsonBody('PUT', { nickname }), token)).json();
}

export async function saveRecommendation(token: string, path: string, note: string | null): Promise<{ count: number }> {
  const response = note === null
    ? await request('/recommend' + pathQuery(path), { method: 'DELETE' }, token)
    : await request('/recommend', jsonBody('POST', { path, note }), token);
  return response.json();
}

export async function getPrivateFiles(token: string, signal: AbortSignal): Promise<PrivateFile[]> {
  const listing: { files: PrivateFile[] } = await (await request('/private/tree', { signal }, token)).json();
  return listing.files;
}

export async function getPrivateUsage(token: string, signal: AbortSignal): Promise<PrivateUsage> {
  return (await request('/private/usage', { signal }, token)).json();
}

export function getPrivateFile(token: string, path: string, signal: AbortSignal): Promise<Response> {
  return request('/private/file' + pathQuery(path), { signal }, token);
}

export async function uploadPrivateFile(token: string, path: string, file: File): Promise<void> {
  await request('/private/file' + pathQuery(path), {
    method: 'PUT',
    headers: { 'Content-Type': 'application/octet-stream', 'If-None-Match': '*' },
    body: file,
    signal: AbortSignal.timeout(330000),
  }, token);
}

export async function trashPrivateFile(token: string, file: PrivateFile): Promise<void> {
  await request('/private/file' + pathQuery(file.path), {
    method: 'DELETE',
    headers: { 'If-Match': `"${file.sha}"` },
  }, token);
}

export async function getTrash(token: string, signal: AbortSignal): Promise<TrashListing> {
  return (await request('/private/trash', { signal }, token)).json();
}

export async function changeTrashItem(token: string, id: string, restore: boolean): Promise<void> {
  const path = '/private/trash/' + encodeURIComponent(id);
  await request(restore ? path + '/restore' : path, { method: restore ? 'POST' : 'DELETE' }, token);
}

export interface ReportJob {
  id: string;
  kind: 'insight' | 'review' | 'meeting' | 'transcribe';
  title: string;
  status: 'queued' | 'running' | 'done' | 'failed';
  path: string | null;
  error: string | null;
}

export interface TranscriptionQueue {
  paused: boolean;
  max_pending: number;
  stopped?: boolean;
}

export type WorkbenchProvider = 'openrouter' | 'openai';
export type WorkbenchSettings = Record<WorkbenchProvider, { configured: boolean; model: string }>;

export async function saveWorkbenchSettings(token: string, provider: WorkbenchProvider,
  changes: { key?: string | null; model?: string }): Promise<WorkbenchSettings> {
  return (await request('/workbench/settings', jsonBody('PUT', { provider, ...changes }), token)).json();
}

export interface WorkbenchModelOption {
  v: string;
  t: string;
}

export interface ReportListing {
  openrouter_models?: WorkbenchModelOption[];
  settings?: WorkbenchSettings;
  enabled: boolean;
  jobs: ReportJob[];
  max_sources: number;
  audio_formats?: string[];
  max_links?: number;
  meeting_preview?: number;
  workbench_tools?: boolean;
  transcription_queue?: TranscriptionQueue;
  audio_max_bytes?: number;
}

export async function getReports(token: string, signal: AbortSignal): Promise<ReportListing> {
  try {
    return (await request('/workbench/reports', { signal }, token)).json();
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      return { enabled: false, jobs: [], max_sources: 0 };
    }
    throw error;
  }
}

export interface MeetingTopic {
  url: string;
  title: string;
  track: string;
  speaker: string;
  day: string;
  time: string;
  duration: number | null;
  full_session: boolean;
}

export interface MeetingPreview {
  title: string;
  entries: MeetingTopic[];
  missing: number[];
  truncated: boolean;
  agenda_matched: number;
}

export type MeetingOutput = 'transcript' | 'summary' | 'speech' | 'overall';

export async function previewMeeting(token: string, linkText: string, agendaUrl: string): Promise<MeetingPreview> {
  const response = await request('/workbench/meeting-topics',
    jsonBody('POST', { link_text: linkText, agenda_url: agendaUrl }), token);
  const { id } = await response.json() as { id: string };
  const path = '/workbench/meeting-topics/' + encodeURIComponent(id);
  const stopAt = Date.now() + 90_000;
  while (Date.now() < stopAt) {
    await new Promise(resolve => setTimeout(resolve, 1200));
    const state = await (await request(path, {}, token)).json() as {
      status: ReportJob['status']; result?: MeetingPreview;
    };
    if (state.status === 'done' && state.result) return state.result;
    if (state.status === 'failed') {
      throw new Error('无法读取议题列表或官网议程，请核对链接。');
    }
  }
  throw new Error('议题还在读取，可以稍后点「获取议题列表」重试。');
}

export async function submitReport(token: string, report: {
  kind: Exclude<ReportJob['kind'], 'transcribe'>;
  title: string;
  api_key: string;
  sources: Pick<PrivateFile, 'path' | 'sha'>[];
  transcript?: string;
  link_text?: string;
  links?: string[];
  meeting_options?: { outputs: MeetingOutput[]; summary_length: string; speech_language: string; subtitle: string; model?: string };
  report_options?: { variant: string; focus: string; depth: string; model: string; days: number; months: number };
  consent: boolean;
}): Promise<ReportJob> {
  if (new TextEncoder().encode(JSON.stringify(report)).length > 64 * 1024) {
    throw new ApiError('提交的材料太长，请缩短会议记录后再试。', 413);
  }
  return (await request('/workbench/reports', jsonBody('POST', report), token)).json();
}

export async function submitTranscription(token: string, data: FormData): Promise<ReportJob> {
  return (await request('/workbench/transcriptions', {
    method: 'POST', body: data, signal: AbortSignal.timeout(330000),
  }, token)).json();
}

export async function submitTranscriptionLink(token: string, item: {
  url: string; title: string; api_key: string; consent: boolean;
}): Promise<ReportJob> {
  return (await request('/workbench/transcription-links', jsonBody('POST', item), token)).json();
}

export async function setTranscriptionPaused(token: string, action: 'pause' | 'resume' | 'stop'): Promise<TranscriptionQueue> {
  return (await request('/workbench/transcriptions', jsonBody('PUT', {
    action,
  }), token)).json();
}

export async function cancelTranscription(token: string, id: string): Promise<void> {
  await request('/workbench/transcriptions/' + encodeURIComponent(id), { method: 'DELETE' }, token);
}

export interface PrivateFeed {
  id: string;
  title: string;
  host: string;
  kind: 'podcast' | 'track';
  run_mode?: 'auto' | 'manual' | 'once';
  enabled: 0 | 1;
  status: ReportJob['status'];
  detail: string | null;
}

export async function listPrivateFeeds(token: string, signal: AbortSignal): Promise<PrivateFeed[]> {
  const response = await request('/workbench/subscriptions', { signal }, token);
  return (await response.json()).items;
}

export async function addPrivateFeed(token: string, feed: {
  title: string; url: string; kind: PrivateFeed['kind']; model_key: string; asr_key: string; consent: boolean;
  run_mode?: 'auto' | 'manual' | 'once'; summary_length?: string;
}): Promise<PrivateFeed> {
  return (await request('/workbench/subscriptions', jsonBody('POST', feed), token)).json();
}

export async function changePrivateFeed(token: string, id: string, action: 'check' | 'pause' | 'resume' | 'remove' | 'rename' | 'mode',
  options?: { title?: string; run_mode?: 'auto' | 'manual' }):
Promise<void> {
  await request('/workbench/subscriptions/' + encodeURIComponent(id),
    action === 'remove' ? { method: 'DELETE' } : jsonBody('PUT', { action, ...options }), token);
}

export interface PrivateFeedItem {
  path: string;
  title: string;
  published: string;
}

export async function listPrivateFeedItems(token: string, id: string, signal: AbortSignal): Promise<PrivateFeedItem[]> {
  const response = await request('/workbench/subscriptions/' + encodeURIComponent(id) + '/items', { signal }, token);
  return (await response.json()).items;
}

export type ReadingFlag = 'starred' | 'later';
export type ReadingScope = 'public' | 'private';
export type ReadingFlags = Record<ReadingFlag, boolean>;

export interface ReadingEntry {
  scope: ReadingScope;
  path: string;
  title: string;
}

export async function getReadingFlags(token: string, scope: ReadingScope, path: string, signal: AbortSignal):
Promise<ReadingFlags | null> {
  const query = new URLSearchParams({ scope, path });
  try {
    return (await request(`/reading/flags?${query}`, { signal }, token)).json();
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

export async function listReadingEntries(token: string, flag: ReadingFlag, signal: AbortSignal):
Promise<ReadingEntry[] | null> {
  try {
    const response = await request(`/reading/flags?${new URLSearchParams({ flag })}`, { signal }, token);
    const result: { entries: ReadingEntry[] } = await response.json();
    return result.entries;
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

export async function setReadingFlag(token: string, entry: ReadingEntry, flag: ReadingFlag, enabled: boolean):
Promise<ReadingFlags> {
  const title = [...entry.title.replace(/[\p{C}\s]+/gu, ' ').trim()].slice(0, 200).join('');
  return (await request('/reading/flags', jsonBody('PUT', { ...entry, title, flag, enabled }), token)).json();
}

export interface JottingDraft {
  title: string;
  body: string;
  sha: string;
}

export async function getJotting(token: string, path: string, signal: AbortSignal): Promise<JottingDraft> {
  return (await request('/reading/jottings' + pathQuery(path), { signal }, token)).json();
}

export async function saveJotting(token: string, title: string, body: string, original?: { path: string; sha: string }):
Promise<PrivateFile> {
  const payload = { title, body, ...original };
  if (new TextEncoder().encode(JSON.stringify(payload)).length > 64 * 1024) {
    throw new ApiError('随手记太长，请缩短后再保存。', 413);
  }
  return (await request('/reading/jottings', jsonBody(original ? 'PUT' : 'POST', payload), token)).json();
}


export interface PrivateFeedCandidate {
  item_id: string;
  title: string;
  published: string;
  requested: number;
  enabled: number;
  feed_id: string;
  feed_title: string;
}

export async function subscriptionInbox(token: string, kind: PrivateFeed['kind'], signal: AbortSignal):
Promise<PrivateFeedCandidate[]> {
  return (await (await request('/workbench/subscription-inbox?kind=' + kind, { signal }, token)).json()).items;
}

export async function subscriptionLibrary(token: string, kind: PrivateFeed['kind'], signal: AbortSignal):
Promise<Array<PrivateFeedItem & { feed_id: string; feed_title: string }>> {
  return (await (await request('/workbench/subscription-library?kind=' + kind, { signal }, token)).json()).items;
}

export async function importFeedCandidates(token: string, id: string, items: string[]) {
  return (await request('/workbench/subscriptions/' + encodeURIComponent(id) + '/candidates',
    jsonBody('POST', { items }), token)).json() as Promise<{ queued: number }>;
}


export interface PrivateAnnotations {
  sha: string;
  reflection: string;
  items: Array<{ section: string; mark: string; notes: string[] }>;
  loose: string[];
}

export async function readAnnotations(token: string, path: string, signal: AbortSignal): Promise<PrivateAnnotations> {
  return (await request('/reading/annotations' + pathQuery(path), { signal }, token)).json();
}

export async function saveReflection(token: string, path: string, sha: string, reflection: string): Promise<PrivateAnnotations> {
  return (await request('/reading/annotations', jsonBody('PUT', { path, sha, reflection }), token)).json();
}

export interface Suggestion {
  id: string;
  kind: 'podcast' | 'track';
  title: string;
  reason: string;
  status: 'pending' | 'approved' | 'rejected' | 'withdrawn';
  decision_note: string;
  created_at: number;
  decided_at: number | null;
  transfer_status: 'none' | 'pending' | 'done' | 'failed' | 'purged';
}

export async function listSuggestions(token: string, signal: AbortSignal): Promise<Suggestion[]> {
  return (await (await request('/suggestions', { signal }, token)).json()).items;
}

export async function addSuggestion(token: string, body: { kind?: Suggestion['kind']; url?: string; title?: string; reason: string; from_feed_id?: string }): Promise<void> {
  await request('/suggestions', jsonBody('POST', body), token);
}

export async function withdrawSuggestion(token: string, id: string): Promise<void> {
  await request('/suggestions/' + encodeURIComponent(id), { method: 'DELETE' }, token);
}

export interface MergeOffer {
  id: string;
  title: string;
  status: 'asked';
  detail: string;
  created_at: number;
  expires_at: number;
}

export async function listMergeOffers(token: string, signal: AbortSignal): Promise<MergeOffer[]> {
  return (await (await request('/merge-offers', { signal }, token)).json()).items;
}

export async function answerMergeOffer(token: string, id: string, accept: boolean): Promise<void> {
  await request('/merge-offers/' + encodeURIComponent(id), jsonBody('POST', { accept }), token);
}

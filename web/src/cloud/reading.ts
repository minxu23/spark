import type { ExtraProps } from 'react-markdown';

export const subscriptionKinds = [
  { id: 'papers', label: '论文' },
  { id: 'meetings', label: '会议' },
  { id: 'podcast', label: '播客' },
  { id: 'track', label: '信息' },
  { id: 'other', label: '其他' },
] as const;

export type SubscriptionKind = typeof subscriptionKinds[number]['id'];

export function subscriptionKind(kind: string | undefined): SubscriptionKind {
  switch (kind) {
    case 'papers':
    case 'paper': return 'papers';
    case 'meetings':
    case 'meeting': return 'meetings';
    case 'podcast':
    case 'episode': return 'podcast';
    case 'track':
    case 'article': return 'track';
    default: return 'other';
  }
}

export function subscriptionLabel(kind: string | undefined): string {
  return subscriptionKinds.find(({ id }) => id === subscriptionKind(kind))?.label ?? '其他';
}

const episodeRoles = [
  { id: 'note', label: '小结' },
  { id: 'speech', label: '整理稿' },
  { id: 'transcript', label: '文字记录' },
] as const;

function validPublicPath(path: string): boolean {
  return path.length <= 2048
    && !/[\\\u0000-\u001f\u007f]/.test(path)
    && path.split('/').every((part) => part !== '' && !part.startsWith('.'))
    && !path.startsWith('~') && !/^[A-Za-z]:/.test(path);
}

export function linkedPublicMarkdown(notePath: string, href: string, origin: string): string | null {
  if (!href || href.startsWith('#') || /[\\\u0000-\u001f\u007f]/u.test(href)) return null;
  const relative = !/^(?:[a-z][a-z0-9+.-]*:|\/)/iu.test(href);
  try {
    const base = new URL('/' + notePath.split('/').map(encodeURIComponent).join('/'), origin);
    const target = new URL(href, base);
    if (target.origin !== origin) return null;

    let path: string | null = null;
    if (target.pathname === '/cloud-api/public/file') {
      const paths = target.searchParams.getAll('path');
      if (paths.length === 1) path = paths[0];
    } else if (relative) {
      path = decodeURIComponent(target.pathname.slice(1));
    }
    return path && /\.md$/iu.test(path) && validPublicPath(path) ? path : null;
  } catch {
    return null;
  }
}

export function externalNoteLink(href: string, origin: string): string | null {
  try {
    const url = new URL(href);
    if (url.protocol === 'mailto:') return url.href;
    return ['http:', 'https:'].includes(url.protocol) && url.origin !== origin ? url.href : null;
  } catch {
    return null;
  }
}

export function episodeVersions(primary: string, raw: unknown) {
  if (typeof raw !== 'object' || raw === null) return [];
  const paths = raw as Record<string, unknown>;
  const seen = new Set<string>();
  const versions = episodeRoles.flatMap((role) => {
    const path = paths[role.id];
    if (typeof path !== 'string' || !validPublicPath(path) || seen.has(path)) return [];
    seen.add(path);
    return [{ ...role, path }];
  });
  return versions.length > 1 && seen.has(primary) ? versions : [];
}


const IMAGE_FILE = /\.(?:png|jpe?g|gif|webp)$/iu;

/** Resolve an image address written in a note to a path inside the library, or null for external or unsafe ones. */
export function noteImagePath(notePath: string, src: string, root?: string): string | null {
  if (!src || /^[\w+.-]+:|^\/|\\/u.test(src)) return null;
  try {
    const base = new URL(notePath.split('/').map(encodeURIComponent).join('/'), 'https://spark.invalid/');
    const path = decodeURIComponent(new URL(src, base).pathname.slice(1));
    if (root && !path.startsWith(root + '/')) return null;
    return IMAGE_FILE.test(path) ? path : null;
  } catch {
    return null;
  }
}

// Header lines such as "- 发布时间：2026年11月19日，21:12（UTC+8）" are written in the zone of the machine that made the note.
const TIME_LINE = /^(- (?:发布时间|发表时间|收录时间|修改时间)：)(\d{4})年(\d{2})月(\d{2})日，(\d{1,2}):(\d{2})（UTC([+-])(\d{1,2})(?::(\d{2}))?）[ \t]*$/gmu;

function zoneLabel(offsetMinutes: number): string {
  const sign = offsetMinutes < 0 ? '-' : '+';
  const abs = Math.abs(offsetMinutes);
  const minutes = abs % 60;
  return `UTC${sign}${Math.floor(abs / 60)}${minutes ? ':' + String(minutes).padStart(2, '0') : ''}`;
}

/** Show the time lines in the reader's own time zone. */
export function localizeTimes(content: string): string {
  return content.replace(TIME_LINE, (whole, label: string, year: string, month: string, day: string,
    hour: string, minute: string, sign: string, zoneHour: string, zoneMinute?: string) => {
    const offset = (sign === '-' ? -1 : 1) * (Number(zoneHour) * 60 + Number(zoneMinute ?? 0));
    const instant = Date.UTC(Number(year), Number(month) - 1, Number(day), Number(hour), Number(minute)) - offset * 60000;
    if (!Number.isFinite(instant)) return whole;
    const local = new Date(instant);
    if (Number.isNaN(local.getTime())) return whole;
    const pad = (value: number) => String(value).padStart(2, '0');
    return `${label}${local.getFullYear()}年${pad(local.getMonth() + 1)}月${pad(local.getDate())}日，` +
      `${pad(local.getHours())}:${pad(local.getMinutes())}（${zoneLabel(-local.getTimezoneOffset())}）`;
  });
}

const episodeLinkLabels = new Set(['整理稿', '英文稿', '完整文字记录', '文字记录', '原链接']);

export function isEpisodeLinkRow(node: ExtraProps['node']): boolean {
  // Generated episode notes end with links separated by middle dots.
  return Boolean(node && node.children.length % 2 === 1 && node.children.every((child, index) => {
    if (index % 2 === 1) return child.type === 'text' && child.value.trim() === '·';
    if (child.type !== 'element' || child.tagName !== 'a' || child.children.length !== 1) return false;
    const [label] = child.children;
    return label.type === 'text' && episodeLinkLabels.has(label.value);
  }));
}

const metadataField = /^[\p{L}_][\p{L}\p{M}\p{N}_-]*:(?:[ \t]|$)/u;
const metadataContinuation = /^(?:[ \t]|-[ \t]|$)/;

export function markdownBody(content: string): string {
  // Episode notes start with Chinese keys. Check the whole header so that
  // Markdown between two horizontal rules remains part of the article.
  const metadata = /^\uFEFF?---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)/.exec(content);
  if (!metadata) return localizeTimes(content);
  const [first, ...rest] = metadata[1].split(/\r?\n/);
  if (!metadataField.test(first) || !rest.every((line) => metadataField.test(line) || metadataContinuation.test(line))) {
    return localizeTimes(content);
  }
  return localizeTimes(content.slice(metadata[0].length));
}

/** Folder name plus file name, so files with the same name can be told apart. */
export function trashTitle(item: { path: string | null; name: string }): string {
  const parts = (item.path ?? '').split('/').filter(Boolean);
  return parts.length >= 2 ? `${parts[parts.length - 2]} / ${item.name}` : item.name;
}

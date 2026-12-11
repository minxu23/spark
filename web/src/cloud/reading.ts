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
  if (!metadata) return content;
  const [first, ...rest] = metadata[1].split(/\r?\n/);
  if (!metadataField.test(first) || !rest.every((line) => metadataField.test(line) || metadataContinuation.test(line))) {
    return content;
  }
  return content.slice(metadata[0].length);
}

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


export function markdownBody(content: string): string {
  // Spark reports and notes use a leading YAML block with named fields.
  const metadata = /^\uFEFF?---[ \t]*\r?\n[A-Za-z_][\w-]*:[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/.exec(content);
  return metadata ? content.slice(metadata[0].length) : content;
}

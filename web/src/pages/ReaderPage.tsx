import { useEffect, useRef, useState } from 'react';
import { toggleFlag } from '../api/client';
import { navigate, openDoc, readDocContext, type RouteLocation } from '../router';
import {
  FONT_OPTIONS,
  SIZES,
  THEME_OPTIONS,
  useReadPrefs,
  type LineGap,
  type ParaGap,
  type ReadAlign,
  type ReadPrefs,
  type ReadWidth,
  type SpeechMode,
} from '../state/readPrefs';

interface ReaderPageProps {
  loc: RouteLocation;
}

interface FrameWindow extends Window {
  SparkRead?: {
    apply: (prefs: ReadPrefs, el?: HTMLElement) => void;
    save: (prefs: ReadPrefs) => void;
  };
}

const IN_APP_STYLE = `
  .in-app .bar, .in-app .toc-top { display: none !important; }
  .in-app main { padding-top: 32px !important; }
  .in-app .toc-side { top: 28px !important; }
  .in-app .toc-side .toc-list { border-left: 0 !important; }
  [data-speech="zh"] .pair .orig,
  [data-speech="en"] .pair .tr { display: none; }
  [data-speech="zh"] .doc:has(.pair) :is(ul, ol):has(+ blockquote) { display: none; }
  [data-speech="en"] .doc:has(.pair) :is(ul, ol) + blockquote { display: none; }
  [data-speech="zh"] .pair,
  [data-speech="en"] .pair { display: block; }
  [data-speech="zh"] .pair .tr { color: var(--ink); padding-left: 0; border: 0; }
  [data-speech="zh"] main.wide:not(.has-toc),
  [data-speech="en"] main.wide:not(.has-toc) { max-width: var(--measure); }
  [data-speech="zh"] main.wide.has-toc,
  [data-speech="en"] main.wide.has-toc { max-width: calc(var(--measure) + 560px); }
`;

function applySpeechToDoc(doc: Document | null | undefined, speech: SpeechMode) {
  if (!doc) return;
  if (speech === 'zh' || speech === 'en') {
    doc.documentElement.dataset.speech = speech;
  } else {
    delete doc.documentElement.dataset.speech;
  }
}

export function ReaderPage({ loc }: ReaderPageProps) {
  const ctx = readDocContext(loc);
  const { prefs, speech, updatePrefs, setSpeech } = useReadPrefs();

  const [currentUrl, setCurrentUrl] = useState(ctx?.url || '');
  const [starred, setStarred] = useState(Boolean(ctx?.starred));
  const [later, setLater] = useState(Boolean(ctx?.later));
  const [docPath, setDocPath] = useState(ctx?.id || '');
  const [canFlag, setCanFlag] = useState(Boolean(ctx?.id));
  const [isBilingual, setIsBilingual] = useState(false);
  const [obsidianUrl, setObsidianUrl] = useState('');
  const [deckUrl, setDeckUrl] = useState('');
  const [flagBusy, setFlagBusy] = useState<'starred' | 'later' | null>(null);
  const [aaOpen, setAaOpen] = useState(false);
  const [flagErr, setFlagErr] = useState('');

  const frameRef = useRef<HTMLIFrameElement | null>(null);
  const aaWrapRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (ctx?.url) {
      setCurrentUrl(ctx.url);
      setStarred(Boolean(ctx.starred));
      setLater(Boolean(ctx.later));
      setDocPath(ctx.id || '');
      setCanFlag(Boolean(ctx.id));
    }
  }, [ctx?.url, ctx?.id, ctx?.starred, ctx?.later]);

  useEffect(() => {
    if (!aaOpen) return;
    const onDown = (e: MouseEvent) => {
      if (aaWrapRef.current && !aaWrapRef.current.contains(e.target as Node)) {
        setAaOpen(false);
      }
    };
    window.addEventListener('mousedown', onDown);
    return () => window.removeEventListener('mousedown', onDown);
  }, [aaOpen]);

  const handleBack = () => {
    if (ctx?.from) {
      navigate(ctx.from);
    } else if (window.history.length > 1) {
      window.history.back();
    } else {
      navigate('/latest');
    }
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      if (aaOpen) {
        setAaOpen(false);
        return;
      }
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      handleBack();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [aaOpen, ctx?.from]);

  // Keep open iframe synchronized when preferences or speech mode change
  useEffect(() => {
    const iframe = frameRef.current;
    const doc = iframe?.contentDocument;
    const win = iframe?.contentWindow as FrameWindow | null;
    if (!doc) return;
    applySpeechToDoc(doc, speech);
    if (win?.SparkRead) {
      win.SparkRead.save(prefs);
      win.SparkRead.apply(prefs);
    }
  }, [prefs, speech]);

  const handleFrameLoad = () => {
    const iframe = frameRef.current;
    const doc = iframe?.contentDocument;
    const win = iframe?.contentWindow as FrameWindow | null;
    if (!doc) return;

    doc.documentElement.classList.add('in-app');
    if (!doc.getElementById('spark-web-reader-style')) {
      const style = doc.createElement('style');
      style.id = 'spark-web-reader-style';
      style.textContent = IN_APP_STYLE;
      doc.head.appendChild(style);
    }

    const pairCount = doc.querySelectorAll('.pair').length;
    setIsBilingual(pairCount >= 3);
    applySpeechToDoc(doc, speech);

    if (win?.SparkRead) {
      win.SparkRead.save(prefs);
      win.SparkRead.apply(prefs);
    }

    const obs = doc.querySelector('a[href^="obsidian:"]')?.getAttribute('href') || '';
    const deck = doc.querySelector('a[aria-label="看演示"]')?.getAttribute('href') || '';
    setObsidianUrl(obs);
    setDeckUrl(deck);

    const laterBtn = doc.querySelector('.later-toggle') as HTMLElement | null;
    const articleEl = doc.querySelector('article.doc') as HTMLElement | null;
    const resolvedPath = laterBtn?.dataset.path || articleEl?.dataset.path || ctx?.id || '';
    if (resolvedPath) {
      setDocPath(resolvedPath);
      setCanFlag(articleEl?.dataset.notes !== 'false' || Boolean(laterBtn));
    }
    if (laterBtn) {
      setLater(laterBtn.dataset.on === '1');
    }

    doc.addEventListener('click', (e) => {
      const a = (e.target as HTMLElement | null)?.closest('a');
      if (!a) return;
      const href = a.getAttribute('href') || '';
      if (href.startsWith('#') || href.startsWith('obsidian:')) return;
      if (href.startsWith('/read/f/') || href.startsWith('/read/r/')) {
        e.preventDefault();
        openDoc({
          url: href,
          title: a.textContent?.trim() || '文档',
          from: ctx?.from || '/latest',
          fromLabel: ctx?.fromLabel || '返回',
        });
      }
    });
  };

  const handleToggleFlag = async (key: 'starred' | 'later') => {
    if (!docPath || flagBusy) return;
    const nextOn = key === 'starred' ? !starred : !later;
    setFlagBusy(key);
    setFlagErr('');
    if (key === 'starred') setStarred(nextOn);
    else setLater(nextOn);

    try {
      await toggleFlag(docPath, key, nextOn);
    } catch (e) {
      if (key === 'starred') setStarred(!nextOn);
      else setLater(!nextOn);
      setFlagErr(e instanceof Error ? e.message : '操作失败');
    } finally {
      setFlagBusy(null);
    }
  };

  if (!currentUrl) {
    return (
      <main className="container canvas">
        <div className="empty-box">
          <p>未指定要阅读的文档路径。</p>
          <button type="button" className="btn primary" onClick={() => navigate('/latest')}>
            返回最新列表
          </button>
        </div>
      </main>
    );
  }

  const backText = ctx?.fromLabel
    ? `← ${ctx.fromLabel}${ctx.show ? ` · ${ctx.show}` : ''}`
    : `← 返回${ctx?.show ? ` · ${ctx.show}` : ''}`;

  return (
    <div className="reader-shell">
      <header className="reader-topbar">
        <div className="desk-container reader-topbar-in">
          <button type="button" className="back-btn" onClick={handleBack} title="返回上一页（Esc）">
            {backText}
          </button>

          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            {isBilingual ? (
              <div className="seg-group" role="group" aria-label="双语视图">
                {(
                  [
                    ['both', '双语对照'],
                    ['zh', '仅中文'],
                    ['en', '仅英文'],
                  ] as const
                ).map(([mode, label]) => (
                  <button
                    key={mode}
                    type="button"
                    className={`seg-btn${speech === mode ? ' active' : ''}`}
                    onClick={() => setSpeech(mode)}
                  >
                    {label}
                  </button>
                ))}
              </div>
            ) : null}

            {ctx?.files && ctx.files.length > 1 ? (
              <div className="seg-group" role="group" aria-label="切换稿件">
                {ctx.files.map((f) => (
                  <button
                    key={f.url}
                    type="button"
                    className={`seg-btn${currentUrl === f.url ? ' active' : ''}`}
                    onClick={() => setCurrentUrl(f.url)}
                  >
                    {f.label}
                  </button>
                ))}
              </div>
            ) : null}
          </div>

          <div className="reader-actions" ref={aaWrapRef}>
            {canFlag ? (
              <>
                <button
                  type="button"
                  className={`tool-btn${starred ? ' active' : ''}`}
                  disabled={flagBusy !== null}
                  aria-pressed={starred}
                  onClick={() => void handleToggleFlag('starred')}
                >
                  {starred ? '★ 星标' : '☆ 星标'}
                </button>
                <button
                  type="button"
                  className={`tool-btn${later ? ' active' : ''}`}
                  disabled={flagBusy !== null}
                  aria-pressed={later}
                  onClick={() => void handleToggleFlag('later')}
                >
                  稍后再读
                </button>
              </>
            ) : null}

            <button
              type="button"
              className={`tool-btn${aaOpen ? ' active' : ''}`}
              aria-expanded={aaOpen}
              onClick={() => setAaOpen((v) => !v)}
            >
              Aa 排版
            </button>

            {deckUrl ? (
              <a href={deckUrl} target="_blank" rel="noreferrer" className="tool-btn">
                看演示
              </a>
            ) : null}

            {obsidianUrl ? (
              <a href={obsidianUrl} className="tool-btn">
                Obsidian
              </a>
            ) : null}

            {aaOpen ? (
              <div className="aa-popover" role="dialog" aria-label="阅读排版设置">
                <div className="aa-row">
                  <span className="aa-label">纸色主题</span>
                  <div className="aa-grid">
                    {THEME_OPTIONS.map((t) => (
                      <button
                        key={t.id}
                        type="button"
                        className={`aa-opt${prefs.theme === t.id ? ' active' : ''}`}
                        onClick={() => updatePrefs({ theme: t.id, customTheme: '', customThemeName: '' })}
                      >
                        {t.label}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="aa-row">
                  <span className="aa-label">字体</span>
                  <div className="aa-grid">
                    {FONT_OPTIONS.slice(0, 6).map((f) => (
                      <button
                        key={f.key}
                        type="button"
                        className={`aa-opt${prefs.font === f.key ? ' active' : ''}`}
                        onClick={() => updatePrefs({ font: f.key })}
                      >
                        {f.label.split(' ')[0]}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="aa-row">
                  <span className="aa-label">字号与栏宽</span>
                  <div className="aa-flex">
                    <button
                      type="button"
                      className="aa-opt"
                      onClick={() => {
                        const idx = prefs.size ?? 3;
                        updatePrefs({ size: Math.max(0, idx - 1) });
                      }}
                    >
                      A-
                    </button>
                    <span style={{ fontSize: 12, color: 'var(--ink-2)', minWidth: 44, textAlign: 'center' }}>
                      {SIZES[prefs.size ?? 3]}px
                    </span>
                    <button
                      type="button"
                      className="aa-opt"
                      onClick={() => {
                        const idx = prefs.size ?? 3;
                        updatePrefs({ size: Math.min(SIZES.length - 1, idx + 1) });
                      }}
                    >
                      A+
                    </button>
                  </div>

                  <div className="aa-flex">
                    {(
                      [
                        ['narrow', '窄'],
                        ['normal', '中'],
                        ['wide', '宽'],
                      ] as [ReadWidth, string][]
                    ).map(([w, label]) => (
                      <button
                        key={w}
                        type="button"
                        className={`aa-opt${prefs.width === w ? ' active' : ''}`}
                        onClick={() => updatePrefs({ width: w })}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="aa-row">
                  <span className="aa-label">行距 / 对齐</span>
                  <div className="aa-flex">
                    {(
                      [
                        ['tight', '紧凑'],
                        ['standard', '标准'],
                        ['loose', '舒展'],
                      ] as [LineGap, string][]
                    ).map(([lg, label]) => (
                      <button
                        key={lg}
                        type="button"
                        className={`aa-opt${prefs.lineGap === lg ? ' active' : ''}`}
                        onClick={() => updatePrefs({ lineGap: lg })}
                      >
                        {label}
                      </button>
                    ))}
                  </div>
                  <div className="aa-flex">
                    {(
                      [
                        ['left', '左对齐'],
                        ['justify', '两端对齐'],
                      ] as [ReadAlign, string][]
                    ).map(([al, label]) => (
                      <button
                        key={al}
                        type="button"
                        className={`aa-opt${prefs.align === al ? ' active' : ''}`}
                        onClick={() => updatePrefs({ align: al })}
                      >
                        {label}
                      </button>
                    ))}
                    {(
                      [
                        ['standard', '段落舒展'],
                      ] as [ParaGap, string][]
                    ).map(([pg]) => (
                      <button
                        key={pg}
                        type="button"
                        className={`aa-opt${prefs.paraGap === 'loose' ? ' active' : ''}`}
                        onClick={() =>
                          updatePrefs({ paraGap: prefs.paraGap === 'loose' ? 'tight' : 'loose' })
                        }
                      >
                        {prefs.paraGap === 'loose' ? '段距已宽' : '宽段距'}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            ) : null}
          </div>
        </div>
      </header>

      {flagErr ? (
        <div className="desk-container" style={{ paddingTop: 12 }}>
          <div className="error-banner" style={{ marginBottom: 0 }}>{flagErr}</div>
        </div>
      ) : null}

      <iframe
        ref={frameRef}
        key={currentUrl}
        src={currentUrl}
        title={ctx?.title || 'Spark 阅读'}
        className="reader-frame"
        onLoad={handleFrameLoad}
      />
    </div>
  );
}

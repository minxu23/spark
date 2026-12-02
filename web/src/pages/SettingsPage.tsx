import { useCallback, useEffect, useState } from 'react';
import {
  fetchSettings,
  fetchSyncStatus,
  saveSettings,
  startSync,
  stopSync,
} from '../api/client';
import type { SettingsDescribe, SyncStatus } from '../api/types';
import {
  FONT_OPTIONS,
  SIZES,
  THEME_OPTIONS,
  useReadPrefs,
  type LineGap,
  type ParaGap,
  type ReadAlign,
  type ReadWidth,
} from '../state/readPrefs';

export function SettingsPage() {
  const { prefs, speech, updatePrefs, setSpeech } = useReadPrefs();
  const [desc, setDesc] = useState<SettingsDescribe | null>(null);
  const [sync, setSync] = useState<SyncStatus | null>(null);
  const [err, setErr] = useState('');
  const [saveMsg, setSaveMsg] = useState('');
  const [saving, setSaving] = useState(false);

  const [summaryLen, setSummaryLen] = useState('');
  const [speechLangMode, setSpeechLangMode] = useState('');
  const [autoTranscribe, setAutoTranscribe] = useState(false);

  const loadAll = useCallback(async () => {
    setErr('');
    try {
      const [st, sy] = await Promise.all([fetchSettings(), fetchSyncStatus()]);
      setDesc(st);
      setSync(sy);
      setSummaryLen(st.settings.ai?.summary_length || '');
      setSpeechLangMode(st.settings.ai?.speech_lang_mode || '');
      setAutoTranscribe(Boolean(st.settings.asr?.auto_transcribe));
    } catch (e) {
      setErr(e instanceof Error ? e.message : '读取后端设置失败');
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const handleSaveBackendPrefs = async () => {
    setSaving(true);
    setSaveMsg('');
    setErr('');
    try {
      const updated = await saveSettings({
        ai: {
          summary_length: summaryLen,
          speech_lang_mode: speechLangMode,
        },
        asr: {
          auto_transcribe: autoTranscribe,
        },
      });
      setDesc(updated);
      setSaveMsg('已保存到 Spark 全局配置');
    } catch (e) {
      setErr(e instanceof Error ? e.message : '保存设置失败');
    } finally {
      setSaving(false);
    }
  };

  const handleSyncToggle = async () => {
    setErr('');
    try {
      const next = sync?.running ? await stopSync() : await startSync();
      setSync(next);
    } catch (e) {
      setErr(e instanceof Error ? e.message : '触发同步失败');
    }
  };

  const backendId = desc?.settings.ai?.backend || 'api';
  const backendLabel = desc?.backends?.[backendId] || backendId;
  const activeModel =
    desc?.settings.ai?.models?.[backendId] ||
    desc?.settings.ai?.overall_models?.[backendId] ||
    '默认模型';
  const asrBackendId = desc?.settings.asr?.backend || 'local_cli';
  const asrLabel = desc?.asr_backends?.[asrBackendId] || asrBackendId;

  return (
    <main className="container canvas">
      <div className="page-header">
        <div>
          <h1>设置</h1>
          <div className="page-sub">
            连接与同步 · 本机阅读纸色与排版（实时同步至阅读页）· 后端参数摘要
          </div>
        </div>
        <div className="header-actions">
          <a href="/settings" target="_blank" rel="noreferrer" className="btn">
            完整后端设置页 ↗
          </a>
        </div>
      </div>

      {err ? (
        <div className="error-banner">
          <span>{err}</span>
          <button type="button" className="btn sm" onClick={() => void loadAll()}>
            重试
          </button>
        </div>
      ) : null}

      <div className="settings-stack">
        {/* 1. 外观与阅读排版 */}
        <section className="settings-card">
          <h2>外观与阅读排版</h2>

          <div className="kv-grid">
            <div className="kv-label">纸色主题</div>
            <div className="pill-strip">
              {THEME_OPTIONS.map((t) => (
                <button
                  key={t.id}
                  type="button"
                  className={`cat-pill${prefs.theme === t.id ? ' active' : ''}`}
                  onClick={() => updatePrefs({ theme: t.id, customTheme: '', customThemeName: '' })}
                >
                  <span
                    className="cat-dot"
                    style={{
                      width: 10,
                      height: 10,
                      background: t.swatch,
                      border: '1px solid rgba(100,100,100,0.45)',
                    }}
                    aria-hidden="true"
                  />
                  <span>{t.label}</span>
                </button>
              ))}
            </div>

            <div className="kv-label">默认双语模式</div>
            <div className="seg-group" style={{ justifySelf: 'start' }}>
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

            <div className="kv-label">阅读字体</div>
            <div className="pill-strip">
              {FONT_OPTIONS.map((f) => (
                <button
                  key={f.key}
                  type="button"
                  className={`cat-pill${prefs.font === f.key ? ' active' : ''}`}
                  onClick={() => updatePrefs({ font: f.key })}
                >
                  {f.label}
                </button>
              ))}
            </div>

            <div className="kv-label">字号大小</div>
            <div className="pill-strip">
              <button
                type="button"
                className={`cat-pill${prefs.size === null ? ' active' : ''}`}
                onClick={() => updatePrefs({ size: null })}
              >
                默认 (17px)
              </button>
              {SIZES.map((sz, idx) => (
                <button
                  key={sz}
                  type="button"
                  className={`cat-pill${prefs.size === idx ? ' active' : ''}`}
                  onClick={() => updatePrefs({ size: idx })}
                >
                  {sz}
                </button>
              ))}
            </div>

            <div className="kv-label">正文栏宽</div>
            <div className="seg-group" style={{ justifySelf: 'start' }}>
              {(
                [
                  ['narrow', '窄 (620px)'],
                  ['normal', '中 (700px)'],
                  ['wide', '宽 (920px)'],
                ] as [ReadWidth, string][]
              ).map(([k, label]) => (
                <button
                  key={k}
                  type="button"
                  className={`seg-btn${prefs.width === k ? ' active' : ''}`}
                  onClick={() => updatePrefs({ width: k })}
                >
                  {label}
                </button>
              ))}
            </div>

            <div className="kv-label">行间距 / 段间距</div>
            <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
              <div className="seg-group">
                {(
                  [
                    ['tight', '紧凑'],
                    ['standard', '标准'],
                    ['loose', '舒展'],
                    ['looser', '宽松'],
                  ] as [LineGap, string][]
                ).map(([k, label]) => (
                  <button
                    key={k}
                    type="button"
                    className={`seg-btn${prefs.lineGap === k ? ' active' : ''}`}
                    onClick={() => updatePrefs({ lineGap: k })}
                  >
                    行距·{label}
                  </button>
                ))}
              </div>
              <div className="seg-group">
                {(
                  [
                    ['tight', '紧凑'],
                    ['standard', '标准'],
                    ['loose', '宽松'],
                  ] as [ParaGap, string][]
                ).map(([k, label]) => (
                  <button
                    key={k}
                    type="button"
                    className={`seg-btn${prefs.paraGap === k ? ' active' : ''}`}
                    onClick={() => updatePrefs({ paraGap: k })}
                  >
                    段距·{label}
                  </button>
                ))}
              </div>
            </div>

            <div className="kv-label">段落对齐</div>
            <div className="seg-group" style={{ justifySelf: 'start' }}>
              {(
                [
                  ['left', '左对齐'],
                  ['justify', '两端对齐'],
                ] as [ReadAlign, string][]
              ).map(([k, label]) => (
                <button
                  key={k}
                  type="button"
                  className={`seg-btn${prefs.align === k ? ' active' : ''}`}
                  onClick={() => updatePrefs({ align: k })}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
        </section>

        {/* 2. 连接与 GitHub 同步 */}
        <section className="settings-card">
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
            <h2>连接与笔记库同步</h2>
            <button
              type="button"
              className={`btn sm${sync?.running ? ' danger' : ' primary'}`}
              onClick={() => void handleSyncToggle()}
            >
              {sync?.running ? '暂停同步' : '立即同步到 GitHub'}
            </button>
          </div>

          <div className="kv-grid">
            <div className="kv-label">API 代理路径</div>
            <div>本机同源代理 → Spark 后端（默认 <code>http://127.0.0.1:8760</code>）</div>

            <div className="kv-label">笔记库目录</div>
            <div>
              <code>{desc?.fields?.['storage.vault_root']?.value || desc?.settings.storage?.vault_root || '自动探测（Documents/Obsidian/...）'}</code>
            </div>

            <div className="kv-label">GitHub 同步仓库</div>
            <div>
              <code>{sync?.repo || desc?.settings.sync?.github_repo || '未配置'}</code>
              {sync?.running ? <span className="mini-pill" style={{ marginLeft: 8 }}>{sync.phase || '同步中'}</span> : null}
              {!sync?.running && sync?.last?.error ? (
                <div style={{ color: 'var(--danger)', fontSize: 12.5, marginTop: 4 }}>
                  上次结果：{sync.last.error}
                </div>
              ) : null}
            </div>
          </div>
        </section>

        {/* 3. 后端配置摘要与常用项 */}
        <section className="settings-card">
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}>
            <h2>模型与处理配置</h2>
            <button
              type="button"
              className="btn primary sm"
              disabled={saving || !desc}
              onClick={() => void handleSaveBackendPrefs()}
            >
              {saving ? '保存中…' : '保存更改'}
            </button>
          </div>

          <div className="kv-grid">
            <div className="kv-label">当前默认模型</div>
            <div>
              <strong>{backendLabel}</strong> · <code>{activeModel}</code>
            </div>

            <div className="kv-label">语音转写引擎</div>
            <div>{asrLabel}</div>

            <div className="kv-label">API Key 配置状态</div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
              {Object.entries(desc?.keys || {}).map(([k, v]) => (
                <span
                  key={k}
                  className="mini-pill"
                  title={v.label}
                  style={v.set ? { borderColor: 'var(--ok)', color: 'var(--ok)' } : undefined}
                >
                  {k}: {v.set ? '已就绪' : '未设置'}
                </span>
              ))}
            </div>

            <div className="kv-label">默认小结篇幅</div>
            <div className="seg-group" style={{ justifySelf: 'start' }}>
              {(
                [
                  ['', '系统默认'],
                  ['short', '精简'],
                  ['medium', '适中'],
                  ['long', '详尽'],
                ] as const
              ).map(([val, label]) => (
                <button
                  key={val || 'default'}
                  type="button"
                  className={`seg-btn${summaryLen === val ? ' active' : ''}`}
                  onClick={() => setSummaryLen(val)}
                >
                  {label}
                </button>
              ))}
            </div>

            <div className="kv-label">整理稿保存语言</div>
            <div className="seg-group" style={{ justifySelf: 'start' }}>
              {(
                [
                  ['', '系统默认'],
                  ['bilingual', '中英对照'],
                  ['zh', '仅中文'],
                  ['original', '仅原文'],
                ] as const
              ).map(([val, label]) => (
                <button
                  key={val || 'default'}
                  type="button"
                  className={`seg-btn${speechLangMode === val ? ' active' : ''}`}
                  onClick={() => setSpeechLangMode(val)}
                >
                  {label}
                </button>
              ))}
            </div>

            <div className="kv-label">自动转写队列</div>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}>
              <input
                type="checkbox"
                checked={autoTranscribe}
                onChange={(e) => setAutoTranscribe(e.target.checked)}
              />
              <span>发现缺少字幕的新单集时自动排队转写</span>
            </label>
          </div>

          {saveMsg ? <div className="mini-pill" style={{ alignSelf: 'flex-start' }}>{saveMsg}</div> : null}
        </section>
      </div>
    </main>
  );
}

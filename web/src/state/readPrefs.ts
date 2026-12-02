import React, { createContext, useCallback, useContext, useEffect, useState } from 'react';

export type ReadTheme = 'auto' | 'kami' | 'white' | 'sepia' | 'gray' | 'night';
export type SpeechMode = 'both' | 'zh' | 'en';
export type ReadWidth = 'narrow' | 'normal' | 'wide';
export type LineGap = 'tight' | 'standard' | 'loose' | 'looser';
export type ParaGap = 'tight' | 'standard' | 'loose';
export type ReadAlign = 'left' | 'justify';

export interface ReadPrefs {
  theme: ReadTheme;
  font: string;
  size: number | null;
  width: ReadWidth;
  customFont: string;
  customTheme: string;
  customThemeName: string;
  lineGap: LineGap;
  paraGap: ParaGap;
  align: ReadAlign;
}

export const PREFS_KEY = 'spark-read-prefs';
export const SPEECH_KEY = 'spark-web-speech';

export const SIZES = [14, 15, 16, 17, 18, 20, 22, 24] as const;

export const THEME_OPTIONS: { id: ReadTheme; label: string; swatch: string }[] = [
  { id: 'auto', label: '跟随系统', swatch: '#d9d5c9' },
  { id: 'kami', label: '羊皮纸', swatch: '#f5f4ed' },
  { id: 'white', label: '白', swatch: '#ffffff' },
  { id: 'sepia', label: '米黄', swatch: '#f8f0e0' },
  { id: 'gray', label: '灰', swatch: '#4a4a4f' },
  { id: 'night', label: '夜间', swatch: '#121212' },
];

export const QUICK_SWATCHES: { id: ReadTheme; label: string; color: string }[] = [
  { id: 'kami', label: '羊皮纸', color: '#f5f4ed' },
  { id: 'white', label: '纯白', color: '#ffffff' },
  { id: 'sepia', label: '米黄', color: '#f8f0e0' },
  { id: 'night', label: '夜间', color: '#1c1b18' },
];

export const FONT_OPTIONS: { key: string; label: string }[] = [
  { key: 'serif', label: '宋体' },
  { key: 'sans', label: '黑体' },
  { key: 'kai', label: '楷体' },
  { key: 'wenkai', label: '霞鹜文楷' },
  { key: 'source-serif', label: '思源宋体' },
  { key: 'georgia', label: 'Georgia + 宋体' },
];

const VALID_THEMES = new Set<ReadTheme>(['auto', 'kami', 'white', 'sepia', 'gray', 'night']);
const VALID_WIDTHS = new Set<ReadWidth>(['narrow', 'normal', 'wide']);
const VALID_LINE_GAPS = new Set<LineGap>(['tight', 'standard', 'loose', 'looser']);
const VALID_PARA_GAPS = new Set<ParaGap>(['tight', 'standard', 'loose']);
const VALID_ALIGNS = new Set<ReadAlign>(['left', 'justify']);

const DEFAULTS: ReadPrefs = {
  theme: 'kami',
  font: 'serif',
  size: null,
  width: 'normal',
  customFont: '',
  customTheme: '',
  customThemeName: '',
  lineGap: 'tight',
  paraGap: 'tight',
  align: 'left',
};

export function loadReadPrefs(): ReadPrefs {
  try {
    const raw = localStorage.getItem(PREFS_KEY);
    const parsed = raw ? (JSON.parse(raw) as Partial<ReadPrefs>) : {};
    const merged: ReadPrefs = { ...DEFAULTS, ...parsed };
    if (!VALID_THEMES.has(merged.theme)) merged.theme = DEFAULTS.theme;
    if (!VALID_WIDTHS.has(merged.width)) merged.width = DEFAULTS.width;
    if (!VALID_LINE_GAPS.has(merged.lineGap)) merged.lineGap = DEFAULTS.lineGap;
    if (!VALID_PARA_GAPS.has(merged.paraGap)) merged.paraGap = DEFAULTS.paraGap;
    if (!VALID_ALIGNS.has(merged.align)) merged.align = DEFAULTS.align;
    if (typeof merged.font !== 'string' || !merged.font) merged.font = DEFAULTS.font;
    if (!(typeof merged.size === 'number' && Number.isInteger(merged.size) && merged.size >= 0 && merged.size < SIZES.length)) {
      merged.size = null;
    }
    if (typeof merged.customFont !== 'string') merged.customFont = '';
    if (typeof merged.customTheme !== 'string') merged.customTheme = '';
    if (typeof merged.customThemeName !== 'string') merged.customThemeName = '';
    return merged;
  } catch {
    return { ...DEFAULTS };
  }
}

export function loadSpeechMode(): SpeechMode {
  try {
    const v = localStorage.getItem(SPEECH_KEY);
    if (v === 'both' || v === 'zh' || v === 'en') return v;
  } catch {
    // ignore storage failures
  }
  return 'both';
}

interface ReadPrefsContextValue {
  prefs: ReadPrefs;
  speech: SpeechMode;
  updatePrefs: (patch: Partial<ReadPrefs>) => void;
  setSpeech: (mode: SpeechMode) => void;
}

const ReadPrefsContext = createContext<ReadPrefsContextValue | null>(null);

export function ReadPrefsProvider({ children }: { children: React.ReactNode }) {
  const [prefs, setPrefs] = useState<ReadPrefs>(loadReadPrefs);
  const [speech, setSpeechState] = useState<SpeechMode>(loadSpeechMode);

  useEffect(() => {
    document.documentElement.dataset.theme = prefs.theme;
  }, [prefs.theme]);

  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === PREFS_KEY || e.key === null) {
        setPrefs(loadReadPrefs());
      }
      if (e.key === SPEECH_KEY || e.key === null) {
        setSpeechState(loadSpeechMode());
      }
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, []);

  const updatePrefs = useCallback((patch: Partial<ReadPrefs>) => {
    setPrefs((prev) => {
      const next = { ...prev, ...patch };
      try {
        localStorage.setItem(PREFS_KEY, JSON.stringify(next));
      } catch {
        // ignore storage errors
      }
      return next;
    });
  }, []);

  const setSpeech = useCallback((mode: SpeechMode) => {
    setSpeechState(mode);
    try {
      localStorage.setItem(SPEECH_KEY, mode);
    } catch {
      // ignore storage errors
    }
  }, []);

  return React.createElement(
    ReadPrefsContext.Provider,
    { value: { prefs, speech, updatePrefs, setSpeech } },
    children,
  );
}

export function useReadPrefs() {
  const ctx = useContext(ReadPrefsContext);
  if (!ctx) {
    throw new Error('useReadPrefs 必须在 ReadPrefsProvider 内使用');
  }
  return ctx;
}

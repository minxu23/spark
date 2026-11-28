// 阅读偏好（配色、字体、字号、栏宽、行间距、段间距、对齐）的唯一一份读写逻辑，阅读页和设置页共用。
// 存在浏览器本地（localStorage，只管这一个浏览器）；/read 和 /settings 同源，所以是同一份。
// 这里只定义 window.SparkRead，不动页面；阅读页由 /read/static/theme.js 在首屏前套到 <html> 上，
// 设置页只套到预览框上。字体栈写在 read-prefs.css 里（按 data-font），这里只管名字和分组。
(() => {
  const KEY = 'spark-read-prefs';
  const SIZES = [14, 15, 16, 17, 18, 20, 22, 24];
  // customTheme：设置页导入的 Typora / Obsidian 主题的 id（空 = 用内置配色），customThemeName 是显示用的名字
  const DEFAULTS = { theme: 'auto', font: 'serif', size: null, width: 'normal', customFont: '',
    customTheme: '', customThemeName: '', lineGap: 'tight', paraGap: 'tight', align: 'left' };
  const THEME_ID = /^t[0-9a-f]{10}$/;
  const THEME_LINK = 'spark-custom-theme';
  // 导入的主题是阅读页 /read/themes/<id>.css 这个同源样式表，设置页的预览框也从这里取
  const themeHref = id => `/read/themes/${id}.css`;

  const THEMES = [
    ['auto', '自动'], ['kami', '羊皮纸'], ['white', '白'], ['sepia', '米黄'], ['gray', '灰'], ['night', '夜间'],
  ];
  const WIDTHS = [['narrow', '窄', 620], ['normal', '中', 700], ['wide', '宽', 920]];
  // 行间距、段间距：档位和名字跟手机一样（apps/mobile-ios/Spark/Theme.swift 的 LineGap、ParaGap）。
  // 第三项是 CSS 的行高 / 段后空白（em）；「紧凑」就是电脑阅读页原来的样子，所以 CSS 里不写变量
  const LINE_GAPS = [['tight', '紧凑', null], ['standard', '标准', 1.95], ['loose', '舒展', 2.15], ['looser', '宽松', 2.35]];
  const PARA_GAPS = [['tight', '紧凑', null], ['standard', '标准', 1.3], ['loose', '宽松', 1.7]];
  // 对齐：默认左对齐，两端对齐是可选项（只作用在正文段落和列表项上，样式在 reader.css）
  const ALIGNS = [['left', '左对齐'], ['justify', '两端对齐']];

  // 「Aa」面板里只放前三个；其余在设置页选。probe 是用来检测本机有没有装的主字体名（没有就不检测）。
  const FONTS = [
    { key: 'serif', label: '宋体', group: '常用', probe: ['Charter', 'Songti SC'] },
    { key: 'sans', label: '黑体', group: '常用', probe: ['PingFang SC'] },
    { key: 'kai', label: '楷体', group: '常用', probe: ['Kaiti SC'] },

    { key: 'song', label: '宋体（中西文都用宋体）', group: '衬线 / 宋体', probe: ['Songti SC'] },
    { key: 'iowan', label: 'Iowan Old Style + 宋体', group: '衬线 / 宋体', probe: ['Iowan Old Style'] },
    { key: 'georgia', label: 'Georgia + 宋体', group: '衬线 / 宋体', probe: ['Georgia'] },
    { key: 'palatino', label: 'Palatino + 宋体', group: '衬线 / 宋体', probe: ['Palatino'] },
    { key: 'baskerville', label: 'Baskerville + 宋体', group: '衬线 / 宋体', probe: ['Baskerville'] },
    { key: 'times', label: 'Times New Roman + 宋体', group: '衬线 / 宋体', probe: ['Times New Roman'] },
    { key: 'source-serif', label: '思源宋体 / Noto Serif', group: '衬线 / 宋体', probe: ['Source Han Serif SC', 'Noto Serif CJK SC', 'Noto Serif SC'] },

    { key: 'helvetica', label: 'Helvetica Neue + 苹方', group: '无衬线 / 黑体', probe: ['Helvetica Neue'] },
    { key: 'avenir', label: 'Avenir Next + 苹方', group: '无衬线 / 黑体', probe: ['Avenir Next'] },
    { key: 'hiragino', label: '冬青黑体', group: '无衬线 / 黑体', probe: ['Hiragino Sans GB'] },
    { key: 'source-sans', label: '思源黑体 / Noto Sans', group: '无衬线 / 黑体', probe: ['Source Han Sans SC', 'Noto Sans CJK SC', 'Noto Sans SC'] },
    { key: 'yahei', label: '微软雅黑', group: '无衬线 / 黑体', probe: ['Microsoft YaHei'] },

    { key: 'wenkai', label: '霞鹜文楷', group: '楷体 / 仿宋', probe: ['LXGW WenKai', 'LXGW WenKai Screen'] },
    { key: 'fangsong', label: '仿宋', group: '楷体 / 仿宋', probe: ['STFangsong', 'FangSong'] },

    { key: 'mono', label: '等宽（SF Mono / Menlo）', group: '等宽', probe: ['SF Mono', 'Menlo'] },
  ];
  const CORE = ['serif', 'sans', 'kai'];

  function load() {
    let p;
    try { p = { ...DEFAULTS, ...JSON.parse(localStorage.getItem(KEY) || '{}') }; }
    catch { p = { ...DEFAULTS }; }
    // 旧版本或手改坏的值别把页面弄乱：认不出的一律退回默认
    if (!THEMES.some(([k]) => k === p.theme)) p.theme = DEFAULTS.theme;
    if (!WIDTHS.some(([k]) => k === p.width)) p.width = DEFAULTS.width;
    if (!LINE_GAPS.some(([k]) => k === p.lineGap)) p.lineGap = DEFAULTS.lineGap;
    if (!PARA_GAPS.some(([k]) => k === p.paraGap)) p.paraGap = DEFAULTS.paraGap;
    if (!ALIGNS.some(([k]) => k === p.align)) p.align = DEFAULTS.align;
    if (typeof p.customFont !== 'string') p.customFont = '';
    if (p.font === 'custom' ? !cleanFamilies(p.customFont) : !FONTS.some(f => f.key === p.font)) p.font = DEFAULTS.font;
    if (!(Number.isInteger(p.size) && p.size >= 0 && p.size < SIZES.length)) p.size = null;
    if (typeof p.customTheme !== 'string' || !THEME_ID.test(p.customTheme)) p.customTheme = '';
    p.customThemeName = p.customTheme && typeof p.customThemeName === 'string'
      ? p.customThemeName.slice(0, 60) : '';
    return p;
  }

  function save(p) {
    try { localStorage.setItem(KEY, JSON.stringify(p)); } catch {}
  }

  // 用户填的字体名 → CSS 的 font-family 片段。逗号分开可以填好几个；每个都加引号，
  // 去掉引号、反斜杠和控制字符，免得写出坏 CSS。空字符串表示没填。
  function cleanFamilies(text) {
    return String(text || '').split(/[,，]/)
      .map(s => s.replace(/[\u0000-\u001f"'\\;{}<>]/g, '').trim().slice(0, 80))
      .filter(Boolean).slice(0, 4)
      .map(s => `"${s}"`).join(', ');
  }

  function fontLabel(p) {
    if (p.font === 'custom') return p.customFont.trim() || '自定义字体';
    return (FONTS.find(f => f.key === p.font) || FONTS[0]).label;
  }

  // 套到某个元素上：阅读页是 <html>，设置页是预览框。字体栈、配色都在 CSS 里按 data-* 取。
  function apply(p, el = document.documentElement) {
    // 用了导入的主题：底下按「自动」配色垫底（主题没管到的颜色跟着系统深浅），主题自己的深浅版本也跟系统走
    el.dataset.theme = p.customTheme ? 'auto' : p.theme;
    el.classList.toggle('theme-custom', !!p.customTheme);
    useTheme(p.customTheme, () => {
      // 主题文件被删了或者坏了：退回内置配色，并把这个浏览器里记的主题清掉，免得每次都白请求一次
      el.classList.remove('theme-custom');
      el.dataset.theme = p.theme;
      const now = load();
      if (now.customTheme === p.customTheme) save({ ...now, customTheme: '', customThemeName: '' });
      document.dispatchEvent(new CustomEvent('spark-theme-missing', { detail: p.customTheme }));
    });
    el.dataset.font = p.font;
    el.dataset.width = p.width;
    el.dataset.align = p.align;
    // size 为空表示没调过：用 CSS 里的默认（桌面 17px、手机 16px）
    if (Number.isInteger(p.size)) el.style.setProperty('--fs', SIZES[p.size] + 'px');
    else el.style.removeProperty('--fs');
    const fam = cleanFamilies(p.customFont);
    if (fam) el.style.setProperty('--custom-font', fam);
    else el.style.removeProperty('--custom-font');
    const lh = (LINE_GAPS.find(([k]) => k === p.lineGap) || [])[2];
    if (lh) el.style.setProperty('--lh', String(lh)); else el.style.removeProperty('--lh');
    const pg = (PARA_GAPS.find(([k]) => k === p.paraGap) || [])[2];
    if (pg) el.style.setProperty('--pg', pg + 'em'); else el.style.removeProperty('--pg');
  }

  // 页面上最多挂一个导入主题的样式表。在 <head> 里同步插进去，并标成 blocking="render"
  // （支持的浏览器会等它加载完再画第一帧，不会先闪一下内置配色）。
  function useTheme(id, onFail) {
    let link = document.getElementById(THEME_LINK);
    if (!id) { link?.remove(); return; }
    const href = themeHref(id);
    if (link && link.getAttribute('href') === href) return;
    link?.remove();
    link = document.createElement('link');
    link.id = THEME_LINK;
    link.rel = 'stylesheet';
    link.setAttribute('blocking', 'render');
    link.href = href;
    link.addEventListener('error', () => { link.remove(); onFail && onFail(); });
    (document.head || document.documentElement).append(link);
  }

  // 另一个标签页改了偏好（比如开着阅读页又去设置页调）：这边跟着变
  function watch(cb) {
    addEventListener('storage', e => {
      if (e.key === KEY || e.key === null) cb(load());
    });
  }

  // 本机装没装某个字体：拿同一串字分别用「这个字体, 通用字体」和「通用字体」量宽度，
  // 三种通用字体下都一样宽，说明浏览器根本没找到它，用的是后备字体。
  // Safari 出于防指纹不让网页用自己装的字体，那里会如实报「没有」——反正也显示不出来。
  let ctx = null;
  function installed(family) {
    try {
      ctx = ctx || document.createElement('canvas').getContext('2d');
      if (!ctx) return null;
      const text = '永和九年，岁在癸丑 Hamburgefonstiv mmmwwwlli 0123';
      const name = family.replace(/["\\]/g, '');
      return ['monospace', 'serif', 'sans-serif'].some(base => {
        ctx.font = `72px ${base}`;
        const w0 = ctx.measureText(text).width;
        ctx.font = `72px "${name}", ${base}`;
        return Math.abs(ctx.measureText(text).width - w0) > 0.5;
      });
    } catch { return null; }
  }

  window.SparkRead = {
    KEY, SIZES, DEFAULTS, THEMES, WIDTHS, LINE_GAPS, PARA_GAPS, ALIGNS, FONTS, CORE, THEME_ID,
    load, save, apply, watch, cleanFamilies, fontLabel, installed, useTheme, themeHref,
  };
})();

// 文末的「相关推荐」：占位在 <article> 外面（编辑后 article.doc 的内容会被整段换掉，不能放里面）。
// 取 data-related 指的接口，有结果才显示；出错就一直藏着，不打扰读文章。所有文字都用 textContent，不拼 HTML。
(() => {
  const box = document.querySelector('section.related[data-related]');
  if (!box) return;

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }

  fetch(box.dataset.related, { headers: { Accept: 'application/json' } })
    .then((r) => (r.ok ? r.json() : null))
    .then((d) => {
      const items = d && Array.isArray(d.items) ? d.items : [];
      if (!items.length) return;
      const list = box.querySelector('.related-list');
      list.replaceChildren();
      for (const it of items) {
        const row = el('li');
        const a = el('a', 'rel-title', it.title || it.url);
        a.href = it.url;
        const meta = el('p', 'rel-meta');
        for (const part of [it.group, it.source, it.date]) {
          if (part) meta.append(el('span', '', part));
        }
        row.append(a, meta);
        if (it.reason) row.append(el('p', 'rel-reason', it.reason));   // 理由单独一行：和来源、日期挤在一起换行时很乱
        list.append(row);
      }
      box.hidden = false;
    })
    .catch(() => {});
})();

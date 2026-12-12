// 阅读页底部「公开到公共服务器」：连了公共服务器才出现。
// 1) 从公共服务器下载的文章：逐条公开批注和读后感，改了字能更新，删了能撤回。
// 2) 自己的剪藏：推荐到广场（去掉划线、批注、读后感以后的正文）。
// 每一次公开都是用户点按钮；这里没有任何自动公开。请求只发给本机服务（/api/public-share）。
(() => {
  const doc = document.querySelector('article.doc[data-path]');
  if (!doc) return;
  const path = doc.dataset.path;
  const q = encodeURIComponent(path);
  const KIND = { note: '批注', reflection: '读后感' };
  const STATE = { private: '没公开', public: '已公开', changed: '公开的是旧版' };

  const sec = document.createElement('section');
  sec.className = 'public-share';
  sec.hidden = true;
  sec.setAttribute('aria-labelledby', 'ps-title');
  const title = document.createElement('h2');
  title.id = 'ps-title';
  title.textContent = '公开到公共服务器';
  const warn = document.createElement('p');
  warn.className = 'ps-warn';
  const msg = document.createElement('p');
  msg.className = 'ps-msg';
  msg.setAttribute('role', 'status');
  msg.setAttribute('aria-live', 'polite');
  const list = document.createElement('div');
  sec.append(title, warn, list, msg);
  (doc.parentNode || document.body).append(sec);

  const say = (t, bad) => { msg.textContent = t || ''; msg.classList.toggle('bad', !!bad); };
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };

  async function call(url, method, body) {
    const r = await fetch(url, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    const d = await r.json().catch(() => ({ error: `服务出错（${r.status}）` }));
    if (!r.ok) throw new Error(d.error || '没有成功');
    return d;
  }

  function noteRow(it, removed) {
    const row = el('div', 'ps-row');
    const head = el('div', 'ps-head', `${KIND[it.kind] || '笔记'}　${removed ? '本地已删，服务器上还留着' : STATE[it.state]}`);
    row.append(head);
    if (it.quote) row.append(el('blockquote', 'ps-quote', it.quote));
    row.append(el('div', 'ps-text', it.text));
    const act = (label, action) => {
      const b = el('button', 'btn', label);
      b.type = 'button';
      b.addEventListener('click', async () => {
        if (action === 'withdraw' && !confirm('从公共服务器撤回这条？别人就看不到了。')) return;
        b.disabled = true;
        say(action === 'withdraw' ? '正在撤回…' : '正在公开…');
        try { renderNotes(await call('/api/public-share/notes', 'POST', { path, key: it.key, action })); say(action === 'withdraw' ? '已撤回' : '已同步'); }
        catch (e) { say(e.message, true); b.disabled = false; }
      });
      return b;
    };
    const bar = el('div', 'ps-actions');
    if (removed) bar.append(act('撤回', 'withdraw'));
    else if (it.state === 'private') bar.append(act('公开', 'publish'));
    else {
      if (it.state === 'changed') bar.append(act('更新公开的内容', 'update'));
      bar.append(act('撤回', 'withdraw'));
    }
    row.append(bar);
    return row;
  }

  function renderNotes(d) {
    warn.textContent = '点「公开」后，公共服务器上的其他人能看到这条内容和你的昵称，看不到邮箱。要先在公共服务器的账号里设好昵称。划线不会公开，只计入「N 人划过」。';
    const rows = [...(d.items || []).map(it => noteRow(it, false)), ...(d.removed || []).map(it => noteRow(it, true))];
    list.replaceChildren(...(rows.length ? rows : [el('p', 'ps-empty', '这篇还没有批注或读后感。')]));
    sec.hidden = false;
  }

  async function initClip() {
    let d;
    try { d = await call(`/api/public-share/clip?path=${q}`, 'GET'); } catch { return; }
    if (!d.eligible) return;
    warn.textContent = '推荐到广场后，公共服务器上的人能看到这篇的正文和你的昵称。你的划线、批注、读后感不会上传。';
    const bar = el('div', 'ps-actions');
    const b = el('button', 'btn', d.shared ? '已推荐' : '推荐到广场');
    b.type = 'button';
    b.disabled = !!d.shared;
    b.addEventListener('click', async () => {
      if (!confirm('把这篇推荐到广场？别人能看到正文和你的昵称。')) return;
      b.disabled = true;
      say('正在上传…');
      try { await call('/api/public-share/clip', 'POST', { path }); b.textContent = '已推荐'; say('已推荐到广场'); }
      catch (e) { say(e.message, true); b.disabled = false; }
    });
    bar.append(b);
    list.replaceChildren(bar);
    sec.hidden = false;
  }

  (async () => {
    let d;
    try { d = await call(`/api/public-share/notes?path=${q}`, 'GET'); } catch { return; }   // 没连公共服务器：什么都不显示
    if (d.eligible) renderNotes(d); else await initClip();
  })();
})();

// 折叠组的综述页（/read/fold/<规则 id>，apps/read/server.py fold_page）。数据来自 /read/api/fold/<id>：
// {rule, agent, members: [{id, title, date, tldr, read, url}], digest 或 null, stale}。
// 没有综述或过期（成员变了）就当场写（POST …/digest），写的时候显示进度，失败显示原因和「再试一次」。
// 文章按主题（默认）或按时间排；每行名字只出现一次，下面一句说明（综述里的 blurbs，没有就用摘要）。
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const root = $("fold");
  if (!root) return;
  const API = root.dataset.api;
  const BLURB_CHARS = 60;   // 同 core/fold_digest.BLURB_CHARS
  const POLL_MS = 5000, POLL_MAX = 36;   // 别处在写：每 5 秒看一次，最多看 3 分钟
  let data = null;
  let by = "theme";
  let timer = null;

  const el = (tag, props, ...kids) => { const e = Object.assign(document.createElement(tag), props || {}); e.append(...kids); return e; };

  function md(d) {   // "2026-11-28" → 「11月28日」（跨年时 span 另加年）
    if (!d) return "";
    const [, m, day] = d.split("-").map(Number);
    return `${m}月${day}日`;
  }

  function span(members) {
    const days = members.map((m) => m.date).filter(Boolean).sort();
    if (!days.length) return "";
    const a = days[0], b = days[days.length - 1];
    const year = (d) => d.slice(0, 4);
    const fmt = (d) => (year(a) !== year(b) ? `${year(d)}年` : "") + md(d);
    return a === b ? fmt(a) : `${fmt(a)}—${fmt(b)}`;
  }

  function when(sec) {
    if (!sec) return "";
    return new Date(sec * 1000).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  function status(text, err, retry) {
    const s = $("fold-status");
    s.className = "fold-status" + (err ? " err" : "");
    s.replaceChildren(text || "");
    if (retry) {
      const b = el("button", { type: "button", className: "link-btn", textContent: "再试一次" });
      b.addEventListener("click", generate);
      s.append(b);
    }
  }

  // 一组标题有共同的开头（服务端 fold_digest.shared_prefix 算的 prefix，比如「Investing in 」）：显示时去掉，
  // 悬停提示（title）和无障碍标签里留完整标题
  function shownTitle(m) {
    const full = m.title || m.id;
    const p = data.prefix || "";
    return p && full.startsWith(p) && full.length > p.length ? full.slice(p.length) : full;
  }

  function titleLink(m, cls) {
    const full = m.title || m.id;
    const a = el("a", { className: cls, href: m.url, textContent: shownTitle(m), title: full });
    a.setAttribute("aria-label", full);
    return a;
  }

  // 同 core/fold_digest.cut_blurb：超长截到最后一个句末标点，没有就硬截加「…」
  function cutBlurb(text) {
    const b = text.replace(/\s+/g, " ").trim();
    if (b.length <= BLURB_CHARS) return b;
    const head = b.slice(0, BLURB_CHARS);
    let end = -1;
    for (let i = 0; i < head.length; i++) {
      const c = head[i];
      if ("。！？；".includes(c) || (".!?".includes(c) && (i + 1 === b.length || /\s/.test(b[i + 1])))) end = i;
    }
    return end >= 0 ? head.slice(0, end + 1) : head.slice(0, BLURB_CHARS - 1) + "…";
  }

  function blurbOf(m) {
    const d = data.digest;
    const b = d && d.blurbs ? d.blurbs[m.id] : "";
    return b || cutBlurb(m.tldr || "");
  }

  function row(m, showDate) {
    const t = titleLink(m, "t" + (m.read ? "" : " unread"));
    if (!m.read) t.setAttribute("aria-label", `${m.title || m.id}（还没读）`);
    if (showDate && m.date) t.append(el("span", { className: "d", textContent: md(m.date) }));
    const li = el("li", {}, t);
    const b = blurbOf(m);
    if (b) li.append(el("span", { className: "b", textContent: b }));
    return li;
  }

  function newestFirst(list) {
    return [...list].sort((x, y) => (y.date || "").localeCompare(x.date || "") || x.id.localeCompare(y.id));
  }

  function drawList() {
    const box = $("fold-list");
    const members = data.members;
    const d = data.digest;
    document.querySelectorAll(".fold-switch .opt").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.by === by));
      b.disabled = b.dataset.by === "theme" && !d;
    });
    if (by === "time" || !d) {
      box.replaceChildren(el("ul", {}, ...newestFirst(members).map((m) => row(m, true))));
      return;
    }
    const byId = new Map(members.map((m) => [m.id, m]));
    const placed = new Set();
    const groups = [];
    for (const t of d.themes || []) {
      const rows = (t.paths || []).map((p) => byId.get(p)).filter((m) => m && !placed.has(m.id));
      rows.forEach((m) => placed.add(m.id));
      if (rows.length) groups.push([t.name, rows]);
    }
    const fresh = newestFirst(members.filter((m) => !placed.has(m.id)));
    if (fresh.length) groups.unshift(["新进来的", fresh]);   // 综述写好以后才进这一组的（重写前）
    box.replaceChildren(...groups.flatMap(([name, rows]) => [
      el("h2", {}, name, el("span", { className: "count", textContent: `${rows.length} 篇` })),
      el("ul", {}, ...rows.map((m) => row(m, false))),
    ]));
  }

  function draw() {
    const members = data.members;
    const unread = newestFirst(members.filter((m) => !m.read));
    $("fold-meta").textContent = [`${members.length} 篇`, unread.length ? `${unread.length} 篇没读` : "都读过了", span(members)]
      .filter(Boolean).join(" · ");
    const d = data.digest;
    $("fold-summary").replaceChildren(...(d ? d.summary : []).map((p) => el("p", { textContent: p })));
    $("fold-sign").hidden = !d;
    if (d) $("fold-sign-text").textContent = `${data.agent} 在 ${when(d.written_at)} 写的。有新文章进这一组时重写。`;
    $("fold-unread").hidden = !unread.length;
    $("fold-unread-list").replaceChildren(...unread.map((m) => el("li", {}, titleLink(m, ""))));
    drawList();
  }

  async function load() {
    const r = await fetch(API);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || `请求失败（${r.status}）`);
    return d;
  }

  function writing(name, n) {
    const t0 = Date.now();
    const say = () => status(`${name} 在读这 ${n} 篇，写综述……（${Math.round((Date.now() - t0) / 1000)} 秒）`);
    say();
    clearInterval(timer);
    timer = setInterval(say, 1000);
  }

  async function waitOthers() {   // 别处（另一个窗口）正在写这一组：隔一会儿再看，写好了就画出来
    for (let i = 0; i < POLL_MAX; i++) {
      await new Promise((ok) => setTimeout(ok, POLL_MS));
      try {
        const d = await load();
        if (d.digest && !d.stale) return d;
      } catch (e) { /* 再等等 */ }
    }
    return null;
  }

  async function generate() {
    if (!data) return;
    if (!data.members.length) { status("这一组现在没有文章。"); return; }
    $("fold-rewrite").disabled = true;
    writing(data.agent, data.members.length);
    try {
      const r = await fetch(API + "/digest", { method: "POST" });
      const d = await r.json().catch(() => ({}));
      if (r.status === 409) {
        const got = await waitOthers();
        if (!got) throw new Error(d.error || "别处正在写这一组的综述");
        data = got;
      } else if (!r.ok) {
        throw new Error(d.error || `请求失败（${r.status}）`);
      } else {
        data = d;
      }
      clearInterval(timer);
      status("");
      draw();
    } catch (e) {
      clearInterval(timer);
      status(`没写成：${e.message}`, true, true);
    } finally {
      $("fold-rewrite").disabled = false;
    }
  }

  document.querySelectorAll(".fold-switch .opt").forEach((b) => b.addEventListener("click", () => {
    if (b.disabled) return;
    by = b.dataset.by;
    if (data) drawList();
  }));
  $("fold-rewrite").addEventListener("click", generate);

  (async () => {
    try {
      data = await load();
    } catch (e) {
      status(`打不开这一组：${e.message}`, true);
      return;
    }
    draw();
    if (!data.digest || data.stale) {
      if (data.digest) status("有新文章进了这一组，重写综述……");
      generate();
    }
  })();
})();

// 复盘页的「主题」：标签词云、全部标签、一个标签下的文章、合并标签、和智能体一起整理。数据来自阅读页的 /read/api/tags*（core/tags.py、core/tag_organize.py）。
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const API = "/read/api/tags";
  const RULES_API = "/read/api/organize/rules";   // 折叠规则（core/organize_rules）
  const MAX_WORDS = 63, CLOUD_MIN = 3, SIZE_MIN = 13, SIZE_MAX = 34;
  const TYPE_TEXT = { clip: "剪藏", paper: "论文", episode: "播客", talk: "演讲", track: "信息" };
  const TAG_REVIEW_MIN = 3;   // 少于这么多篇不写综述
  const KIND_TEXT = { tech: "技术和方法", org: "公司、产品、人物", biz: "产业、投资、社会" };

  let tags = [];          // 全部标签（min=1），篇数从多到少
  let aliases = {};
  let current = "";       // 选中的标签
  let shownWidth = 0;

  const el = (tag, props, ...kids) => { const e = Object.assign(document.createElement(tag), props); e.append(...kids); return e; };

  async function call(path, body) {
    const r = await fetch(API + path, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : undefined);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || `请求失败（${r.status}）`);
    return d;
  }

  // ---------------------------------------------------------------- 词云
  const ctx = document.createElement("canvas").getContext("2d");
  function measure(text, size, weight) {
    ctx.font = `${weight} ${size}px ${getComputedStyle($("cloud")).fontFamily}`;
    return ctx.measureText(text).width;
  }

  function drawCloud() {
    const box = $("cloud");
    const width = box.clientWidth;
    if (!width) return;   // 页签没打开时宽度是 0，打开时 ResizeObserver 会再来
    shownWidth = width;
    const top = tags.filter((t) => t.count >= CLOUD_MIN).slice(0, MAX_WORDS);
    $("cloudEmpty").hidden = top.length > 0;
    const lo = Math.sqrt(top.length ? top[top.length - 1].count : 0), hi = Math.sqrt(top.length ? top[0].count : 0);
    const words = top.map((t, i) => ({
      text: t.tag,
      size: hi > lo ? SIZE_MIN + (SIZE_MAX - SIZE_MIN) * (Math.sqrt(t.count) - lo) / (hi - lo) : (SIZE_MIN + SIZE_MAX) / 2,
      weight: i < Math.ceil(top.length / 8) ? 500 : 400,
    }));
    const { items, height } = window.SparkCloud.layout(words, width, measure);
    const byTag = new Map(top.map((t, i) => [t.tag, { ...t, rank: i }]));
    box.style.height = height + "px";
    box.replaceChildren(...items.map((it) => {
      const t = byTag.get(it.text);
      const b = el("button", { type: "button", className: "cw", textContent: it.text });
      b.dataset.kind = KIND_TEXT[t.kind] ? t.kind : "tech";
      b.dataset.tier = String(Math.floor(t.rank * 3 / top.length) + 1);
      b.dataset.tag = it.text;
      b.setAttribute("aria-label", `${t.tag}，${t.count} 篇`);
      b.setAttribute("aria-pressed", String(it.text === current));
      Object.assign(b.style, { left: it.left + "px", top: it.top + "px", width: it.w + "px", height: it.h + "px",
                               fontSize: it.size + "px", fontWeight: it.weight });
      b.addEventListener("click", () => openTag(t.tag));
      return b;
    }));
  }
  new ResizeObserver(() => { if ($("cloud").clientWidth !== shownWidth) drawCloud(); }).observe($("cloud"));

  // ---------------------------------------------------------------- 全部标签
  function drawList() {
    const q = $("tagFilter").value.trim().toLowerCase();
    const rows = tags.filter((t) => !q || t.tag.toLowerCase().includes(q));
    $("tagList").replaceChildren(...rows.map((t) => {
      const b = el("button", { type: "button", className: "tag-row" }, el("span", { textContent: t.tag }), el("small", { textContent: `${t.count} 篇` }));
      b.dataset.tag = t.tag;
      b.setAttribute("aria-pressed", String(t.tag === current));
      b.addEventListener("click", () => openTag(t.tag));
      return el("li", {}, b);
    }));
    $("tagListEmpty").hidden = rows.length > 0;
    $("tagCount").textContent = tags.length ? `共 ${tags.length} 个，按篇数从多到少` : "";
    $("tagNames").replaceChildren(...tags.map((t) => el("option", { value: t.tag })));
  }
  $("tagFilter").addEventListener("input", drawList);

  // ---------------------------------------------------------------- 一个标签下的文章
  function markCurrent() {
    document.querySelectorAll(".cw, .tag-row").forEach((b) => {
      b.setAttribute("aria-pressed", String(b.dataset.tag === current));
    });
  }

  async function openTag(tag, quiet) {
    current = tag;
    markCurrent();
    $("itemsHint").hidden = true;
    $("itemsBody").hidden = false;
    $("itemsTitle").textContent = tag;
    $("tagReview").hidden = true;
    $("tagDiscuss").hidden = true;
    if (!quiet) { $("opMsg").textContent = ""; $("opMsg").className = "hint"; $("mergeForm").hidden = $("kindForm").hidden = true; }
    const info = tags.find((t) => t.tag === tag);
    $("kindSelect").value = info && KIND_TEXT[info.kind] ? info.kind : "tech";
    try {
      const d = await call(`/items?tag=${encodeURIComponent(tag)}`);
      if (current !== tag) return;
      $("itemsCount").textContent = `${d.items.length} 篇，新的在前`;
      $("tagReview").hidden = d.items.length < TAG_REVIEW_MIN;
      $("tagDiscuss").hidden = d.items.length === 0;
      $("items").replaceChildren(...d.items.map((it) => {
        const a = el("a", { href: "/read/f/" + it.path.split("/").map(encodeURIComponent).join("/"), textContent: it.title || it.path });
        const meta = [it.source, it.date, TYPE_TEXT[it.type] || it.type].filter(Boolean).join("　");
        return el("li", {}, a, el("small", { textContent: meta }));
      }));
      if (window.matchMedia("(max-width: 760px)").matches && !quiet) $("itemsPanel").scrollIntoView({ block: "nearest" });
    } catch (e) {
      $("itemsCount").textContent = "";
      $("items").replaceChildren(el("li", { className: "hint err", textContent: e.message }));
    }
  }

  // ---------------------------------------------------------------- 合并、改类别、撤销
  function say(text, err) { $("opMsg").textContent = text; $("opMsg").className = err ? "hint err" : "hint"; }

  async function refresh() {
    const [t, a] = await Promise.all([call("?min=1"), call("/aliases")]);
    tags = t.tags; aliases = a.aliases;
    drawList(); drawCloud(); drawAliases();
  }

  function drawAliases() {
    const rows = Object.entries(aliases).sort((x, y) => x[1].localeCompare(y[1], "zh") || x[0].localeCompare(y[0], "zh"));
    $("aliasEmpty").hidden = rows.length > 0;
    $("aliasList").replaceChildren(...rows.map(([src, dst]) => {
      const b = el("button", { type: "button", className: "link-btn", textContent: "撤销" });
      b.setAttribute("aria-label", `撤销「${src} → ${dst}」`);
      b.addEventListener("click", async () => {
        try { await call("/alias", { src, dst: "" }); await refresh(); if (current) openTag(current, true); } catch (e) { $("aliasMsg").textContent = e.message; }
      });
      return el("li", {}, el("span", { textContent: `${src} → ${dst}` }), b);
    }));
  }

  $("mergeOpen").addEventListener("click", () => { $("kindForm").hidden = true; $("mergeForm").hidden = !$("mergeForm").hidden; if (!$("mergeForm").hidden) $("mergeTo").focus(); });
  $("kindOpen").addEventListener("click", () => { $("mergeForm").hidden = true; $("kindForm").hidden = !$("kindForm").hidden; if (!$("kindForm").hidden) $("kindSelect").focus(); });
  $("mergeCancel").addEventListener("click", () => { $("mergeForm").hidden = true; });
  $("kindCancel").addEventListener("click", () => { $("kindForm").hidden = true; });

  // 写综述：走复盘页的生成流程（app.js 的 SparkReview），进度和结果显示在这一行
  $("tagReview").addEventListener("click", () => {
    $("tagReview").disabled = true;
    window.SparkReview.start({ kind: "tag", tag: current }, {
      stage: (text) => say(text),
      end: () => { $("tagReview").disabled = false; },
      fail: (text) => say(text, true),
      ok: (res) => { $("opMsg").className = "hint"; $("opMsg").replaceChildren("综述写好了：", el("a", { href: res.url, textContent: res.rel })); },
    });
  });

  // 讨论：切到讨论页，范围限定在这个标签
  $("tagDiscuss").addEventListener("click", () => window.SparkDiscuss.open(current));

  $("mergeForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const dst = $("mergeTo").value.trim();
    if (!dst) { say("先填要并入的标签", true); return; }
    const src = current;
    try {
      await call("/alias", { src, dst });
      $("mergeForm").hidden = true; $("mergeTo").value = "";
      await refresh();
      await openTag(dst);
      say(`已把「${src}」并入「${dst}」。`);
    } catch (e) { say(e.message, true); }
  });

  $("kindForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      await call("/kind", { tag: current, kind: $("kindSelect").value });
      $("kindForm").hidden = true;
      await refresh();
      say(`类别改成「${KIND_TEXT[$("kindSelect").value]}」了。`);
      markCurrent();
    } catch (e) { say(e.message, true); }
  });

  // ---------------------------------------------------------------- 和智能体一起整理（core/tag_organize.py）
  // 对话存在服务端（设置目录）；指令卡片每次都由服务端按存下的指令重新筛好再给，这里只显示、勾选、点按钮
  let chatId = "";
  let chatList = [];
  const ACTION_TEXT = { add_tag: "加标签", remove_tag: "去标签", merge: "合并标签", query: "筛出来看看", fold: "折叠成一组", delete_rule: "删掉规则" };
  const RULE_ACTION = (a) => a === "fold" || a === "delete_rule";
  const STATUS_TEXT = { applied: "已执行", undone: "已撤销", dismissed: "不要了" };
  const orgSay = (text, err) => { $("orgMsg").textContent = text; $("orgMsg").className = err ? "hint err" : "hint"; };
  const when = (t) => t ? new Date(t * 1000).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "";

  function itemMeta(it) { return [it.source, it.date, TYPE_TEXT[it.type] || it.type].filter(Boolean).join("　"); }

  function itemList(items, checkable) {
    return el("ul", { className: "picks" }, ...items.map((it) => {
      const title = el("span", { textContent: it.title || it.path });
      const meta = el("small", { textContent: itemMeta(it) + (it.reason ? `　${it.reason}` : "") });
      if (!checkable) return el("li", {}, el("label", {}, title, meta));
      const box = el("input", { type: "checkbox", checked: true });
      box.dataset.path = it.path;
      return el("li", {}, el("label", {}, box, title, meta));
    }));
  }

  async function orgPost(path, body) {
    orgSay("");
    try { return await call("/organize/" + path, body); } catch (e) { orgSay(e.message, true); return null; }
  }

  function planCard(p) {
    const card = el("div", { className: "org-card" });
    const pv = p.preview;
    if (!pv) {
      card.append(el("p", { className: "hint err", textContent: p.error || "这条没有采用" }));
      if (p.raw) card.append(el("small", { className: "hint", textContent: p.raw }));
      return card;
    }
    const head = pv.action === "merge" ? `${ACTION_TEXT.merge}：并到「${pv.dst}」` : pv.action === "query" ? ACTION_TEXT.query
      : RULE_ACTION(pv.action) ? `${ACTION_TEXT[pv.action]}「${pv.name}」` : `${ACTION_TEXT[pv.action]}「${pv.tag}」`;
    card.append(el("h3", { textContent: head }));
    if (RULE_ACTION(pv.action)) {
      card.append(el("p", { className: "hint", textContent: `条件：${pv.conditions}。现在命中 ${pv.matched} 篇` +
        (pv.action === "fold" ? "，以后新进来的命中了也自动归进这一组。只改列表里的显示，不改文章。" : "。删掉以后这些文章在列表里不再折叠。") }));
      if (pv.exists) card.append(el("p", { className: "hint err", textContent: `已经有一条条件一样的规则：「${pv.exists.name}」。` }));
    } else if (pv.action === "merge") {
      const srcs = pv.srcs.map((s) => `「${s.tag}」${s.count} 篇` + (s.via ? `（现在算在「${s.via}」下）` : "")).join("、");
      card.append(el("p", { className: "hint", textContent: `${srcs} → 「${pv.dst}」${pv.dst_count} 篇，合并后共 ${pv.total} 篇。合并只记在对照表里，不改原文。` }));
    } else {
      card.append(el("p", { className: "hint", textContent: `条件：${pv.conditions}。命中 ${pv.matched} 篇` +
        (pv.action === "query" ? (pv.items.length < pv.matched ? `，列出前 ${pv.items.length} 篇。` : "。") :
          `，要改 ${pv.items.length} 篇，已经是这样 ${pv.unchanged} 篇，跳过 ${pv.skipped.length} 篇。`) }));
    }
    if (pv.new_tag) card.append(el("p", { className: "hint", textContent: `「${pv.action === "merge" ? pv.dst : pv.tag}」是新标签。` }));
    const pending = p.status === "pending" || p.status === "undone";
    if (pv.suggest && pv.suggest.length && p.status === "pending") {
      card.append(el("p", { className: "hint" }, "已有相近的标签：", ...pv.suggest.flatMap((s, i) => {
        const b = el("button", { type: "button", className: "link-btn", textContent: `改用「${s.tag}」` });
        b.addEventListener("click", async () => { const d = await orgPost("use_tag", { chat_id: chatId, plan_id: p.id, tag: s.tag }); if (d) drawChat(d.chat); });
        return [i ? "；" : "", `${s.tag}（${s.count} 篇）`, b];
      })));
    }
    const listed = pv.action === "query" || RULE_ACTION(pv.action) ? itemList(pv.items, false) : pv.action === "merge" ? null : itemList(pv.items, pending);
    if (listed && pv.items.length) card.append(listed);
    if (pv.skipped && pv.skipped.length) {
      card.append(el("details", {}, el("summary", { className: "hint", textContent: `跳过的 ${pv.skipped.length} 篇` }), itemList(pv.skipped, false)));
    }
    const row = el("div", { className: "row-btns" });
    const note = el("span", { className: "hint", role: "status" });
    if (STATUS_TEXT[p.status]) note.textContent = STATUS_TEXT[p.status] + (p.status === "applied" && p.changed != null && !RULE_ACTION(pv.action) ? `，改了 ${p.changed} 处` : "") + (p.op_missing ? "（操作记录里已经没有这次了，不能撤销）" : "");
    if (pv.action !== "query" && pending && (pv.action === "merge" || RULE_ACTION(pv.action) || pv.items.length)) {
      const run = el("button", { type: "button", className: "plain", textContent: "执行" });
      run.addEventListener("click", async () => {
        const paths = listed ? [...listed.querySelectorAll("input[type=checkbox]")].filter((b) => b.checked).map((b) => b.dataset.path) : [];
        if (pv.action !== "merge" && !RULE_ACTION(pv.action) && !paths.length) { note.textContent = "一篇都没勾"; return; }
        run.disabled = true;
        const d = await orgPost("apply", { chat_id: chatId, plan_id: p.id, paths });
        if (!d) { run.disabled = false; return; }
        drawChat(d.chat);
        const r = d.result;
        if (r.rule) { orgSay((pv.action === "fold" ? `存好了折叠规则「${pv.name}」。` : `删掉了规则「${pv.name}」。`) + (r.warning || ""), !!r.warning); await loadRules(); return; }
        orgSay(r.changed.length ? `改好了 ${r.changed.length} 处` + (r.skipped.length ? `，跳过 ${r.skipped.length} 篇` : "") + "。" + (r.warning ? r.warning : "")
          : "没有要改的：" + (r.skipped.map((s) => s.reason).filter(Boolean)[0] || "已经是这样了"), !r.changed.length || !!r.warning);
        await refresh(); if (current) openTag(current, true);
      });
      row.append(run);
    }
    if (p.status === "pending" && pv.action !== "query") {
      const no = el("button", { type: "button", className: "plain", textContent: "不要这条" });
      no.addEventListener("click", async () => { const d = await orgPost("dismiss", { chat_id: chatId, plan_id: p.id }); if (d) drawChat(d.chat); });
      row.append(no);
    }
    if (p.status === "applied" && !p.op_missing) {
      const undo = el("button", { type: "button", className: "plain", textContent: "撤销" });
      undo.addEventListener("click", async () => {
        undo.disabled = true;
        const d = await orgPost("undo", { chat_id: chatId, plan_id: p.id });
        if (!d) { undo.disabled = false; return; }
        drawChat(d.chat);
        if (RULE_ACTION(pv.action)) await loadRules();
        orgSay(`撤销了 ${d.result.restored.length} 处` + (d.result.skipped.length ? `，${d.result.skipped.length} 处后来又改过、没动` : "") + "。");
        await refresh(); if (current) openTag(current, true);
      });
      row.append(undo);
    }
    row.append(note);
    card.append(row);
    return card;
  }

  // ---------------------------------------------------------------- 已有的折叠规则（core/organize_rules）
  async function loadRules() {
    let rules = [];
    try {
      const resp = await fetch(RULES_API);
      if (!resp.ok) throw new Error(String(resp.status));
      rules = (await resp.json()).rules || [];
    } catch (e) { $("ruleList").replaceChildren(); return; }
    $("ruleEmpty").hidden = rules.length > 0;
    $("ruleList").replaceChildren(...rules.map((r) => {
      const del = el("button", { type: "button", className: "link-btn", textContent: "删除" });
      del.setAttribute("aria-label", `删除折叠规则「${r.name}」`);
      del.addEventListener("click", async () => {
        if (!window.confirm(`删掉折叠规则「${r.name}」？这些文章在列表里不再折叠，文章本身不受影响。`)) return;
        const resp = await fetch(RULES_API + "/" + r.id, { method: "DELETE" });
        const d = await resp.json().catch(() => ({}));
        if (!resp.ok) { orgSay(d.error || `删除失败（${resp.status}）`, true); return; }
        orgSay(`删掉了规则「${r.name}」。`);
        loadRules();
      });
      return el("li", {}, el("span", { textContent: `${r.name}　` }), el("small", { className: "hint", textContent: r.conditions + "　" }), del);
    }));
  }

  function drawChat(chat) {
    chatId = chat ? chat.id : "";
    $("orgLog").replaceChildren(...(chat ? chat.messages : []).map((m) => {
      const turn = el("div", { className: "chat-turn" });
      if (m.role === "user") turn.append(el("p", { className: "chat-q", textContent: m.text }));
      else {
        turn.append(el("p", { className: "chat-a", textContent: m.text }));
        (m.plans || []).forEach((p) => turn.append(planCard(p)));
      }
      return turn;
    }));
    $("orgClear").hidden = !chatId;
    $("orgChats").value = chatId;
  }

  async function loadChats(openId) {
    try {
      chatList = (await call("/organize/chats")).chats;
    } catch (e) { orgSay(e.message, true); return; }
    $("orgChats").replaceChildren(el("option", { value: "", textContent: "以前的对话" }),
      ...chatList.map((c) => el("option", { value: c.id, textContent: `${when(c.updated_at)}　${c.title || "（空）"}` })));
    $("orgChats").hidden = chatList.length === 0;
    $("orgClearAll").hidden = chatList.length === 0;
    const id = openId === undefined ? (chatList[0] && chatList[0].id) : openId;
    if (!id) { drawChat(null); return; }
    try { drawChat(await call(`/organize/chats/${id}`)); } catch (e) { orgSay(e.message, true); drawChat(null); }
  }

  $("orgChats").addEventListener("change", () => { if ($("orgChats").value) loadChats($("orgChats").value); });
  $("orgNew").addEventListener("click", () => { drawChat(null); orgSay(""); $("orgInput").focus(); });
  $("orgClear").addEventListener("click", async () => {
    if (!chatId || !window.confirm("清除这段对话？清除后找不回来；已经执行的改动不受影响。")) return;
    if (await orgPost("clear", { chat_id: chatId })) loadChats();
  });
  $("orgClearAll").addEventListener("click", async () => {
    if (!window.confirm("清除全部对话？清除后找不回来；已经执行的改动不受影响。")) return;
    if (await orgPost("clear", { all: true })) loadChats();
  });
  $("orgForm").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = $("orgInput").value.trim();
    if (!text) return;
    $("orgSend").disabled = $("orgInput").disabled = true;
    orgSay("智能体在想……");
    const body = chatId ? { text, chat_id: chatId } : { text };
    const d = await orgPost("chat", body);
    $("orgSend").disabled = $("orgInput").disabled = false;
    if (!d) return;
    $("orgInput").value = "";
    orgSay("");
    await loadChats(d.id);
  });
  $("orgInput").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) { ev.preventDefault(); $("orgForm").requestSubmit(); }
  });

  // ---------------------------------------------------------------- 入口
  let loaded = false;
  window.SparkTopics = {
    async show() {
      if (loaded) { drawCloud(); return; }
      loaded = true;
      try { await refresh(); } catch (e) { loaded = false; $("cloudNote").textContent = `标签拿不到：${e.message}`; $("cloudNote").className = "hint err"; }
      loadChats();
      loadRules();
    },
  };
})();

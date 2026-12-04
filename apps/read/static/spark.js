// 和智能体对话的页面（/read/spark，Mac 的浮层加载它）。接口同复盘页「主题」里的整理对话：/read/api/tags/organize/*
// （core/tag_organize.py）；卡片的画法照 apps/review/static/topics.js 的 planCard（那边是复盘页里的一栏，这边是单独一页，
// 两份分开维护，改一边时对一下另一边）。名字从 /read/api/agent 来，能改名；界面上提到它的地方都用当前名字。
//
// 告诉 Mac 外壳（有 window.webkit.messageHandlers.sparkAgent 时才发，浏览器里打开不发）：
//   {type: "name", name}     改了名字：工具栏按钮跟着换；
//   {type: "rules"}          存、删、撤销了折叠规则：列表要重新取 /read/api/items 再折叠；
//   {type: "tags"}           加、去、撤销了标签：标签相关的显示要重取；
//   {type: "open", url}      点了卡片里的一篇：外壳在阅读栏打开这个地址（不在浮层里打开）。
//   {type: "close"}          点了右上角的关闭：外壳收起浮层（浏览器里没有外壳，这个按钮不显示）。
// 外壳调用：SparkAgent.refresh()（每次打开浮层）、SparkAgent.focus()（打开后把光标放进输入框）。
// Esc 分层：改名时只取消改名、菜单开着时只收菜单（preventDefault，外壳注入的 Esc 脚本就不再收浮层）。
(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const BASE = ($("spark") && $("spark").dataset.base) || "/read";
  const API = BASE + "/api/tags/organize";
  const AGENT_API = BASE + "/api/agent";
  const TYPE_TEXT = { clip: "剪藏", paper: "论文", episode: "播客", talk: "演讲", track: "信息" };
  const ACTION_TEXT = { add_tag: "加标签", remove_tag: "去标签", merge: "合并标签", query: "筛出来看看", fold: "折叠成一组", delete_rule: "删掉规则" };
  const RULE_ACTION = (a) => a === "fold" || a === "delete_rule";

  let name = $("spark-name").textContent;
  let chatId = "";
  let chatList = [];

  const el = (tag, props, ...kids) => { const e = Object.assign(document.createElement(tag), props || {}); e.append(...kids); return e; };
  const say = (text, err) => { $("spark-msg").textContent = text || ""; $("spark-msg").className = err ? "hint err" : "hint"; };
  const when = (t) => t ? new Date(t * 1000).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "";

  function tellShell(msg) {
    try {
      const h = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.sparkAgent;
      if (h) { h.postMessage(msg); return true; }
    } catch (e) { /* 不在 Mac 外壳里 */ }
    return false;
  }

  // 出错不给看状态码（设计文档 3.7）：连不上、服务没给原因的，换成说清楚下一步的话；服务给了原因的照原样
  const NET_ERR = "连不上本机服务。窗口底部的状态里可以重新启动。";
  const GENERIC_ERR = "这一步没做成。再试一次；还不行就重启本机服务。";
  async function call(path, body, method, signal) {
    const opts = body ? { method: method || "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {};
    if (signal) opts.signal = signal;
    let r;
    try { r = await fetch(path, opts); } catch (e) { if (e.name === "AbortError") throw e; throw new Error(NET_ERR); }
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || GENERIC_ERR);
    return d;
  }
  const friendly = (e) => (e && e.message) || GENERIC_ERR;

  async function post(path, body) {
    say("");
    try { return await call(API + "/" + path, body); } catch (e) { say(e.message, true); return null; }
  }

  // ---------------------------------------------------------------- 名字
  function showName(n) {
    name = n;
    $("spark-name").textContent = n;
    document.title = `${n} — Spark`;
    $("spark-name-btn").setAttribute("aria-label", `${n}：点开改名`);
    $("spark-input").placeholder = `跟 ${n} 说要怎么整理，比如：把 a16z 的投资短讯折叠起来`;
    $("spark-input").setAttribute("aria-label", `跟${n}说`);
  }

  function startRename() {
    closeMenus();
    $("spark-name-pop").hidden = true;
    $("spark-rename-form").hidden = false;
    $("spark-name-input").value = name;
    $("spark-name-input").focus();
    $("spark-name-input").select();
  }
  function endRename() {
    $("spark-rename-form").hidden = true;
    $("spark-name-pop").hidden = false;
    $("spark-name-btn").focus();
  }
  $("spark-rename").addEventListener("click", startRename);
  $("spark-rename-cancel").addEventListener("click", endRename);
  $("spark-name-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { ev.preventDefault(); endRename(); }
  });
  $("spark-rename-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      const d = await call(AGENT_API, { name: $("spark-name-input").value }, "PUT");
      showName(d.name);
      if (!chatId) drawChat(null);   // 空对话那句提示里有名字
      endRename();
      say(`以后叫我「${d.name}」。`);
      tellShell({ type: "name", name: d.name });
    } catch (e) { say(e.message, true); }
  });

  // ---------------------------------------------------------------- 卡片
  function itemMeta(it) { return [it.source, it.date, TYPE_TEXT[it.type] || it.type].filter(Boolean).join("　"); }

  function itemTitle(it) {
    if (!it.path) return el("span", { textContent: it.title || "" });
    const href = `${BASE}/f/${it.path.split("/").map(encodeURIComponent).join("/")}`;
    const a = el("a", { href, textContent: it.title || it.path });
    a.addEventListener("click", (ev) => { if (tellShell({ type: "open", url: href })) ev.preventDefault(); });
    return a;
  }

  function itemList(items, checkable) {
    return el("ul", { className: "picks" }, ...items.map((it) => {
      const meta = el("small", { textContent: itemMeta(it) + (it.reason ? `　${it.reason}` : "") });
      if (!checkable) return el("li", {}, el("label", {}, itemTitle(it), meta));
      const box = el("input", { type: "checkbox", checked: true });
      box.dataset.path = it.path;
      return el("li", {}, el("label", {}, box, el("span", { textContent: it.title || it.path }), meta));
    }));
  }

  // 卡片的结果写在卡片自己的按钮行（3.6）：执行、撤销后整段对话会重画，这里按 plan id 记住要补的那句
  const flash = {};
  const SHOW_MAX = 6;   // 只看不勾的篇目最多列几篇，其余收进「还有 N 篇」

  function cappedList(items) {
    if (items.length <= SHOW_MAX) return [itemList(items, false)];
    return [itemList(items.slice(0, SHOW_MAX), false),
      el("details", { className: "more" }, el("summary", { className: "hint", textContent: `还有 ${items.length - SHOW_MAX} 篇` }),
        itemList(items.slice(SHOW_MAX), false))];
  }

  function describe(pv) {
    if (pv.action === "merge") {
      const srcs = pv.srcs.map((s) => `「${s.tag}」${s.count} 篇` + (s.via ? `（现在算在「${s.via}」下）` : "")).join("、");
      return `${srcs} → 「${pv.dst}」${pv.dst_count} 篇，合并后共 ${pv.total} 篇。合并只记在对照表里，不改原文。`;
    }
    if (pv.action === "fold") return `${pv.plain}。以后新进来的也会自动归进这一组。只改列表显示，不改文章。`;
    if (pv.action === "delete_rule") return `${pv.plain}，现在折叠在这一组里。删掉规则以后，它们在列表里不再折叠。`;
    if (pv.action === "query") return `${pv.plain}。` + (pv.items.length < pv.matched ? `下面列出前 ${pv.items.length} 篇。` : "");
    const counts = [pv.items.length && `要改 ${pv.items.length} 篇`, pv.unchanged && `已经是这样 ${pv.unchanged} 篇`,
      pv.skipped.length && `跳过 ${pv.skipped.length} 篇`].filter(Boolean);
    return `${pv.plain}。` + (counts.length ? counts.join("，") + "。" : "");
  }

  // 已执行的卡片上那句话（同手机的写法，见设计文档 3.6 的状态表）
  function doneText(p, pv) {
    const n = p.changed != null ? p.changed : pv.items.length;
    return "✓ " + ({ fold: `已折叠 ${pv.matched} 篇`, delete_rule: "已删掉规则", merge: "已合并",
      add_tag: `加好了 ${n} 篇`, remove_tag: `去掉了 ${n} 篇的标签` }[pv.action] || "已执行");
  }

  function planCard(p) {
    const pv = p.preview;
    const card = el("div", { className: "org-card" + (p.status === "dismissed" ? " dim" : "") });
    if (!pv) {
      card.append(el("p", { className: "hint err", textContent: p.error || "这条没有采用" }));
      if (p.raw) card.append(el("small", { className: "hint", textContent: p.raw }));
      return card;
    }
    const head = pv.action === "merge" ? `${ACTION_TEXT.merge}：并到「${pv.dst}」` : pv.action === "query" ? ACTION_TEXT.query
      : RULE_ACTION(pv.action) ? `${ACTION_TEXT[pv.action]}「${pv.name}」` : `${ACTION_TEXT[pv.action]}「${pv.tag}」`;
    card.append(el("h3", { textContent: head }));
    const desc = el("p", { className: "desc", textContent: describe(pv) });
    if (pv.conditions) desc.title = `条件：${pv.conditions}`;
    card.append(desc);
    if (pv.action === "fold" && pv.exists && p.status === "pending") {
      card.append(el("p", { className: "hint err", textContent: `已经有一条条件一样的规则：「${pv.exists.name}」。` }));
    }
    if (pv.new_tag) card.append(el("p", { className: "hint", textContent: `「${pv.action === "merge" ? pv.dst : pv.tag}」是新标签。` }));
    const pending = p.status === "pending" || p.status === "undone";
    const note = el("span", { className: "note", role: "status" });
    const act = async (path, body) => {
      try { return await call(API + "/" + path, body); } catch (e) {
        note.textContent = friendly(e);
        note.className = "note err";
        return null;
      }
    };
    if (pv.suggest && pv.suggest.length && p.status === "pending") {
      card.append(el("p", { className: "hint" }, "已有相近的标签：", ...pv.suggest.flatMap((s, i) => {
        const b = el("button", { type: "button", className: "link-btn", textContent: `改用「${s.tag}」` });
        b.addEventListener("click", async () => { const d = await act("use_tag", { chat_id: chatId, plan_id: p.id, tag: s.tag }); if (d) drawChat(d.chat, true); });
        return [i ? "；" : "", `${s.tag}（${s.count} 篇）`, b];
      })));
    }
    // 要勾的（加、去标签还没执行）全列出来逐篇勾；其余最多列 6 篇
    const checkable = pending && (pv.action === "add_tag" || pv.action === "remove_tag");
    let boxes = null;
    if (pv.action !== "merge" && pv.items.length) {
      if (checkable) { boxes = itemList(pv.items, true); card.append(boxes); } else card.append(...cappedList(pv.items));
    }
    if (pv.skipped && pv.skipped.length) {
      card.append(el("details", { className: "more" }, el("summary", { className: "hint", textContent: `跳过的 ${pv.skipped.length} 篇` }), itemList(pv.skipped, false)));
    }

    const row = el("div", { className: "row-btns" });
    const btn = (text, cls, fn) => {
      const b = el("button", { type: "button", className: "btn" + (cls ? " " + cls : ""), textContent: text });
      b.addEventListener("click", async () => { b.disabled = true; if (!(await fn())) b.disabled = false; });
      row.append(b);
      return b;
    };
    if (p.status === "applied") {
      note.textContent = doneText(p, pv) + (p.op_missing ? "。操作记录里已经没有这次了，不能撤销。" : "");
      note.className = "note done";
      row.append(note);
    }
    if (pv.action !== "query" && pending && (pv.action === "merge" || RULE_ACTION(pv.action) || pv.items.length)) {
      btn("执行", "primary", async () => {
        const paths = boxes ? [...boxes.querySelectorAll("input[type=checkbox]")].filter((b) => b.checked).map((b) => b.dataset.path) : [];
        if (boxes && !paths.length) { note.textContent = "一篇都没勾"; note.className = "note err"; return false; }
        const d = await act("apply", { chat_id: chatId, plan_id: p.id, paths });
        if (!d) return false;
        const r = d.result;
        const extra = [r.skipped && r.skipped.length ? `跳过 ${r.skipped.length} 篇` : "", r.warning || ""].filter(Boolean).join("。");
        if (extra) flash[p.id] = { text: extra, err: !!r.warning };
        if (r.rule) tellShell({ type: "rules" }); else if (r.changed && r.changed.length) tellShell({ type: "tags" });
        drawChat(d.chat, true);
        return true;
      });
    }
    if (p.status === "applied" && pv.action === "fold" && pv.exists) {
      const href = `${BASE}/fold/${encodeURIComponent(pv.exists.id)}`;
      btn("打开这一组", "", async () => { if (!tellShell({ type: "open", url: href })) location.href = href; return false; });
    }
    if (p.status === "pending" && pv.action !== "query") {
      btn("不要这条", "quiet", async () => {
        const d = await act("dismiss", { chat_id: chatId, plan_id: p.id });
        if (d) drawChat(d.chat, true);
        return !!d;
      });
    }
    if (p.status === "applied" && !p.op_missing) {
      btn("撤销", "quiet", async () => {
        const d = await act("undo", { chat_id: chatId, plan_id: p.id });
        if (!d) return false;
        const kept = d.result.skipped.length;
        if (kept) flash[p.id] = { text: `${kept} 处后来又改过，没有撤回`, err: true };
        tellShell({ type: RULE_ACTION(pv.action) ? "rules" : "tags" });
        drawChat(d.chat, true);
        return true;
      });
    }
    if (p.status === "undone") { note.textContent = "已撤销"; note.className = "note"; }
    if (p.status === "dismissed") { note.textContent = "不要了"; note.className = "note"; }
    if (flash[p.id]) {
      const f = flash[p.id];
      delete flash[p.id];
      note.textContent = (note.textContent ? note.textContent + "。" : "") + f.text;
      if (f.err) note.className = "note err";
    }
    if (p.status !== "applied") row.append(note);
    card.append(row);
    return card;
  }

  // ---------------------------------------------------------------- 对话
  // 新对话的空状态：一句说明，加几条能点的建议句（点了只填进输入框，不发送）
  const SUGGESTIONS = ["把某个来源的短讯折叠起来", "给某个网站的剪藏加上标签", "看看哪些文章没有标签"];

  function emptyState() {
    const tips = el("ul", { className: "spark-tips" }, ...SUGGESTIONS.map((t) => {
      const b = el("button", { type: "button", className: "spark-tip", textContent: t });
      b.addEventListener("click", () => {
        const box = $("spark-input");
        box.value = t;
        box.focus();
        box.setSelectionRange(t.length, t.length);
      });
      return el("li", {}, b);
    }));
    return el("div", { className: "spark-empty" },
      el("p", { textContent: `用一句话告诉 ${name} 怎么整理列表。它先列出要改哪几篇，你点「执行」才会改。` }),
      el("p", { className: "spark-tips-head", textContent: "可以这样说：" }), tips);
  }

  // keepScroll：同一段对话重画时留在原来的位置（浮层再打开时），否则滚到最后
  function drawChat(chat, keepScroll) {
    const sameChat = !!chat && chat.id === chatId;
    const top = $("spark-log").scrollTop;
    chatId = chat ? chat.id : "";
    const msgs = chat ? chat.messages : [];
    $("spark-log").replaceChildren(...(msgs.length ? msgs.map((m) => {
      if (m.role === "user") return el("p", { className: "q", textContent: m.text });
      const turn = el("div", {}, el("p", { className: "a", textContent: m.text }));
      (m.plans || []).forEach((p) => turn.append(planCard(p)));
      return turn;
    }) : [emptyState()]));
    drawHistory();
    $("spark-log").scrollTop = keepScroll && sameChat ? top : $("spark-log").scrollHeight;
  }

  // 「以前的对话」菜单：每行时间和第一句话，当前这段打勾；最下面隔一条线是「清除这段」（只在当前是一段旧对话时有）
  function drawHistory() {
    $("spark-hist-pop").hidden = chatList.length === 0;
    const items = chatList.map((c) => {
      const b = el("button", { type: "button", role: "menuitemradio", className: "hist" },
        el("span", { className: "when", textContent: when(c.updated_at) }),
        el("span", { className: "what", textContent: c.title || "（空）" }));
      b.setAttribute("aria-checked", String(c.id === chatId));
      b.addEventListener("click", () => { closeMenus(); loadChats(c.id); });
      return b;
    });
    if (chatId) {
      const clear = el("button", { type: "button", role: "menuitem", className: "danger", textContent: "清除这段" });
      clear.addEventListener("click", async () => {
        closeMenus();
        if (!window.confirm("清除这段对话？清除后找不回来；已经执行的改动不受影响。")) return;
        if (await post("clear", { chat_id: chatId })) { drawChat(null); loadChats(""); }
      });
      items.push(el("hr", { role: "separator" }), clear);
    }
    $("spark-hist-menu").replaceChildren(...items);
  }

  // openId：不给时留在当前这段（没有就是新对话）；给 "" 时开新对话
  async function loadChats(openId, keepScroll) {
    try {
      chatList = (await call(API + "/chats")).chats;
    } catch (e) { say(e.message, true); return; }
    const id = openId === undefined ? chatId : openId;
    if (!id) { drawChat(null); return; }
    try { drawChat(await call(`${API}/chats/${id}`), keepScroll); } catch (e) {
      drawChat(null);
      // 别的设备清掉了这段：直接开新对话并说一声；其他错误照原样显示
      say(/找不到这段对话/.test(e.message) ? "那段对话已经清除了，这是一段新对话。" : e.message, !/找不到这段对话/.test(e.message));
    }
  }

  // ---------------------------------------------------------------- 菜单（名字、以前的对话）
  const MENUS = [["spark-name-btn", "spark-name-menu"], ["spark-hist", "spark-hist-menu"]];
  function closeMenus(returnFocus) {
    MENUS.forEach(([b, m]) => {
      if ($(m).hidden) return;
      $(m).hidden = true;
      $(b).setAttribute("aria-expanded", "false");
      if (returnFocus) $(b).focus();
    });
  }
  function menuItems(m) { return [...$(m).querySelectorAll("[role^=menuitem]")]; }
  MENUS.forEach(([b, m]) => {
    $(b).addEventListener("click", (ev) => {
      ev.stopPropagation();
      const open = $(m).hidden;
      closeMenus();
      if (!open) return;
      $(m).hidden = false;
      $(b).setAttribute("aria-expanded", "true");
      const items = menuItems(m);
      (items.find((i) => i.getAttribute("aria-checked") === "true") || items[0] || $(b)).focus();
    });
    $(m).addEventListener("keydown", (ev) => {
      const items = menuItems(m);
      const i = items.indexOf(document.activeElement);
      if (ev.key === "ArrowDown") { ev.preventDefault(); items[(i + 1) % items.length].focus(); }
      else if (ev.key === "ArrowUp") { ev.preventDefault(); items[(i - 1 + items.length) % items.length].focus(); }
      else if (ev.key === "Tab") closeMenus();
    });
  });
  document.addEventListener("click", (ev) => { if (!ev.target.closest(".spark-pop")) closeMenus(); });
  // 先于外壳的 Esc 脚本登记：菜单开着时只收菜单
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && MENUS.some(([, m]) => !$(m).hidden)) { ev.preventDefault(); closeMenus(true); }
  });

  $("spark-new").addEventListener("click", () => { closeMenus(); drawChat(null); say(""); $("spark-input").focus(); });
  // 说话失败时在对话末尾加一条系统消息（不存进对话；下次重画就没了）。没配模型给「打开系统设置」，
  // 模型没回上来、回的格式不对给「再试一次」（输入框里那句还在，原样再发）
  function sysNote(e) {
    const msg = friendly(e);
    const box = el("div", { className: "spark-sys", role: "alert" });
    if (/没配好模型/.test(msg)) {
      box.append(el("p", { textContent: `还没设置模型，${name} 没法回答。` }));
      const b = el("button", { type: "button", className: "btn", textContent: "打开系统设置" });
      b.addEventListener("click", () => { if (!tellShell({ type: "settings" })) location.href = "/settings#h-ai"; });
      box.append(b);
    } else if (/正在跑别的任务/.test(msg)) {
      box.append(el("p", { textContent: "模型正在做别的任务（比如转写），做完再试。", title: msg }));
      const b = el("button", { type: "button", className: "btn", textContent: "再试一次" });
      b.addEventListener("click", () => { box.remove(); $("spark-form").requestSubmit(); });
      box.append(b);
    } else if (/^模型/.test(msg)) {
      // 调模型本身出错（模型没回上来）和回的格式不对分开说；前一句跟手机 AgentChat.swift 一样
      const failed = /^模型没回上来/.test(msg);
      box.append(el("p", { textContent: failed ? "模型这次没有正常回复，稍后再试一次。" : "这次没听懂，换个说法再试一次。", title: msg }));
      const b = el("button", { type: "button", className: "btn", textContent: "再试一次" });
      b.addEventListener("click", () => { box.remove(); $("spark-form").requestSubmit(); });
      box.append(b);
    } else {
      box.append(el("p", { textContent: msg }));
    }
    $("spark-log").append(box);
    $("spark-log").scrollTop = $("spark-log").scrollHeight;
  }

  // 等待（设计文档 3.5）：发出去的那句马上出现在对话里，下面一行「Spark 在想… 8 秒 停下」；
  // 过了 15 秒加一句「还在等模型回复」。停下：不等这一轮（服务端记下 turn，模型后来回的不记），那句标「已停下」，
  // 原话放回输入框。失败：那句拿掉，原话放回输入框，末尾加系统消息。
  const SLOW_SECONDS = 15;
  const newTurn = () => (window.crypto && crypto.randomUUID ? crypto.randomUUID() : "t-" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10));

  $("spark-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = $("spark-input").value.trim();
    if (!text) return;
    const log = $("spark-log");
    log.querySelectorAll(".spark-sys").forEach((n) => n.remove());
    if (!chatId) log.replaceChildren();   // 新对话：先拿掉说明和建议句
    const turn = newTurn();
    const ctl = new AbortController();
    const mine = el("p", { className: "q", textContent: text });
    const secs = el("span", { className: "secs", textContent: "0 秒" });
    const slow = el("span", { className: "slow" });
    const stop = el("button", { type: "button", className: "btn quiet", textContent: "停下" });
    const wait = el("div", { className: "spark-wait", role: "status" }, el("span", { textContent: `${name} 在想…` }), secs, slow, stop);
    log.append(mine, wait);
    log.scrollTop = log.scrollHeight;
    $("spark-input").value = "";
    $("spark-send").disabled = $("spark-input").disabled = true;
    say("");
    const started = Date.now();
    const tick = setInterval(() => {
      const n = Math.floor((Date.now() - started) / 1000);
      secs.textContent = `${n} 秒`;
      if (n >= SLOW_SECONDS && !slow.textContent) slow.textContent = "还在等模型回复";
    }, 1000);
    let stopped = false;
    stop.addEventListener("click", () => {
      stopped = true;
      ctl.abort();
      call(API + "/stop", { turn }).catch(() => {});
    });
    let d = null, err = null;
    try { d = await call(API + "/chat", chatId ? { text, chat_id: chatId, turn } : { text, turn }, "POST", ctl.signal); } catch (e) { err = e; }
    clearInterval(tick);
    wait.remove();
    $("spark-send").disabled = $("spark-input").disabled = false;
    if (d) {
      await loadChats(d.id);
    } else {
      $("spark-input").value = text;
      if (stopped) mine.append(el("span", { className: "tag", textContent: "已停下" }));
      else { mine.remove(); sysNote(err); }
      if (!chatId && !log.children.length) drawChat(null);
    }
    $("spark-input").focus();
  });
  $("spark-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); $("spark-form").requestSubmit(); }
  });

  // 外壳在浮层打开时可以调 SparkAgent.refresh() 重读名字和对话（别的设备改了名字）
  window.SparkAgent = {
    async refresh() {
      try { showName((await call(AGENT_API)).name); } catch (e) { /* 留着旧名字 */ }
      if (!chatId) drawChat(null);
      loadChats(undefined, true);
    },
    focus() {
      if ($("spark-rename-form").hidden) $("spark-input").focus();
    },
  };
  showName(name);
  drawChat(null);
  loadChats();
})();

// 设置页：读 /api/settings 渲染表单，保存时把整份表单 POST 回去。
// 服务端（core/settings.py）负责校验；这里只管显示每一项的来源和当前生效的值。
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const SOURCE_TEXT = { settings: "来自：设置", env: "来自：环境变量", default: "默认" };
  const FOLDER_NOTE = "改了不会移动已有的订阅、笔记或文件夹。";

  // 存储与输出
  const STORAGE = [
    { key: "storage.vault_root", label: "笔记库位置（Obsidian vault）",
      hint: "Spark 的产物默认写进这个库里的 Spark/ 文件夹，洞察分析从这里选笔记。" },
    { key: "storage.summit_output_dir", label: "会议整理的输出根目录",
      hint: "每场会议在下面建一个以会议名命名的文件夹。" + FOLDER_NOTE },
    { key: "storage.podcast_output_dir", label: "播客订阅：节目文件夹的上级目录",
      hint: "新订阅的节目在下面建一个以节目名命名的文件夹。" + FOLDER_NOTE },
    { key: "storage.track_output_dir", label: "信息：上级目录",
      hint: "新订阅放在它下面的「信息/订阅名/」里，简报在「Spark/报告/简报/」（旧库是「信息/简报/」）。" + FOLDER_NOTE },
    { key: "storage.notes_output_dir", label: "洞察分析：报告目录",
      hint: "报告和演示写到这里。阅读页只浏览笔记库里的 Spark/ 和 output/，放到库外的报告不会出现在阅读页里。" + FOLDER_NOTE },
  ];

  const LENGTH_TEXT = { short: "简洁", medium: "标准", long: "详细" };
  const SPEECH_TEXT = { bilingual: "中英文对照", separate: "中英文分开保存", zh: "中文", original: "保留原文" };

  function aiFields(d) {
    return [
      { key: "ai.backend", label: "默认后端", type: "select",
        options: [["", "按模块默认（Summit 系用 Anthropic API，洞察分析用本机 claude CLI）"]]
          .concat(d.backends.map((b) => [b.key, b.label])) },
      { key: "ai.summary_length", label: "单条小结篇幅（会议整理 / 播客订阅 / 信息订阅）", type: "select",
        options: [["", "默认（标准）"]].concat(d.summary_lengths.map((v) => [v, LENGTH_TEXT[v] || v])) },
      { key: "ai.agent_backend", label: "Spark 智能体用的后端", type: "select",
        options: [["", "默认（OpenRouter；没有 OpenRouter key 时用上面的默认后端）"]]
          .concat(d.backends.map((b) => [b.key, b.label])) },
      { key: "ai.agent_model", label: "Spark 智能体用的模型", placeholder: "google/gemini-3.8-flash",
        hint: "默认是 Gemini 3.8 Flash（比 Haiku 稳，比 Sonnet 便宜）。后端选 OpenRouter 时，可选下面预置的备选。留空用默认。" },
      { key: "ai.speech_lang_mode", label: "演讲稿语言", type: "select",
        options: [["", "默认（中英文对照）"]].concat(d.speech_lang_modes.map((v) => [v, SPEECH_TEXT[v] || v])) },
      { key: "ai.lang_prefs", label: "优先选的字幕语言",
        hint: "YouTube 字幕语言代码，例如 en、zh-Hans、ja。视频没有这种语言时仍按原来的规则挑。", placeholder: "en" },
      { key: "ai.max_transcript_chars", label: "单篇最多读取的字符数", type: "number",
        hint: "超长文字记录只读前面这么多字符再交给模型，0 表示不限制。留空则按模块默认（Summit 系 120000，洞察分析 10 万字）。" },
      { key: "ai.api_bases.ollama", label: "Ollama 地址", placeholder: "http://localhost:11434" },
      { key: "ai.api_bases.openai_compatible", label: "第三方 OpenAI 兼容 API 的 Base URL",
        placeholder: "https://api.example.com/v1", hint: "Key 仍然每次在任务里填写。" },
    ];
  }

  function getPath(obj, dotted) {
    return dotted.split(".").reduce((o, k) => (o == null ? undefined : o[k]), obj);
  }

  function setPath(obj, dotted, value) {
    const parts = dotted.split(".");
    let o = obj;
    parts.slice(0, -1).forEach((k) => { o = o[k] = o[k] || {}; });
    o[parts[parts.length - 1]] = value;
  }

  function idOf(key) { return "f-" + key.replace(/\./g, "-"); }

  function node(tag, attrs, text) {
    const el = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v === undefined || v === null || v === false) return;
      if (k === "className") el.className = v; else el.setAttribute(k, v === true ? "" : v);
    });
    if (text !== undefined) el.textContent = text;
    return el;
  }

  function renderField(spec, d) {
    const info = d.fields[spec.key] || { saved: getPath(d.settings, spec.key), source: "default" };
    const id = idOf(spec.key);
    const wrap = node("div", { className: "field" });
    const row = node("div", { className: "label-row" });
    row.append(node("label", { for: id }, spec.label));
    const badgeText = info.source === "env" ? `来自：环境变量 ${info.env_var}` : SOURCE_TEXT[info.source] || "默认";
    row.append(node("span", { className: `badge ${info.source}`, id: id + "-src" }, badgeText));
    wrap.append(row);

    let input;
    const describedBy = [id + "-src"];
    if (spec.type === "select") {
      input = node("select", { id, name: spec.key });
      spec.options.forEach(([v, t]) => input.append(node("option", { value: v }, t)));
      input.value = info.saved || "";
    } else if (spec.type === "checkbox") {
      const boxWrap = node("label", { style: "display:flex;align-items:center;gap:8px;font-size:14px;cursor:pointer" });
      input = node("input", { id, name: spec.key, type: "checkbox" });
      input.checked = Boolean(info.saved);
      boxWrap.append(input, node("span", {}, spec.checkboxLabel || spec.label));
      wrap.append(boxWrap);
    } else {
      input = node("input", {
        id, name: spec.key, type: spec.type === "number" ? "number" : "text",
        min: spec.type === "number" ? "0" : null, step: spec.type === "number" ? "1" : null,
        inputmode: spec.type === "number" ? "numeric" : null,
        autocomplete: "off", spellcheck: "false",
        placeholder: spec.placeholder || (info.default ? `默认：${info.default}` : "留空用默认"),
      });
      input.value = info.saved === null || info.saved === undefined ? "" : String(info.saved);
    }
    if (spec.type !== "checkbox") wrap.append(input);

    if (spec.key.startsWith("storage.")) {
      const eff = node("div", { className: "hint effective", id: id + "-eff" });
      eff.append("当前生效：", node("code", {}, info.value || ""));
      wrap.append(eff);
      describedBy.push(id + "-eff");
    }
    if (info.source === "env") {
      const w = node("div", { className: "hint warn", id: id + "-env" },
        `环境变量 ${info.env_var} 正在覆盖这一项。在这里改了会保存，但要先去掉这个环境变量（重启 Spark）才会生效。`);
      wrap.append(w);
      describedBy.push(id + "-env");
    }
    if (spec.hint) {
      wrap.append(node("div", { className: "hint", id: id + "-hint" }, spec.hint));
      describedBy.push(id + "-hint");
    }
    const err = node("div", { className: "hint err hidden", id: id + "-err" });
    wrap.append(err);
    describedBy.push(id + "-err");
    input.setAttribute("aria-describedby", describedBy.join(" "));
    input.addEventListener("input", () => { $("status").textContent = ""; $("status").className = ""; });
    return wrap;
  }

  let fieldKeys = [];

  function render(d) {
    $("fileInfo").replaceChildren("设置文件：", node("code", {}, d.path),
      d.exists ? "" : "（还没有保存过，现在全部是默认值）");
    const notes = $("notes");
    notes.classList.toggle("hidden", !(d.notes && d.notes.length));
    notes.textContent = (d.notes || []).join("\n");

    fieldKeys = [];
    const storage = $("storageFields");
    storage.replaceChildren(...STORAGE.map((s) => { fieldKeys.push(s); return renderField(s, d); }));
    const ai = $("aiFields");
    ai.replaceChildren(...aiFields(d).map((s) => { fieldKeys.push(s); return renderField(s, d); }));
    const models = $("modelFields");
    models.replaceChildren(...d.backends.map((b) => {
      const s = { key: `ai.models.${b.key}`, label: b.label,
        placeholder: b.key === "cli" ? "例如 sonnet / opus（留空跟随 CLI 自己的设置）" : "留空用模块默认" };
      fieldKeys.push(s);
      return renderField(s, d);
    }));

    const overallModels = $("overallModelFields");
    overallModels.replaceChildren(...d.backends.map((b) => {
      const s = { key: `ai.overall_models.${b.key}`, label: b.label,
        placeholder: b.key === "cli" ? "例如 opus（留空和逐条用的一致）" : "留空和逐条用的一致" };
      fieldKeys.push(s);
      return renderField(s, d);
    }));

    const qualityModels = $("qualityModelFields");
    qualityModels.replaceChildren(...d.backends.map((b) => {
      const s = { key: `ai.quality_models.${b.key}`, label: b.label,
        placeholder: b.key === "cli" ? "例如 opus（留空和总结用的一致）" : "留空和总结用的一致" };
      fieldKeys.push(s);
      return renderField(s, d);
    }));
    attachModelCatalog();

    const asrSpecs = [
      { key: "asr.backend", label: "识别后端", type: "select",
        options: [["", "未配置（没有字幕的条目留在「等转写」）"]]
          .concat((d.asr_backends || []).map((b) => [b.key, b.label])) },
      { key: "asr.api_base", label: "识别服务地址",
        placeholder: "http://127.0.0.1:8765 或 https://api.groq.com/openai/v1",
        hint: "Qwen3-ASR 识别服务留空默认用 http://127.0.0.1:8765；通用音频转写 API 填服务商的基础地址（如 Groq / OpenAI）。" },
      { key: "asr.model", label: "识别模型名",
        placeholder: "例如 whisper-large-v3-turbo（只对通用音频转写 API 生效）",
        hint: "只对通用 /v1/audio/transcriptions 接口生效，必填。选 Qwen3-ASR 识别服务时这一项不生效：模型由启动服务时的 --model 参数决定。" },
      { key: "asr.allow_cloud_upload", label: "音频外发确认", type: "checkbox",
        checkboxLabel: "允许把音频发送到非本机的识别服务（上方填写的地址）",
        hint: "默认关闭。目标地址不是 localhost / 127.0.0.1 时，必须勾选此项才会把音频文件发出去。" },
      { key: "asr.auto_transcribe", label: "转写批次", type: "checkbox",
        checkboxLabel: "有等转写的条目时自动开始转写",
        hint: "默认关闭：没有字幕的条目先记成「等转写」，在 Summit 页「等转写」一栏点「开始转写」才识别。打开后，每次会议、节目或信息跟进的任务跑完，有等转写的条目就自动开始。" },
    ];
    asrSpecs.forEach((s) => fieldKeys.push(s));
    if ($("asrFields")) {
      $("asrFields").replaceChildren(...asrSpecs.map((s) => renderField(s, d)));
      // 选了 Qwen3-ASR 识别服务时提醒：模型不在这里选，启动服务时没加 --model 会用 0.6B 小模型
      const serverHint = node("div", { className: "hint warn hidden", id: "asr-server-hint" });
      serverHint.append("选 Qwen3-ASR 识别服务时：启动识别服务要加 ", node("code", {}, "--model Qwen/Qwen3-ASR-1.7B"),
        "，否则默认用 0.6B 小模型，识别质量会下降。下面的「识别模型名」对它不生效。");
      // 没选识别服务时提醒：语音识别不可用，以及怎么配（设置文件里还存着已去掉的本机识别时，上方提示条另有说明）
      const unsetHint = node("div", { className: "hint warn hidden", id: "asr-unset-hint" });
      unsetHint.textContent = ((d.fields || {})["asr.backend"] || {}).hint
        || "还没选识别服务：没有字幕的条目会一直留在「等转写」。";
      const backendSel = $(idOf("asr.backend"));
      backendSel.closest(".field").append(serverHint, unsetHint);
      const syncAsrHint = () => {
        serverHint.classList.toggle("hidden", backendSel.value !== "asr_server");
        unsetHint.classList.toggle("hidden", backendSel.value !== "");
      };
      backendSel.addEventListener("change", syncAsrHint);
      syncAsrHint();
    }
    if ($("asrKeys")) {
      const ak = d.asr_keys || {};
      const rows = [
        ["asr_server", "Qwen3-ASR 识别服务"],
        ["openai_audio", "通用音频转写 API"],
      ];
      $("asrKeys").replaceChildren(...rows.map(([k, label]) => {
        const info = ak[k] || {};
        const li = node("li");
        li.append(node("b", {}, label), node("span", { className: info.set ? "on" : "off" }, info.label || ""));
        return li;
      }));
    }

    if ($("ytdlpKey")) {
      const yk = d.ytdlp_key || {};
      const li = node("li");
      li.append(node("b", {}, "yt-dlp 下载服务"), node("span", { className: yk.set ? "on" : "off" }, yk.label || ""));
      $("ytdlpKey").replaceChildren(li);
    }

    const BROWSER_TEXT = { chrome: "Chrome", safari: "Safari", firefox: "Firefox", edge: "Edge",
                           brave: "Brave", chromium: "Chromium" };
    const yt = { key: "youtube.cookies_browser", label: "借用哪个浏览器里 YouTube 的登录状态", type: "select",
      options: [["", "不借用"]].concat((d.cookie_browsers || []).map((b) => [b, BROWSER_TEXT[b] || b])),
      hint: "只在 YouTube 要求「验证不是机器人」后才借用登录状态。选那个平时登录着 YouTube 的浏览器；只读 cookies，不读密码，也不会存到别处。" };
    fieldKeys.push(yt);
    // 导出的 cookies 文件：放了就优先用它，上面选的浏览器只在没有文件时才用
    const cf = d.youtube_cookies_file || {};
    const cfNote = node("p", { className: "hint" });
    if (cf.usable) {
      cfNote.textContent = `已放好 cookies 文件 ${cf.path}（优先于上面选的浏览器）。平时不带登录状态访问 YouTube（带了字幕列表会变空），只在 YouTube 要求「验证不是机器人」后的一小时里带上。登录失效后重新导出覆盖即可。`;
    } else if (cf.problem) {
      cfNote.className = "hint warn";
      cfNote.textContent = `cookies 文件用不了：${cf.problem}。现在按上面的浏览器设置处理。`;
    } else {
      cfNote.textContent = "macOS 通常不让程序直接读浏览器的数据，上面的选项可能一直读不到。更稳的办法：" +
        "在登录着 YouTube 的浏览器里装「Get cookies.txt LOCALLY」之类的扩展，打开 youtube.com 后导出，" +
        `保存为 ${cf.path || "~/.spark/youtube-cookies.txt"}。放好后会优先用这个文件。`;
    }
    $("youtubeFields").replaceChildren(renderField(yt, d), cfNote);

    const syncSpecs = [
      { key: "sync.github_repo", label: "仓库地址", placeholder: "git@github.com:用户名/spark-vault.git",
        hint: "填 SSH 地址（git@github.com:…）或 https 地址，不要把 token 写进地址。改了要先点下面的「保存设置」。" },
      { key: "sync.auto", label: "什么时候同步", type: "select",
        options: [["", "只在这里手动点「现在同步」"], ["after_task", "任务跑完自动同步（等 1 分钟，前后脚结束的合成一次）"]] },
      { key: "sync.remote_tasks", label: "手机上添加的任务", type: "select",
        options: [["", "不接"], ["manual", "只在这里手动点「检查手机任务」"], ["auto", "定时检查（间隔在下面选）"]],
        hint: "手机客户端把任务记成这个仓库带 spark-task 标签的 Issue，Spark 开着时接手处理，进度和结果写回 Issue。只接你自己账号开的。" +
              "需要一个能读写这个仓库 Issues 的 GitHub 令牌：设环境变量 SPARK_GITHUB_TOKEN，或存成 ~/.spark/keys/github.key。" },
      { key: "sync.remote_tasks_minutes", label: "定时检查的间隔", type: "select",
        options: [["", "默认（每 15 分钟）"], ["5", "每 5 分钟"], ["15", "每 15 分钟"], ["30", "每 30 分钟"], ["60", "每小时"]],
        hint: "只在上面选了「定时检查」时用。手机上加了急的任务，可以回到这里点「检查手机任务」马上看。" },
    ];
    syncSpecs.forEach((s) => fieldKeys.push(s));
    $("syncFields").replaceChildren(...syncSpecs.map((s) => renderField(s, d)));

    if ($("deviceFields")) {
      const devSpec = { key: "device_entry.enabled", label: "设备入口", type: "checkbox",
        checkboxLabel: "开启设备入口",
        hint: "默认关闭。改了要重启 Spark 才生效。开启后，同一局域网里带令牌的设备能读写笔记库。把令牌交给手机的步骤还没做（以后在数据线同步里加）；这里不显示令牌。" };
      fieldKeys.push(devSpec);
      $("deviceFields").replaceChildren(renderField(devSpec, d));
      renderDeviceStatus(d);
    }

    $("keys").replaceChildren(...d.backends.map((b) => {
      const k = d.keys[b.key] || {};
      const li = node("li");
      li.append(node("b", {}, b.label), node("span", { className: k.set ? "on" : "off" }, k.label || ""));
      return li;
    }));
  }

  // 设备入口这次进程里的状态：设置开关要重启才生效，所以状态和开关可能不一致
  function renderDeviceStatus(d) {
    const box = $("deviceStatus");
    if (!box) return;
    const st = d.device_entry_status;
    const saved = Boolean(getPath(d.settings, "device_entry.enabled"));
    box.className = "hint";
    box.replaceChildren();
    if (!st) return;
    const port = st.port ? `端口 ${st.port}` : "";
    if (st.state === "running") {
      box.append(saved ? `正在运行（${port}）。` : `正在运行（${port}）。设置已关，重启 Spark 后停止。`);
    } else if (st.state === "failed") {
      box.className = "hint warn";
      box.append(`没起来：${st.error || "原因未知"}。主服务不受影响。`);
    } else {
      box.append(saved ? "设置已开，重启 Spark 后生效。" : "没开。");
    }
    if (st.fingerprint) {
      box.append(" 证书指纹（SHA-256）：", node("code", { style: "word-break:break-all" }, st.fingerprint));
    }
  }

  function collect() {
    const out = {};
    fieldKeys.forEach((s) => {
      const el = $(idOf(s.key));
      let v;
      if (s.type === "checkbox") {
        v = Boolean(el.checked);
      } else {
        v = el.value.trim();
        if (s.type === "number") v = v === "" ? null : v;
      }
      setPath(out, s.key, v);
    });
    return out;
  }

  function showErrors(errors) {
    let first = null;
    fieldKeys.forEach((s) => {
      const id = idOf(s.key);
      const msg = errors[s.key];
      const box = $(id + "-err");
      $(id).setAttribute("aria-invalid", msg ? "true" : "false");
      box.textContent = msg || "";
      box.classList.toggle("hidden", !msg);
      if (msg && !first) first = $(id);
    });
    if (first) {
      first.scrollIntoView({ block: "center" });
      first.focus({ preventScroll: true });
    }
  }

  // 模型名输入框的下拉建议：Anthropic 官方 / OpenRouter 的模型来自服务端的模型目录（每天联网刷新）
  let modelCatalog = null;
  function attachModelCatalog() {
    if (!modelCatalog) return;
    // OpenRouter 的备选和 Luna、Sol 别名都由服务端的模型目录给（core/model_catalog.py），这里不另存一份
    const lists = { api: modelCatalog.api, openrouter: modelCatalog.openrouter };
    Object.entries(lists).forEach(([b, opts]) => {
      const dlId = `dl-models-${b}`;
      let dl = document.getElementById(dlId);
      if (!dl) { dl = node("datalist", { id: dlId }); document.body.append(dl); }
      dl.replaceChildren(...opts.map((m) => node("option", { value: m.v }, m.t.replace(/^\S+ — /, ""))));
      for (const key of [`ai.models.${b}`, `ai.overall_models.${b}`, `ai.quality_models.${b}`].concat(b === "openrouter" ? ["ai.agent_model"] : [])) {
        const input = document.getElementById(idOf(key));
        if (input) input.setAttribute("list", dlId);
      }
    });

    const info = $("modelCatalogInfo");
    const at = (modelCatalog.updated_at || {}).api;
    const src = (modelCatalog.source || {}).api === "live"
      ? `Anthropic 模型列表更新于 ${new Date(at * 1000).toLocaleString("zh-CN", { hour12: false })}，每天自动刷新。`
      : `Anthropic 模型列表用的是内置的（${(modelCatalog.errors || {}).api || "还没联网刷新过"}）。`;
    const btn = node("button", { type: "button", className: "plain" }, "立即刷新");
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "刷新中…";
      try {
        const r = await fetch("/api/model_catalog", { method: "POST" });
        if (r.ok) modelCatalog = await r.json();
      } catch (e) { /* 失败就保持原样 */ }
      attachModelCatalog();
    });
    info.replaceChildren(src + " ", btn);
  }
  fetch("/api/model_catalog").then((r) => (r.ok ? r.json() : null))
    .then((cat) => { if (cat) { modelCatalog = cat; attachModelCatalog(); } }).catch(() => {});

  async function load() {
    try {
      const r = await fetch("/api/settings");
      render(await r.json());
      // 从阅读页「更多字体和选项…」跳过来的：上面的表单刚渲染完把这一节挤下去了，再滚一次
      if (location.hash === "#reading") $("reading").scrollIntoView();
    } catch (e) {
      $("status").textContent = "读取设置失败：" + e.message;
      $("status").className = "err";
    }
  }

  $("form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = $("save");
    btn.disabled = true;
    $("status").className = "";
    $("status").textContent = "正在保存……";
    try {
      const r = await fetch("/api/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ settings: collect() }),
      });
      const d = await r.json();
      if (!r.ok) {
        showErrors(d.errors || {});
        $("status").textContent = d.error || "保存失败";
        $("status").className = "err";
        return;
      }
      render(d);
      showErrors({});
      refreshSync();
      $("status").textContent = `已保存（${new Date().toLocaleTimeString()}）。之后新打开的表单会用这些默认值，已打开的页面刷新后生效。`;
      $("status").className = "ok";
    } catch (e) {
      $("status").textContent = "保存失败：" + e.message;
      $("status").className = "err";
    } finally {
      btn.disabled = false;
    }
  });

  // ---------------------------------------------------------------- GitHub 同步
  let syncTimer = null;
  function showSync(s) {
    const el = $("syncStatus");
    const btn = $("syncNow");
    const busy = s.running;
    btn.disabled = busy || !s.repo;
    btn.textContent = busy ? "同步中…" : "现在同步";
    // 推得慢（图片多、上行慢）时可以先停：推上去的批次留在 GitHub 上，下次接着推剩下的
    const stop = $("syncStop");
    stop.hidden = !busy;
    stop.disabled = s.phase === "正在暂停";
    stop.textContent = s.phase === "正在暂停" ? "正在暂停…" : "暂停同步";
    el.className = "hint";
    const last = s.last || {};
    const when = last.finished_at ? new Date(last.finished_at * 1000).toLocaleString("zh-CN", { hour12: false }) : "";
    let text;
    if (!s.repo) text = "填好仓库地址并保存后才能同步。";
    else if (busy) text = `正在同步${s.phase ? "：" + s.phase : ""}。图片多、上行慢时要传几十分钟，不影响用 Spark，手机内容不经过这里。`;
    else if (!last.finished_at) text = s.scheduled ? "任务刚跑完，1 分钟内会自动同步。" : "还没同步过。";
    else if (last.stopped) text = `上次同步在 ${when} 暂停了。推上去的批次留在 GitHub 上，点「现在同步」接着推剩下的。`;
    else if (!last.ok) { text = `上次同步失败（${when}）：${last.error}`; el.className = "hint err"; }
    else {
      const c = last.counts || {};
      const changed = (c.added || 0) + (c.modified || 0) + (c.deleted || 0);
      text = `上次同步：${when}，` + (changed
        ? `新增 ${c.added || 0}、修改 ${c.modified || 0}、删除 ${c.deleted || 0} 个文件`
        : "没有新变化");
      if ((last.skipped_large || []).length) text += `；${last.skipped_large.length} 个文件超过 95 MB 没有同步：${last.skipped_large.join("、")}`;
      if (s.scheduled) text += "。任务刚跑完，1 分钟内会再同步一次。";
    }
    const rt = s.remote_tasks || {};
    const hm = (t) => new Date(t * 1000).toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
    const tbtn = $("taskCheck");
    tbtn.hidden = !rt.enabled;
    tbtn.disabled = !!rt.checking;
    tbtn.textContent = rt.checking ? "检查中…" : "检查手机任务";
    if (rt.enabled) {
      let t = rt.mode === "auto" ? `手机任务：每 ${rt.minutes} 分钟检查一次` : "手机任务：手动检查";
      if (!rt.has_token) t += "，但还没有 GitHub 令牌，接不了任务";
      else if (rt.checking) t += "，正在检查";
      else if (rt.last_error) t += `；上次检查出错：${rt.last_error}`;
      else {
        if (rt.last_poll) t += `，上次 ${hm(rt.last_poll)}`;
        if (rt.mode === "auto" && rt.next_poll) t += `，下次约 ${hm(rt.next_poll)}`;
      }
      text += "\n" + t;
      if (!rt.has_token || rt.last_error) el.className = "hint err";
    } else if (s.repo && rt.repo === "") {
      text += "\n手机任务只支持 GitHub 上的仓库。";
    }
    el.textContent = text;
    clearTimeout(syncTimer);
    if (busy || s.scheduled || rt.checking) syncTimer = setTimeout(refreshSync, busy || rt.checking ? 2000 : 15000);
  }
  async function refreshSync(method, url) {
    try {
      const r = await fetch(url || "/api/sync", { method: method || "GET" });
      const d = await r.json();
      if (!r.ok) { $("syncStatus").textContent = d.error || "同步没开始"; $("syncStatus").className = "hint err"; return; }
      showSync(d);
    } catch (e) {
      $("syncStatus").textContent = "读取同步状态失败：" + e.message;
      $("syncStatus").className = "hint err";
    }
  }
  $("syncNow").addEventListener("click", () => refreshSync("POST"));
  $("syncStop").addEventListener("click", () => refreshSync("POST", "/api/sync/stop"));
  $("taskCheck").addEventListener("click", () => refreshSync("POST", "/api/sync/tasks"));

  // ---------------------------------------------------------------- 公共服务器（core/public_link.py）
  // 表单在这里生成，插在「设备入口」前面。密码只在这个框里：不进 /api/settings，连上以后存本机钥匙串。
  (function publicServer() {
    const anchor = $("device");
    if (!anchor) return;
    const sec = node("section", { id: "publicServer", "aria-labelledby": "h-public" });
    const f = (label, input) => {
      const w = node("div", { className: "field" });
      w.append(node("label", { for: input.id }, label), input);
      return w;
    };
    const url = node("input", { type: "text", id: "psUrl", placeholder: "https://example.com", autocomplete: "off" });
    const email = node("input", { type: "text", id: "psEmail", autocomplete: "off" });
    const pw = node("input", { type: "password", id: "psPw", autocomplete: "new-password" });
    const pwHint = node("div", { className: "hint err hidden", id: "psPwHint" }, "密码只能用英文字母、数字和英文标点，不能有中文或全角字符。");
    const count = node("input", { type: "checkbox", id: "psCount", checked: true });
    const countLabel = node("label", {}, "");
    countLabel.append(count, " 把我的划线计入别人看到的「N 人划过」");
    const connect = node("button", { type: "button", className: "plain", id: "psConnect" }, "连接");
    const disconnect = node("button", { type: "button", className: "plain", id: "psDisconnect", hidden: true }, "断开");
    const syncNow = node("button", { type: "button", className: "plain", id: "psSync", hidden: true }, "立即同步");
    const status = node("span", { className: "hint", id: "psStatus", role: "status", "aria-live": "polite" });
    const prompts = node("div", { id: "psPrompts" });
    const row = node("div", { className: "sync-row" });
    row.append(connect, disconnect, syncNow, status);
    sec.append(node("h2", { id: "h-public" }, "公共服务器"),
      node("p", { className: "desc" }, "连上公共服务器后，每 30 分钟把你关注的公共订阅下载进笔记库。你改过或做过笔记的文件不会被覆盖：" +
        "改过的先放进废纸篓，有划线、批注、读后感的另存成「文件名.云端新版.md」。不填就和现在一样，什么都不做。"),
      f("服务器地址", url), f("邮箱", email), f("密码", pw), pwHint, countLabel, row, prompts);
    anchor.parentNode.insertBefore(sec, anchor);

    // ---- 向公共服务器建议订阅（只在连上之后出现）
    const sg = node("div", { id: "psSuggest", hidden: true });
    const sgKind = node("select", { id: "sgKind" });
    sgKind.append(node("option", { value: "podcast" }, "播客"), node("option", { value: "track" }, "追踪（博客、网站）"));
    const sgUrl = node("input", { type: "text", id: "sgUrl", placeholder: "订阅链接（RSS、播客主页、网址）", autocomplete: "off" });
    const sgTitle = node("input", { type: "text", id: "sgTitle", placeholder: "名字（可不填）", autocomplete: "off", maxlength: "200" });
    const sgReason = node("input", { type: "text", id: "sgReason", placeholder: "推荐理由（可不填）", autocomplete: "off", maxlength: "500" });
    const sgSend = node("button", { type: "button", className: "plain", id: "sgSend" }, "提交建议");
    const sgMsg = node("span", { className: "hint", id: "sgMsg", role: "status", "aria-live": "polite" });
    const sgRow = node("div", { className: "sync-row" });
    sgRow.append(sgSend, sgMsg);
    const sgList = node("div", { id: "sgList" });
    sg.append(node("h3", {}, "建议订阅"),
      node("p", { className: "desc" }, "觉得公共服务器该收录某个播客或网站，在这里提交。管理员看过之后，通过的会出现在公共订阅里；链接只发给公共服务器。同时最多 10 条在处理。"),
      f("种类", sgKind), f("链接", sgUrl), f("名字", sgTitle), f("理由", sgReason), sgRow, sgList);
    sec.append(sg);
    const STATUS = { pending: "等待处理", approved: "已通过", rejected: "没通过", withdrawn: "已撤回" };
    const sgSay = (t, bad) => { sgMsg.textContent = t; sgMsg.className = bad ? "hint err" : "hint"; };
    async function sgLoad() {
      try {
        const r = await fetch("/api/public-link/suggestions");
        const d = await r.json();
        if (!r.ok) { sgList.replaceChildren(node("div", { className: "hint err" }, d.error || "读取建议失败")); return; }
        sgList.replaceChildren(...(d.items || []).map((it) => {
          const box = node("div", { className: "field" });
          const head = `${it.title || "（没写名字）"}　${it.kind === "track" ? "追踪" : "播客"}　${STATUS[it.status] || it.status}`;
          box.append(node("div", {}, head));
          if (it.decision_note) box.append(node("div", { className: "hint" }, "处理意见：" + it.decision_note));
          if (it.status === "pending") {
            const w = node("button", { type: "button", className: "plain" }, "撤回");
            w.addEventListener("click", async () => {
              const rr = await fetch("/api/public-link/suggestions/" + encodeURIComponent(it.id), { method: "DELETE" });
              if (!rr.ok) sgSay((await rr.json()).error || "撤回失败", true); else sgSay("已撤回");
              sgLoad();
            });
            box.append(w);
          }
          return box;
        }));
      } catch (e) { sgList.replaceChildren(node("div", { className: "hint err" }, "读取建议失败：" + e.message)); }
    }
    sgSend.addEventListener("click", async () => {
      sgSend.disabled = true;
      sgSay("提交中…");
      try {
        const r = await fetch("/api/public-link/suggestions", { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ kind: sgKind.value, url: sgUrl.value.trim(), title: sgTitle.value.trim(), reason: sgReason.value.trim() }) });
        const d = await r.json();
        if (!r.ok) sgSay(d.error || "没有成功", true);
        else { sgSay("已提交，等管理员处理"); sgUrl.value = ""; sgTitle.value = ""; sgReason.value = ""; }
      } catch (e) { sgSay("请求失败：" + e.message, true); }
      sgSend.disabled = false;
      sgLoad();
    });
    let sgShown = false;

    const asciiOnly = (s) => /^[\x20-\x7e]*$/.test(s);
    pw.addEventListener("input", () => pwHint.classList.toggle("hidden", asciiOnly(pw.value)));
    const say = (t, bad) => { status.textContent = t; status.className = bad ? "hint err" : "hint"; };
    let timer = null;
    function show(s) {
      const on = !!s.configured;
      connect.textContent = on ? "重新连接" : "连接";
      disconnect.hidden = !on;
      sg.hidden = !on;
      if (on && !sgShown) { sgShown = true; sgLoad(); }
      if (!on) sgShown = false;
      syncNow.hidden = !on;
      syncNow.disabled = !!s.running;
      if (on) {
        if (document.activeElement !== url) url.value = s.url || "";
        if (document.activeElement !== email) email.value = s.email || "";
        count.checked = !!s.count_highlights;
      }
      const bits = [];
      if (!on) bits.push("没有连接");
      else if (s.running) bits.push("同步中：" + (s.phase || ""));
      else if (s.halt === "closing") bits.push("账号在注销中，已停止同步");
      else if (s.halt === "login_failed") bits.push("登录失败，已停止同步。请重新连接");
      else if (s.last_at) {
        const c = s.summary || {};
        bits.push(`上次同步 ${s.last_at}：新增 ${c.new || 0}，更新 ${c.updated || 0}，云端新版 ${c.newer || 0}`);
      } else bits.push("已连接，还没有同步过");
      if (on && s.last_error) bits.push("提示：" + s.last_error);
      (s.notes || []).forEach((n) => bits.push(n));
      if (on && s.newer_count) bits.push(`有 ${s.newer_count} 篇有云端新版（在原文件旁边，文件名带「.云端新版」）`);
      say(bits.join("\n"), !!(on && (s.halt || (s.last_ok === false && s.last_error))));
      status.style.whiteSpace = "pre-line";
      prompts.replaceChildren(...(s.pending_merges || []).map((m) => {
        const box = node("div", { className: "field" });
        box.append(node("div", {}, `你订阅的「${m.personal_name || m.name}」和公共服务器上的「${m.name}」是同一个节目。` +
          "接受：公共内容下载进你现有的文件夹，已有的单集不重复，你自己的这个订阅暂停抓取（不删）。不接受：照常各管各的。"));
        const a = node("button", { type: "button", className: "plain" }, "接受");
        const r = node("button", { type: "button", className: "plain" }, "不接受");
        const answer = (accept) => post("/api/public-link/merge", { sub_id: m.sub_id, accept });
        a.addEventListener("click", () => answer(true));
        r.addEventListener("click", () => answer(false));
        box.append(a, " ", r);
        return box;
      }));
      clearTimeout(timer);
      if (on) timer = setTimeout(refresh, s.running ? 2000 : 15000);
    }
    async function refresh() {
      try { show(await (await fetch("/api/public-link")).json()); } catch (e) { say("读取状态失败：" + e.message, true); }
    }
    async function post(path, body) {
      try {
        const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
        const d = await r.json();
        if (!r.ok) { say(d.error || "没有成功", true); return null; }
        show(d);
        return d;
      } catch (e) { say("请求失败：" + e.message, true); return null; }
    }
    connect.addEventListener("click", async () => {
      if (!asciiOnly(pw.value)) { pw.value = ""; pwHint.classList.remove("hidden"); return; }   // 非英文字符：整段清空，不转半角
      say("正在登录…");
      const typed = pw.value;
      pw.value = "";               // 不管成败都清空；失败了重新输入
      await post("/api/public-link/connect", { url: url.value.trim(), email: email.value.trim(), password: typed });
    });
    disconnect.addEventListener("click", async () => {
      if (!confirm("断开公共服务器？已下载的文件会保留成普通文件，不再更新；钥匙串里的密码会删掉。")) return;
      await post("/api/public-link/disconnect");
      url.value = ""; email.value = ""; pw.value = "";
    });
    syncNow.addEventListener("click", () => post("/api/public-link/sync"));
    count.addEventListener("change", () => post("/api/public-link/count", { enabled: count.checked }));
    refresh();
  })();

  // ---------------------------------------------------------------- 数据线同步到手机
  const TRANSPORT_TEXT = { wired: "数据线", localNetwork: "同一 Wi-Fi", simulator: "模拟器（开发用）" };
  let cableTimer = null;
  // 正在跑的手机任务：哪个任务、第几条、在做哪一步、哪一条
  function taskCard(t, left) {
    const card = node("div", { className: "task-card" });
    const top = node("div", { className: "top" });
    top.append(node("span", {}, t.total ? `第 ${t.current} 条，共 ${t.total} 条` : "正在跑"),
      node("span", {}, left ? `后面还有 ${left} 个` : ""));
    card.append(top, node("b", {}, t.subject || t.title || "手机上添加的任务"));
    card.append(node("div", { className: "step" }, t.step || t.text || ""));
    if (t.item) card.append(node("div", { className: "item" }, t.item));
    if (t.total) {
      const bar = node("progress", { max: t.total, value: Math.max(0, t.current - 1) });
      bar.setAttribute("aria-label", `已完成 ${Math.max(0, t.current - 1)} 条，共 ${t.total} 条`);
      card.append(bar);
    }
    return card;
  }
  // 模拟器（开发用）：服务端没打开开发开关（SPARK_CABLE_SIMULATORS=1，见 /api/cable 的 simulators）时，
  // 不列模拟器、也不显示「显示模拟器」；打开了才看这个浏览器里的勾选，改了马上生效
  let showSims = false;
  try { showSims = localStorage.getItem("cable.showSimulators") === "1"; } catch (e) { /* ignore */ }
  let lastCable = null;
  $("cableSims").addEventListener("change", (e) => {
    showSims = e.target.checked;
    try { localStorage.setItem("cable.showSimulators", showSims ? "1" : "0"); } catch (err) { /* ignore */ }
    if (lastCable) showCable(lastCable);
  });
  function showCable(d) {
    lastCable = d;
    const list = $("cableDevices");
    const simsOn = d.simulators === true;
    const sims = simsOn ? (d.devices || []).filter((dev) => dev.transport === "simulator") : [];
    $("cableSimsRow").hidden = !sims.length;
    $("cableSims").checked = showSims;
    $("cableSimsCount").textContent = sims.length ? `（${sims.length} 台）` : "";
    const devices = (d.devices || []).filter((dev) => dev.transport !== "simulator" || (simsOn && showSims));
    list.replaceChildren(...devices.map((dev) => {
      const li = node("li");
      const info = node("span", { className: "dev" }, dev.name);
      info.append(node("small", {}, [TRANSPORT_TEXT[dev.transport] || dev.transport, dev.model].filter(Boolean).join("，")));
      // 一次只同步一台：正在忙的那台显示「同步中…」「正在看…」，别的只是先点不了
      const mine = d.running && d.device_id === dev.id;
      const btn = node("button", { type: "button", className: "plain" }, mine && !d.quick ? "同步中…" : "同步到这台");
      btn.disabled = !!d.running;
      btn.addEventListener("click", () => refreshCable(dev.id));
      // 只看手机发件箱：手机上新存的剪藏、复盘、新加的任务一两秒就到电脑，不用等整个笔记库拷完
      const look = node("button", { type: "button", className: "plain" }, mine && d.quick ? "正在看…" : "看手机新内容");
      look.disabled = !!d.running;
      look.title = "只把手机上新加的剪藏、复盘和任务拿到电脑，不往手机拷笔记库。数据线连着时每分钟自动看一次。";
      look.addEventListener("click", () => refreshCable(dev.id, true));
      const actions = node("span", { className: "dev-actions" });
      if (dev.platform !== "HarmonyOS") actions.append(look);
      actions.append(btn);
      li.append(info, actions);
      return li;
    }));
    const el = $("cableStatus");
    el.className = "hint";
    const last = d.last || {};
    let text;
    if (d.device_error) { text = d.device_error; el.className = "hint err"; }
    else if (d.running) {
      const who = ((d.devices || []).find((x) => x.id === d.device_id) || {}).name || "手机";
      text = d.quick ? `正在看「${who}」上有没有新内容…` : `正在同步「${who}」：${d.phase || "…"}`;
    }
    else if (!devices.length && sims.length) text = "现在没有连着的手机。插上数据线并解锁；模拟器已隐藏。";
    else if (!devices.length) text = "没有可同步的设备。苹果设备连接 Spark；鸿蒙手机需先在太和剪藏开启 Spark 同步，并连接数据线。";
    else if (last.finished_at) {
      const when = new Date(last.finished_at * 1000).toLocaleString("zh-CN", { hour12: false });
      if (!last.ok) { text = `上次同步「${last.device}」没成功（${when}）：${last.error}`; el.className = "hint err"; }
      else {
        const mb = (last.bytes / 1e6).toFixed(0);
        text = `上次${last.auto ? "自动" : ""}同步「${last.device}」：${when}，笔记库 ${last.files} 个文件（${mb} MB，没变的不重拷）`;
        if (last.platform === "HarmonyOS") {
          text = `上次${last.auto ? "自动" : ""}同步「${last.device}」：${when}，保存到电脑 ${last.saved} 篇，发到手机 ${last.received} 篇`;
          if (last.conflicts) text += `；另存冲突副本 ${last.conflicts} 篇`;
          if (last.missing_images) text += `；${last.missing_images} 张图片尚未补齐`;
        }
        if (last.tasks_received) text += `；收到手机上添加的任务 ${last.tasks_received} 个`;
        if (last.reads_received) text += `；收到手机上的阅读记录 ${last.reads_received} 条（复盘用）`;
        // 鸿蒙同步的 saved 是「保存到电脑的篇数」，上面已经写过，这句只属于 iPhone
        if (last.saved && last.platform !== "HarmonyOS") text += `；手机上生成好的 ${last.saved} 份存进了笔记库`;
      }
    } else text = "";
    // 每分钟看一眼手机发件箱的结果（整个同步之后又看过才写）
    const chk = d.checked || {};
    if (!d.running && chk.quick && chk.finished_at > (last.finished_at || 0)) {
      const at = new Date(chk.finished_at * 1000).toLocaleTimeString("zh-CN", { hour12: false });
      let t = chk.ok ? `上次看手机：${at}，` + (chk.saved ? `带回 ${chk.saved} 份` : chk.tasks_received ? `收到 ${chk.tasks_received} 个任务` : "没有新内容")
        : `上次看手机没成功（${at}）：${chk.error}`;
      text = text ? `${text}\n${t}` : t;
    }
    $("cableCards").replaceChildren(...(d.tasks_now || []).map((t) => taskCard(t, d.tasks_left)));
    el.textContent = text;
    clearTimeout(cableTimer);
    if (d.running || d.tasks_running) cableTimer = setTimeout(() => refreshCable(), 2000);
  }
  async function refreshCable(deviceId, quick) {
    try {
      const r = await fetch("/api/cable", deviceId
        ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ device: deviceId, quick: !!quick }) }
        : {});
      const d = await r.json();
      if (!r.ok) { $("cableStatus").textContent = d.error || "同步没开始"; $("cableStatus").className = "hint err"; return; }
      showCable(d);
    } catch (e) {
      $("cableStatus").textContent = "读取设备失败：" + e.message;
      $("cableStatus").className = "hint err";
    }
  }

  load().then(() => { refreshSync(); refreshCable(); });
  initReading();

  // ---------------------------------------------------------------- 阅读体验
  // 跟上面的服务端设置无关：直接读写浏览器本地的阅读偏好（window.SparkRead，和阅读页「Aa」同一份），
  // 改一项立刻存、立刻套到预览框上；开着的阅读页通过 storage 事件跟着变。
  function initReading() {
    const R = window.SparkRead;
    if (!R || !$("reading")) return;
    const preview = $("read-preview");
    const fontSel = $("read-font");
    const custom = $("read-custom");
    const warn = $("read-custom-warn");
    let prefs = R.load();
    // 自定义名字清空时退回到哪个字体
    let lastBuiltin = prefs.font === "custom" ? R.DEFAULTS.font : prefs.font;
    // 导入的主题（服务端 /read/api/themes 的列表）；previewing = {id, name} 是只在预览框里试看、还没用上的
    let themes = [];
    let themesLoaded = false;
    let previewing = null;

    // 配色：按钮本身挂 .read-scope + data-theme，颜色直接取阅读页那套
    $("read-theme").replaceChildren(...R.THEMES.map(([k, t]) =>
      node("button", { type: "button", className: "choice read-scope", "data-theme": k, "aria-pressed": "false",
        title: k === "auto" ? "白天羊皮纸，系统切到深色时变暗色" : null }, t)));

    // 字体：常用三个 + 按分组的更多字体 + 自定义。检测本机有没有装，没装的标出来。
    const groups = new Map();
    R.FONTS.forEach((f) => {
      if (!groups.has(f.group)) groups.set(f.group, node("optgroup", { label: f.group }));
      const missing = f.probe && f.probe.length && f.probe.every((n) => R.installed(n) === false);
      groups.get(f.group).append(node("option", { value: f.key }, f.label + (missing ? "（本机未检测到）" : "")));
    });
    const other = node("optgroup", { label: "其他" });
    other.append(node("option", { value: "custom" }, "已安装的其他字体（在下面填名字）"));
    fontSel.replaceChildren(...groups.values(), other);

    $("read-size").replaceChildren(node("option", { value: "" }, "默认（电脑 17px，手机 16px）"),
      ...R.SIZES.map((px, i) => node("option", { value: String(i) }, `${px}px`)));
    $("read-width").replaceChildren(...R.WIDTHS.map(([k, t, px]) =>
      node("option", { value: k }, `${t}（最宽 ${px}px）`)));

    function checkCustom() {
      const names = prefs.customFont.split(/[,，]/).map((s) => s.trim().replace(/["']/g, "")).filter(Boolean);
      const missing = names.filter((n) => R.installed(n) === false);
      const show = prefs.font === "custom" && names.length > 0 && missing.length === names.length;
      warn.classList.toggle("hidden", !show);
      warn.textContent = show
        ? `本机没检测到「${missing.join("、")}」，现在会用后备字体（Charter / 宋体）显示。` +
          "检查名字是不是跟「字体册」里的系列名一致，或者这个浏览器不让网页用它。"
        : "";
      custom.setAttribute("aria-invalid", show ? "true" : "false");
    }

    function render() {
      // 用着导入的主题时，内置配色一个都不算选中
      $("read-theme").querySelectorAll("[data-theme]").forEach((b) =>
        b.setAttribute("aria-pressed", String(b.dataset.theme === prefs.theme && !prefs.customTheme)));
      fontSel.value = prefs.font;
      if (document.activeElement !== custom) custom.value = prefs.customFont;
      $("read-size").value = Number.isInteger(prefs.size) ? String(prefs.size) : "";
      $("read-width").value = prefs.width;
      // 预览框：正在试看某个导入的主题就显示它，否则跟实际用的一样
      const shown = previewing ? { ...prefs, customTheme: previewing.id, customThemeName: previewing.name } : prefs;
      R.apply(shown, preview);
      checkCustom();
      renderThemes();
    }

    function set(change, msg) {
      prefs = Object.assign(R.load(), change);   // 先重读，别覆盖阅读页那边刚改的其他项
      if (prefs.font !== "custom") lastBuiltin = prefs.font;
      R.save(prefs);
      render();
      $("read-status").textContent = msg || "已存到这个浏览器，阅读页立刻生效";
    }

    $("read-theme").addEventListener("click", (e) => {
      const b = e.target.closest("[data-theme]");
      // 点内置配色 = 不用导入的主题了
      if (b) { previewing = null; set({ theme: b.dataset.theme, customTheme: "", customThemeName: "" }); }
    });
    fontSel.addEventListener("change", () => {
      if (fontSel.value === "custom" && !R.cleanFamilies(custom.value)) {
        // 还没填名字：先别切，等填了再用
        fontSel.value = prefs.font;
        custom.focus();
        $("read-status").textContent = "先在「已安装字体名称」里填字体名";
        return;
      }
      set({ font: fontSel.value });
    });
    custom.addEventListener("input", () => {
      const name = custom.value;
      if (R.cleanFamilies(name)) set({ customFont: name, font: "custom" });
      else set({ customFont: "", font: prefs.font === "custom" ? lastBuiltin : prefs.font });
    });
    // 这个框在设置表单里，回车别把上面的服务端设置提交了
    custom.addEventListener("keydown", (e) => { if (e.key === "Enter") e.preventDefault(); });
    custom.addEventListener("blur", () => { custom.value = prefs.customFont; });
    $("read-size").addEventListener("change", (e) =>
      set({ size: e.target.value === "" ? null : Number(e.target.value) }));
    $("read-width").addEventListener("change", (e) => set({ width: e.target.value }));
    $("read-reset").addEventListener("click", () => {
      lastBuiltin = R.DEFAULTS.font;
      previewing = null;
      set({ ...R.DEFAULTS }, "已恢复默认");
    });

    // ------------------------------------------------ 导入 Typora / Obsidian 主题
    // 主题文件存在服务端，用哪个是这个浏览器的阅读偏好（customTheme），跟「Aa」共用。
    const ctResult = $("ct-result");
    const MAX_BYTES = 1000000;
    const REASON_TEXT = {
      external: "外链资源（url()、@import、@font-face）", ui: "影响页面控件（顶栏、面板、整页）",
      editor: "编辑器界面（侧栏、标题栏、编辑区等）", selector: "不支持的选择器", layout: "定位、尺寸或动画",
      pseudo: "伪元素装饰（::before / ::after）", property: "不支持的属性", unsafe: "不安全的写法",
      atrule: "不支持的 @ 规则（打印、按宽度、动画等）", syntax: "语法错误",
    };
    const KIND_TEXT = { rule: "整条规则", decl: "属性", selector: "选择器" };

    function renderThemes() {
      const badge = $("ct-active-badge");
      badge.textContent = prefs.customTheme ? `正在用：${prefs.customThemeName || "导入的主题"}` : "";
      badge.classList.toggle("hidden", !prefs.customTheme);
      $("ct-off").classList.toggle("hidden", !prefs.customTheme);
      $("ct-list").replaceChildren(...themes.map((t) => {
        const li = node("li");
        const info = node("span", { className: "ct-info" });
        const src = { typora: "Typora", obsidian: "Obsidian" }[t.source] || "CSS";
        info.append(node("b", {}, t.name), node("span", { className: "ct-meta" },
          `${src} · ${t.imported_at} 导入 · 保留 ${t.kept} 条、去掉 ${t.dropped} 条` + (t.has_dark ? " · 有深色版本" : "")));
        const using = t.id === prefs.customTheme;
        const viewing = !!previewing && previewing.id === t.id;
        const btns = node("span", { className: "ct-btns" });
        btns.append(
          node("button", { type: "button", className: "plain", "data-act": "preview", "data-id": t.id,
            "aria-pressed": String(viewing), disabled: using }, viewing ? "停止预览" : "预览"),
          node("button", { type: "button", className: "plain", "data-act": "use", "data-id": t.id,
            "aria-pressed": String(using) }, using ? "正在使用" : "使用"),
          node("button", { type: "button", className: "plain", "data-act": "delete", "data-id": t.id,
            "aria-label": `删除主题「${t.name}」` }, "删除"));
        li.append(info, btns);
        return li;
      }));
    }

    function showResult(kind, lines, details) {
      ctResult.className = `ct-result ${kind}`;
      ctResult.replaceChildren(...lines.map((l) => node("p", {}, l)));
      if (details && details.length) {
        const d = node("details");
        d.append(node("summary", {}, `看去掉了哪些（${details.length} 项${details.length >= 200 ? "，只列前 200 项" : ""}）`));
        const ul = node("ul");
        details.forEach((x) => {
          const li = node("li");
          li.append(node("code", {}, x.what), ` — ${KIND_TEXT[x.kind] || ""}：${REASON_TEXT[x.reason] || x.reason}`);
          ul.append(li);
        });
        d.append(ul);
        ctResult.append(d);
      }
    }

    async function loadThemes() {
      try {
        const r = await fetch("/read/api/themes");
        const d = await r.json();
        themes = Array.isArray(d.themes) ? d.themes : [];
        themesLoaded = true;
      } catch (e) {
        showResult("err", ["读取导入的主题失败：" + e.message]);
      }
      // 记着的主题在服务端已经没有了（别处删了）：清掉，回到内置配色
      if (themesLoaded && prefs.customTheme && !themes.some((t) => t.id === prefs.customTheme)) {
        set({ customTheme: "", customThemeName: "" }, "之前用的主题已经不在了，已回到内置配色");
      } else {
        render();
      }
    }

    async function importCss(css, name, filename) {
      if (!css.trim()) { showResult("err", ["CSS 是空的"]); return; }
      const size = new Blob([css]).size;
      if (size > MAX_BYTES) { showResult("err", [`文件太大（${(size / 1e6).toFixed(1)} MB），最多 1 MB`]); return; }
      showResult("", ["正在导入……"]);
      try {
        const r = await fetch("/read/api/themes", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ css, name, filename }),
        });
        let d;
        try { d = await r.json(); } catch { d = { error: `导入失败（HTTP ${r.status}）` }; }
        if (!r.ok) {
          showResult("err", [d.error || "导入失败"], d.report && d.report.details);
          return;
        }
        themes = d.themes || themes;
        const t = d.theme;
        previewing = { id: t.id, name: t.name };
        showResult("ok", [
          `已导入「${t.name}」。${t.summary}`,
          t.has_dark ? "这个主题有深色版本，系统切到深色时跟着换。"
            : "这个主题没有单独的深色版本：系统是深色时也按它本来的样子显示。",
          "侧栏、标题栏、编辑区这类编辑器界面没法照搬，所以跟在原编辑器里看会有出入。",
          "下面的预览框已经换成这个主题；满意的话在列表里点「使用」。",
        ], t.details);
        render();
      } catch (e) {
        showResult("err", ["导入失败：" + e.message]);
      }
    }

    $("ct-pick").addEventListener("click", () => $("ct-file").click());
    $("ct-file").addEventListener("change", () => {
      const f = $("ct-file").files[0];
      $("ct-file").value = "";
      if (!f) return;
      if (f.size > MAX_BYTES) { showResult("err", [`文件太大（${(f.size / 1e6).toFixed(1)} MB），最多 1 MB`]); return; }
      f.text().then((css) => importCss(css, "", f.name),
        (e) => showResult("err", ["读不了这个文件：" + e.message]));
    });
    $("ct-paste-toggle").addEventListener("click", () => {
      const box = $("ct-paste");
      box.hidden = !box.hidden;
      $("ct-paste-toggle").setAttribute("aria-expanded", String(!box.hidden));
      if (!box.hidden) $("ct-text").focus();
    });
    // 这个框在设置表单里，回车别把上面的服务端设置提交了
    $("ct-name").addEventListener("keydown", (e) => { if (e.key === "Enter") e.preventDefault(); });
    $("ct-import").addEventListener("click", () =>
      importCss($("ct-text").value, $("ct-name").value.trim() || "粘贴的主题", ""));
    $("ct-off").addEventListener("click", () => {
      previewing = null;
      set({ customTheme: "", customThemeName: "" }, "已停用导入的主题，回到内置配色");
    });
    $("ct-list").addEventListener("click", async (e) => {
      const b = e.target.closest("button[data-act]");
      const t = b && themes.find((x) => x.id === b.dataset.id);
      if (!t) return;
      if (b.dataset.act === "preview") {
        previewing = previewing && previewing.id === t.id ? null : { id: t.id, name: t.name };
        render();
        $("read-status").textContent = previewing ? `预览框里是「${t.name}」，还没用上` : "";
      } else if (b.dataset.act === "use") {
        previewing = null;
        set({ customTheme: t.id, customThemeName: t.name }, `已用上「${t.name}」，阅读页立刻生效`);
      } else if (b.dataset.act === "delete") {
        if (!confirm(`删除主题「${t.name}」？`)) return;
        try {
          const r = await fetch(`/read/api/themes/${encodeURIComponent(t.id)}`, { method: "DELETE" });
          const d = await r.json().catch(() => ({}));
          if (!r.ok && r.status !== 404) { showResult("err", [d.error || "删除失败"]); return; }
          themes = d.themes || themes.filter((x) => x.id !== t.id);
          if (previewing && previewing.id === t.id) previewing = null;
          if (prefs.customTheme === t.id) set({ customTheme: "", customThemeName: "" }, `已删除「${t.name}」，回到内置配色`);
          else { render(); $("read-status").textContent = `已删除「${t.name}」`; }
        } catch (err) {
          showResult("err", ["删除失败：" + err.message]);
        }
      }
    });
    // 主题文件加载失败：read-prefs.js 已经退回内置配色，这边刷新一下
    document.addEventListener("spark-theme-missing", (e) => {
      if (previewing && previewing.id === e.detail) previewing = null;
      prefs = R.load();
      render();
      $("read-status").textContent = "主题文件加载失败，已回到内置配色";
    });

    // 阅读页（另一个标签页）里用「Aa」改了：这边跟着刷新
    R.watch((p) => { prefs = p; render(); });
    render();
    loadThemes();
  }
  // 智能体「做不到」的清单：只读和清除，不走「保存设置」
  (function cannotList() {
    const list = $("cannotList");
    const empty = $("cannotEmpty");
    const clear = $("cannotClear");
    if (!list) return;
    function row(it) {
      const div = document.createElement("div");
      div.setAttribute("role", "listitem");
      div.className = "hint";
      const text = document.createElement("span");
      let t = it.ask;
      if (it.why) t += "：" + it.why;
      if (it.alt) t += " " + it.alt;
      if (it.count > 1) t += `（${it.count} 次）`;
      text.textContent = t;
      const del = document.createElement("button");
      del.type = "button";
      del.textContent = "删除";
      del.addEventListener("click", async () => {
        await fetch("/read/api/agent/cannot/" + it.id, { method: "DELETE" });
        load();
      });
      div.append(text, " ", del);
      return div;
    }
    async function load() {
      try {
        const r = await fetch("/read/api/agent/cannot");
        const d = r.ok ? await r.json() : { items: [] };
        list.replaceChildren(...d.items.map(row));
        empty.classList.toggle("hidden", d.items.length > 0);
        clear.classList.toggle("hidden", d.items.length === 0);
      } catch (e) { /* 取不到就留着空表 */ }
    }
    clear.addEventListener("click", async () => {
      await fetch("/read/api/agent/cannot", { method: "DELETE" });
      load();
    });
    load();
  })();
})();

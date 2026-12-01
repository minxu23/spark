# Spark 架构演进方案：路线 B + 独立服务端

状态：设计草案，待确认后从 S0 开始按批次实施。  
背景：基于当前 2,908 项测试全部通过的代码基线（提交 `553e2e2` 之后），不推倒重写，通过 4 个阶段平滑演进。

---

## 一、目标形态与三条硬约束

用户确定的三条边界：
1. **双形态部署（同一套代码，零分叉）**：
   - **优先形态（MacBook 按需拉起）**：通过 CLI 或 Mac 客户端启动/停止，默认绑定 `127.0.0.1`（或开启局域网/Tailscale + Token 供手机直连）。
   - **后续形态（Google Cloud 独立部署）**：跑在云端 Linux 实例上，供 iPhone / iPad / MacBook 随时直连同步与派发重任务。
2. **Obsidian 完全兼容**：
   - 笔记库真源永远是磁盘上的**纯 Markdown + `.manifest.json` + `attachments/`**。
   - SQLite 只存**可重建索引**（FTS5 全文索引）和**服务端运行态**（任务记录、同步状态），绝不把笔记锁进私有数据库。
   - 在 GCP 部署时，MacBook 的本地 Obsidian 目录通过同一套同步协议作为对等端保持实时同步，Obsidian 打开即最新。
3. **数据线同步保留为本地插件**：
   - `cable_sync`（iOS `devicectl`）与 `taihe_sync`（鸿蒙 `hdc`）抽成可选本地插件，仅在 `local` 模式且本机为 macOS 时按需加载；云端 Linux 环境完全不导入、不依赖。

### 最终职责切分（消除 Python ↔ Swift 双写）

| 层 | 载体 | 负责什么 | 不再负责什么 |
|---|---|---|---|
| **原生客户端** | iOS / iPadOS / macOS（共享 `SparkCore` + `SparkUI`） | 书架、阅读、划线批注、读后感、随手记、稍后再读、离线剪藏/收论文、离线搜索、任务控制台、订阅管理 | 不再在 Mac 上用 10 个 `WKWebView` 抓网页 DOM |
| **独立服务端** | 无头 Python（`spark_server`） | 真源同步中枢（增量文件/大 PDF/编辑冲突/墓碑/阅读日志）、重算引擎（`yt-dlp`、ASR、大会/播客/信息批处理、报告/复盘/PPTX）、定时订阅巡检、全库 FTS5/标签/相关推荐、定时孤儿图清理 | **冻结并逐步退役旧 Web 前端**（不重构 `summit2md/static/app.js` 4,540 行、`notes2insight/static/app.js` 2,224 行、`reader/server.py` HTML 模板） |
| **本地可选插件** | 仅 macOS `local` 模式加载 | 数据线同步（`cable_sync` / `taihe_sync`）、本地 Apple Silicon MLX ASR、兼容期老 Web 界面 | 不进入云端核心路径 |

> 2026-12-01 更新：本机 MLX 识别已去掉（见 `docs/电脑端演进方案.md` 决定 12、T3）。项目里不跑识别模型，本机和云端都只调识别服务的 API；下文提到本机 MLX 识别的地方按此理解。

---

## 二、部署架构设计：MacBook 本地模式 vs Google Cloud 云端模式

### 1. 运行配置 Profile（`SPARK_PROFILE=local | cloud`）

| 能力 | `local`（MacBook 按需拉起） | `cloud`（Google Cloud Linux） |
|---|---|---|
| 启动方式 | `spark-server` CLI 或 Mac App 拉起；退出可优雅停机 | `gunicorn -w 1 --threads 16` + systemd / Docker |
| 监听与鉴权 | 默认 `127.0.0.1:8760`；本机访问可选免密或自动注入单次启动 Token；开启局域网/Tailscale 必须校验 Bearer Token | 强制绑定内网/反代端口 + **强制 Bearer Token 鉴权** + HTTPS（Caddy / Cloud Load Balancer / Tailscale） |
| 笔记库目录 | 直接指向本机 Obsidian 库（`~/Documents/Obsidian/minxu`） | 指向持久化磁盘挂载点（如 `/data/vault`） |
| 状态与缓存目录 | `~/.spark/` | `/data/spark-state/`（通过 `SPARK_HOME` 统一指定） |
| 本地插件 | 按配置启用 `cable_sync`、`taihe_sync`、`mlx` ASR、本地 Ollama、`/legacy/*` 老 Web | 全部禁用；绝不调用 `xcrun`/`hdc`/`mlx` |
| 语音识别（ASR） | 优先本机 `mlx-qwen3-asr` | 可插拔 ASR Provider（云 STT API 如 Groq/OpenAI/Deepgram，或 `faster-whisper`，未配置时优雅跳过） |
| `yt-dlp` 出口 | 本机住宅 IP | 支持 `SPARK_YT_PROXY` / cookies 配置（防云机房 IP 被 YouTube 风控） |
| Obsidian 同步 | 直接同目录读写 | Mac 客户端通过 `/api/v1/sync/*` 把云端同步到本地 Obsidian 库，或服务端可选单向推 GitHub 备份 |

### 2. Google Cloud 选型关键提醒（务必避坑）
- **推荐 GCE VM（如 `e2-medium` / `e2-standard-2` + Persistent Disk + Docker + Caddy/Tailscale），不推荐无状态 Cloud Run**：
  - Spark 依赖持久化 POSIX 文件系统（`fcntl.flock`、`os.replace` 原子替换、SQLite FTS5 WAL）以及长达 10–60 分钟的后台 `yt-dlp`/LLM 批处理任务。
  - Cloud Run 会在 HTTP 响应结束后冻结 CPU/杀掉后台线程，且 GCS FUSE 不支持可靠 `flock` 和高并发 SQLite 写入。
- **必须单进程多线程（`-w 1 --threads 16`），不可多 Worker Prefork**：
  - 进程内 `TaskManager`、Ollama/ASR 资源锁、`manifest_lock` RLock 与 SQLite 写入都按单进程设计。单进程 16 线程完全满足个人多设备并发，且零锁分裂风险。

---

## 三、分阶段实施计划（S0 → S3）

---

### S0：止血与地基收口（预计 2–3 天，低风险，零破坏）

目标：消灭审计发现的现役并发/锁/安全/同步缺陷，完成 `core/manifest.py` 收尾，把仓库里的运行态文件清干净。每批独立提交、全量跑 2,908 个测试。

#### S0-1：底层资源锁与并发止血
- **`core/llm.py`**：新增模块级 `_OLLAMA_LOCK = threading.Lock()`（可配置最大并发，默认 1），包住 `_call_ollama_api()`（[core/llm.py:315-348](file:///Users/minxu/Developer/spark/core/llm.py#L315-L348)）。从根上保证全进程任何入口（`summit2md`、`notes2insight`、`review`、`clip_capture`、`papers`、`reader`）同时只向本地 Ollama 发一个请求，不再靠每个调用方自觉检查 `busy_jobs`。
- **`spark.py`**：`_other_jobs()`（[spark.py:164-170](file:///Users/minxu/Developer/spark/spark.py#L164-L170)）与 `clip_capture.review_jobs`（[spark.py:186](file:///Users/minxu/Developer/spark/spark.py#L186)）改由各表持锁快照读取，消灭无锁遍历字典竞态；将 `apps/reader/server.py` 的 `_DRAFT_LOCK` 计入 `_job_count()`。
- **`core/cleanup.py`**：`start_job()`（[core/cleanup.py:1139-1145](file:///Users/minxu/Developer/spark/core/cleanup.py#L1139-L1145)）检查与置 `running = True` 纳入同一把锁，消除 TOCTOU 竞态。
- **`apps/reader/server.py`**：为所有原地写盘端点补齐 `core_clips.DOC_LOCK`：`api_flag`（:2622）、`api_undo`（:2647）、`api_retitle`（:2897）、`api_clip_image`（:2962）、`api_deck_highlight`（:3094）、`api_excerpt`（:3120）；给 `_SHOW_COUNT_CACHE` / `_EVENT_CACHE` / `_SHOW_TYPE_CACHE` 加锁，给 `_LAST_EDIT` 加上限（例如最近 64 篇）。

#### S0-2：安全响应头与路径边界修补
- **`core/web_guard.py`**：在 `install(app)` 中统一注册 `after_request` 安全响应头（CSP、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`frame-ancestors 'none'`，支持各 app 声明允许放开的个别指令如 `.deck.html`），移除 4 处手写副本，自动补齐 [apps/review/server.py](file:///Users/minxu/Developer/spark/apps/review/server.py) 的完全裸奔和 [apps/notes2insight/server.py:86-93](file:///Users/minxu/Developer/spark/apps/notes2insight/server.py#L86-L93) `/deck/` 分支漏头。
- **`apps/notes2insight/server.py`**：
  - `_safe_report_path`（:673-692）不再信任请求传入的任意 `output_dir`，改为限制在配置好的 `vault_root()` 或 `reports_dir()` 内；
  - `/api/notes`（:194）、`/api/preview`（:307）校验 `root` 合法性；
  - :621 `out.startswith(root)` 补全 `+ os.sep`（或 `os.path.commonpath`）。

#### S0-3：完成 `core/manifest.py` 收口（原阶段 1b + 1c + 锁补全）
- 在 [core/manifest.py](file:///Users/minxu/Developer/spark/core/manifest.py) 补齐 `new_row`、`entry_fields`、`next_rank`、`ok_rows`、`files_of`、`publish_day`。
- 收敛全部手写建行与裸读写：
  - 5 处建行（`pipeline.py:4483, 5953`、`tracking.py:463, 498, 623`）+ 3 处漏算写入（`recording_organizer.py`、`summit2md/server.py:2070`、`redo_speech.py`）；
  - `apps/reader/server.py` 5 处裸 `open(".manifest.json")`；
  - `recording_guide.py:48-53`、`recording_batch.py:193` 改为走 `core.manifest.load`（不再吞掉损坏错误返回 `{}`）。
- **补全读改写锁区间**：`pipeline.py:process_job` 与 `tracking.py` 在读→改→写 `.manifest.json` 期间统一持有 `core.manifest.manifest_lock(folder)`。

#### S0-4：运行态迁移与同步止血
- 引入统一的 `core/paths.py`（由 `SPARK_HOME` 决定，默认 `~/.spark`）：将仓库内的 `apps/summit2md/subscriptions.json`（78 KB）、`apps/summit2md/.state/pending_meetings.json`（738 KB）、`apps/notes2insight/.cache`（3.4 MB）平滑迁移至 `$SPARK_HOME/`（首次自动迁移并保留兼容读取）。
- **下线冻结且损坏的 `core/drive_sync.py`**（iOS 已冻结 `DriveSync.available = false`，且回推 worker 代码已坏）；如后续确实需要云盘，由云端 Spark Server 替代。
- **修复 `core/taihe_sync.py` 与 `core/cable_sync.py`**：
  - `taihe_sync.Engine.write()` 接入 `clips.DOC_LOCK`、写入 `.edits.json`、调用 `search_index.mark_dirty()` 和统一收尾事件；
  - 修复 `cable_sync.py:814-815` 导致鸿蒙每 60 秒全量同步的误触发；
  - 为 `github_sync` / `cable_sync` / `taihe_sync` 增加共享的笔记库级同步锁（防止写文件途中并发 `git add/commit`）。

---

### S1：无头服务端内核 + `/api/v1/` 契约（核心里程碑）

目标：在不破坏旧路由和 2,908 项测试的前提下，抽出干净的无头服务端内核，支持 **MacBook 本地模式** 与 **Google Cloud 云端模式** 独立运行。

#### S1-1：`core/runtime.py` — 统一运行时与服务层
1. **SQLite 持久化任务表（`$SPARK_HOME/server.db`）**：
   - 表 `jobs(id, kind, status, params_json, progress_json, result_json, error, created_at, updated_at, finished_at, client_id, idempotency_key)`。
   - 统一封装 `JobHandle`：支持 `pause()` / `resume()` / `cancel()` / `set_progress()` / `check_cancel()`。
   - **立即可见的收益**：`tracking`（信息跟进）直接复用 `JobHandle` 获得暂停/续跑/取消能力，**无需冒险把 `pipeline.py` 和 `tracking.py` 硬合并**。
   - 进程启动时将残留的 `running` 任务标记为 `interrupted` / `queued`（可一键续跑）。
2. **统一事件钩子 `on_vault_changed(paths, source)`**：
   - 取代滥用的 [core/github_sync.py:426](file:///Users/minxu/Developer/spark/core/github_sync.py#L426) `after_task()`。
   - 统一异步触发：`search_index.note_changed()`、`tags.fill_new()`、`related_store.refresh_async()`、按配置决定是否触发 `github_sync.schedule_sync()`。
3. **拆解 [core/remote_tasks.py](file:///Users/minxu/Developer/spark/core/remote_tasks.py)（1,689 行）与消除反向导入**：
   - `core/errors.py`：承载 `SparkError` / `TaskError`（解除 `clip_capture`、`papers`、`track_translate`、`reader` 对 `remote_tasks` 的依赖）。
   - `core/vault_media.py`：承载 `NameMatcher`、`vault_docs`、`purge_images`、`blob_sha`（同时消除 `cable_sync.py:329` 与 `remote_tasks.py:768` 的两份 `blob_sha` 重复）。
   - `core/sync_apply.py`：承载冲突检测、多 `bases` SHA 校验、墓碑写入、`note-conflicts/` 落盘——成为 `/api/v1/sync/*` 与 `cable_sync` 共用的底层引擎。
   - `core/services/`：将“提交会议/播客/信息/报告/复盘/讨论/剪藏/论文任务”抽为纯 Python 服务函数；**彻底删除 [spark.py:361](file:///Users/minxu/Developer/spark/spark.py#L361) 的 `werkzeug.test.Client` 环回调用**和全部 3 处 `core` → `apps` 反向导入。
   - `core/plugins/`：将 `cable_sync`、`taihe_sync`、GitHub Issue 轮询（过渡期保留）改为按 Profile 注册的可选插件。

#### S1-2：双端磁盘格式收尾（`.manifest.json` `schema: 2` + 文章统一）
- `.manifest.json` 升级 `schema: 2`（向后兼容旧字段，不搬运现有文件）：
  - 顶层显式 `schema: 2`、`kind`（`summit` | `series` | `track`）、`docs`（非条目简报清单）；
  - 行级显式 `uid`（**双端均可离线生成**：UUIDv4 或按来源 ID 确定性派生，同步合并时按 `entry.id` 去重，杜绝“仅电脑发号”造成的离线悬空态）、`files`（显式键名 `article` / `transcript` / `speech` / `speech_en` / `note`，终结 `relative_path` 语义重载）、`date`、`short`。
- 收尾「文章统一」：把 `core/html_markdown.py` 接入 `tracking`、`clips`；统一剪藏/论文/信息文章的 frontmatter（显式 `kind`、`from_pdf`）与分节标题约定。

#### S1-3：独立服务端 HTTP API 契约（`/api/v1/*`）

所有 `/api/v1/*` 接口统一：
- 请求头：`Authorization: Bearer <token>`、`X-Spark-Client-Id: <device-id>`、写请求支持 `Idempotency-Key`；
- 响应体：JSON；错误统一 `{"error": {"code": "...", "message": "..."}}`；
- 严格路径沙箱：任何路径参数必须是相对 Vault 的规范路径，拒绝绝对路径、`..` 与符号链接逃逸。

| 分组 | 端点 | 语义（直接承接已验证的 `cable_sync` / `Vault.swift` 模型） |
|---|---|---|
| **系统与健康** | `GET /api/v1/health` | 无需鉴权（或仅返回 `{ok, version}`），供 Mac App / Docker / GCP 探活 |
| | `GET /api/v1/info` | 返回服务端 Profile（`local`/`cloud`）、能力清单（`asr`、`ollama`、`cable_plugin`）、活跃任务数、存储统计 |
| **增量同步** | `GET /api/v1/sync/tree` | 返回 `{cursor, files: {rel: [blob_sha, size]}, deleted: {rel: [shas]}, subscriptions_sha}`（直接对应 `.spark-cable.json`） |
| | `GET /api/v1/sync/blob?path=...` | 下载单个文件（支持 `If-None-Match` / ETag = `blob_sha`、流式大 PDF） |
| | `POST /api/v1/sync/blobs/batch` | 客户端一次拉取多篇小 Markdown（减少 RTT，支持 gzip） |
| | `POST /api/v1/sync/push` | 客户端提交离线新建/编辑（带 `bases: [sha...]`），服务端用 `core/sync_apply.py` 校验冲突（成功返回新 `blob_sha`；冲突写 `note-conflicts/` 并返回冲突详情） |
| | `POST /api/v1/sync/upload` | 流式上传二进制附件（图片、论文 PDF，带 `sha256` 校验与去重） |
| | `POST /api/v1/sync/delete` | 提交删除与墓碑（可选同时清理孤儿图） |
| | `POST /api/v1/sync/readlog` | 双向增量合并阅读日志（`reading-log.jsonl`）与阅读偏好 |
| **任务队列** | `POST /api/v1/jobs` | 统一提交任务（`kind`: `link` / `summit` / `podcast` / `track` / `report` / `review` / `discuss` / `paper_ask` / `clip` / `paper` / `cleanup` / `deck`） |
| | `GET /api/v1/jobs` | 分页列出进行中与历史任务（持久化在 SQLite） |
| | `GET /api/v1/jobs/{id}` | 单任务详情与进度 |
| | `GET /api/v1/jobs/{id}/events` | SSE 实时进度流（客户端不再需要 16 套手写轮询；断线可降级轮询） |
| | `POST /api/v1/jobs/{id}/pause\|resume\|cancel` | 暂停、续跑、取消（所有支持 `JobHandle` 的任务统一生效） |
| **订阅与定时** | `GET/POST/PATCH/DELETE /api/v1/subscriptions` | 管理播客/信息订阅源，服务端内置轻量调度器按周期自动巡检 |
| | `POST /api/v1/subscriptions/check` | 手动触发检查新条目并返回未处理清单 |
| **索引与检索** | `GET /api/v1/search?q=...` | 走服务端 SQLite FTS5 全文检索（含 `later` 过滤） |
| | `GET/POST /api/v1/tags` | 读标签索引、改别名/分类、触发补标签 |
| | `GET /api/v1/related?path=...` | 查询相关推荐 |
| **本地插件（仅 `local`）** | `GET/POST /api/v1/local/cable/*` | 仅 macOS 本地模式挂载，封装现有数据线同步控制 |

#### S1-4：独立启动入口与打包
- 新增 `server/`（或 `spark_server.py`）作为正式生产入口：
  - `spark-server --profile local --port 8760`（MacBook CLI 与 Mac App 均调用此命令，支持 `--token-file` / `--vault` / `--with-legacy-web`）
  - `spark-server --profile cloud --host 0.0.0.0 --port 8760`（搭配 `gunicorn -w 1 --threads 16` + `Dockerfile` + `docker-compose.yml`）
- `spark.py` 保留为兼容壳，内部委托到同一套 `core/runtime.py`，过渡期间旧页面零感知。

---

### S2：iOS / iPadOS 切换直连 Spark Server（独立同步通道）

1. 在 `apps/mobile-ios/Spark/` 新增 `ServerClient.swift` 与 `ServerSync.swift`：
   - 配置项：`serverURL`（支持配置多个 Profile，例如“家里 MacBook”与“Google Cloud”，随时一键切换）+ `bearerToken`（存 Keychain）。
   - `ServerSync` 直接复用 `Vault.swift` 现有的 `PendingEdits`、`PDFOutbox`、`PhoneTrash`、`ElsewhereDeleted` 状态机，只是传输层从 `devicectl` / GitHub REST 换成 `/api/v1/sync/*`。
2. 远程任务（`LocalJobs` / `TasksView`）直连 `/api/v1/jobs`，实时展示 SSE 进度并支持暂停/续跑/取消。
3. 保留离线优先：连不上服务器时自动落本地队列，连上后自动推拉合并。数据线同步作为备用本地方式照常工作。

---

### S3：Mac 原生客户端共享化（彻底告别 `WKWebView` 与旧 Web UI）

1. **抽取 Swift Package `SparkCore`（纯 Foundation，无 UIKit/AppKit）**：
   - 迁入 `apps/mobile-ios/Shared/` 全部 15 个文件 + `apps/mobile-ios/Spark/` 中 68 个无 UIKit 文件里的非视图业务模块（`Vault`、`Library`、`Clips`、`Papers`、`Jottings`、`DocTime`、`SummitDates`、`Annotations`、`MarkRule`、`ReadingNotes`、`TagIndex`、`RelatedIndex`、`TopicSearch`、`ServerClient`、`ServerSync` 等）。
2. **极薄跨平台适配层（处理仅有的 16 个 UIKit 文件）**：
   - 抽离平台原语协议 `PlatformAdapter`（剪贴板、图片解码/缩放、分享、文件选择器、系统颜色/字体）。
   - 重点把 [DocEdits.swift](file:///Users/minxu/Developer/spark/apps/mobile-ios/Spark/DocEdits.swift) 和 [Markdown.swift](file:///Users/minxu/Developer/spark/apps/mobile-ios/Spark/Markdown.swift) 里的 38 处 UIKit 调用收口到 `#if canImport(UIKit)` / `#if canImport(AppKit)`。
3. **重构 `apps/macos`**：
   - 用共享的 SwiftUI 视图替换 `WebPane.swift`（彻底删除 DOM 抓取与 10 个常驻 `WKWebView`）。
   - Mac 端特有能力保留在 `apps/macos`：菜单栏托盘、**一键拉起/停止本地 `spark-server`**、连接本地 Obsidian 库或切换连 Google Cloud 服务端、快捷键与三栏窗口布局、触发本地数据线插件。
4. **有序退场**：
   - 待 Mac 原生与云端运行稳定一个周期后，将 `apps/reader/server.py` HTML 模板、`apps/summit2md/static/app.js`、`apps/notes2insight/static/app.js`、`apps/review/static/` 及 GitHub Issue RPC 归档移除，服务端代码体量可净减 **~15,000+ 行**。

---

## 四、验证策略与防回归底线

1. **S0 全程零破坏**：2,908 项既有测试每批必过，再为新增的 Ollama 锁、`DOC_LOCK`、`web_guard` 安全头、`notes2insight` 路径边界补专项单测。
2. **S1 契约测试**：为 `/api/v1/sync/*` 与 `/api/v1/jobs/*` 建立独立端到端测试（包含：未鉴权 401、路径逃逸 400/403、并发编辑冲突生成 `note-conflicts/`、大 PDF 流式上传去重、进程重启后任务状态恢复、Linux 无 macOS 模块可正常启动）。
3. **S2/S3 双端验收**：保留关键底层格式的 `swiftc` 跨语言对照测试（`.manifest.json` v2、`DocTime`、冲突/墓碑规则），逐步淘汰只服务于旧 Web 渲染的重复对照测试。

---

## 五、接下来怎么动手

建议按最小可验证闭环推进，**先把 S0 拆成 4 个小 PR/批次稳妥落地**（每批跑全量 2,908 测试）：
1. **S0-1**：Ollama 底层锁 + `spark.py`/`cleanup`/`reader` 锁与缓存修复
2. **S0-2**：`web_guard` 统一安全头 + `notes2insight` 路径校验修复
3. **S0-3**：`core/manifest.py` 收口（1b + 1c + `manifest_lock` 读改写区间）
4. **S0-4**：运行态迁出仓库到 `~/.spark` + 清理损坏的 `drive_sync` + 修复 `taihe_sync`/`cable_sync` 锁与频率

确认这份方案后，即可直接按 S0-1 开始落地。

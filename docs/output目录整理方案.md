# output 目录整理方案（定稿）

只出方案，不动真库。清点时间：2026-12-01 22:1x（伦敦时间）。真库 `/Users/minxu/Documents/Obsidian/minxu`，只读访问。
做法和质量线照 `docs/笔记库分层方案.md`：先出计划（dry-run）；`--apply` 前先停服务；在锁里搬；记撤回日志；删东西只进废纸篓；改写链接。

## 0. 用户已定（2026-12-01）

- 整个 `output/` 搬进 `Spark/`，改名为 `Spark/报告/`，下面分 `洞察分析/`、`简报/`、`复盘/`。不设「会议讨论」。
- `简报/` 只放信息订阅生成的信息简报，来源是 `Spark/信息/简报/`。新的信息简报以后直接写进 `Spark/报告/简报/`。
- `CTO简报_欧洲数据中心供电_20260916` 留在「20260916 数据中心供电」那一组里，归 `洞察分析/`，不进 `简报/`。
- 一份报告有几个文件（同名的 `.md`/`.deck.html`/`.pptx`/`.deck.assets/`，自带的来源材料，或几篇同主题的）：建一个文件夹装齐。单文件报告直接放在类型文件夹里。
- 文件夹名统一写成「YYYYMMDD 主题」，日期后面空一格（同 notes/ 里单集文件名的写法）。文件夹里的文件名一律不改。

没选「output 留在原位、只在里面分类」的原因：那样库里会一直有两棵树（`Spark/` 和 `output/`），同步、阅读页、手机都要分两处处理。搬进 `Spark/` 的代价是过渡期多改一些代码（§2.2），改完以后只剩一棵树。

## 1. 清点

### 1.1 现状
- `output/` 第一层有 41 个文件、2 个文件夹（`复盘/`、`Scale Across Discussion at 2026 OCP Summit/`），另有 `.cleanup.json`、`.organization-backups/`、`.DS_Store`。
- `Spark/信息/简报/` 有 13 篇信息简报，另有 `.cache/llm/` 和 `.DS_Store`。

### 1.2 文件夹名（已确认）

`Spark/报告/洞察分析/` 下共 10 个文件夹。里面的文件名都不改。

| # | 拟用文件夹名 | 里面的文件（原名照旧） |
|---|---|---|
| 1 | 20260904 计算终端AI通信趋势 | 综述_计算终端AI通信趋势_20260904 .md .pptx |
| 2 | 20260905 长时程AI与RSI等四个方向 | 综述_长时程AI与RSI等四个方向_20260905 .md .pptx |
| 3 | 20260913 RSI从叙事走向工程实践 | 技术洞察报告_RSI从叙事走向工程实践_20260913 .md .deck.html .pptx |
| 4 | 20260913 分阶段发布与截断验证 | 技术洞察报告_分阶段发布与截断验证_20260913 .md .deck.html .pptx |
| 5 | 20260916 数据中心供电 | 技术洞察报告_数据中心供电_20260916.md、欧洲对照_数据中心供电_20260916.md、CTO简报_欧洲数据中心供电_20260916.md |
| 6 | 20260917 从算力囤积到RL扩展法则 | 技术洞察报告_从算力囤积到RL扩展法则_20260917 .md .deck.html .pptx |
| 7 | 20260918 AI智能体长时程运行的工程约束 | 技术洞察报告_AI智能体长时程运行的工程约束_20260918 .md .deck.html .pptx |
| 8 | 20261015 RSI已走到哪一步 | 技术洞察报告_RSI已走到哪一步_20261015 .md .deck.html .pptx |
| 9 | 20261015 具身智能对芯片的需求画像 | 技术洞察报告_具身智能对芯片的需求画像_20261015 .md .deck.html .pptx |
| 10 | 20261018 跨园区AI训练的scale across工程路线 | 技术洞察报告_跨园区AI训练的scale_across工程路线_20261018.md + 6 个来源子文件夹（原 `output/Scale Across Discussion at 2026 OCP Summit/` 下的全部内容） |

取名规则：
- 日期取原文件名末尾的 8 位日期。
- 主题取原文件名去掉类型前缀（`技术洞察报告_`、`综述_`）和日期后剩下的部分，`_` 换成空格。
- 第 5 组的主题取三篇共同的部分。

10 个名字之间没有重名。
例：`output/技术洞察报告_具身智能对芯片的需求画像_20261015.pptx` → `Spark/报告/洞察分析/20261015 具身智能对芯片的需求画像/技术洞察报告_具身智能对芯片的需求画像_20261015.pptx`。

### 1.3 其余的新旧路径
- **单文件 → `Spark/报告/洞察分析/<原名>`，共 16 个：**
  - 技术洞察报告 12 篇：`2026年中AI技术栈三条断层线`、`AI5芯片被压缩的验证环节`、`AI芯片三大路线的算力突围`、`AI芯片三条路线的分野`、`Long_Horizon`、`初创公司instinct`、`可穿戴与健康AI`、`宠物表情识别的四条技术路线`、`推理成本与Token经济学`、`欧洲沦为美国AI公司的市场`、`负载异构化重构AI_Infra`、`长视野任务的三重瓶颈`。
  - Jeff Dean 3 篇。它们文件名不同，各放各的。
  - `Anthropic研究脉络梳理_20261129.md`。
- **简报 → `Spark/报告/简报/`，共 13 篇，文件名不改。**
  - `.cache/` 一起搬，新简报还能用上缓存。
  - 搬完后 `Spark/信息/简报/` 只剩 `.DS_Store`，把整个文件夹放进废纸篓。
- **复盘：** `output/复盘/` → `Spark/报告/复盘/`，共 6 篇，整个文件夹一起搬。
- **`output/.cleanup.json`：** 写到新位置 `Spark/报告/.cleanup.json`。过渡期旧位置也写一份（§4.3）。
- **`output/.organization-backups/`：** 里面是 1 篇 10-18 的报告旧稿，移进废纸篓（§6 第 3 条）。
- 搬完以后，`output/` 里只剩点开头的文件。

### 1.4 Scale Across 的来源材料是副本
- 6 个子文件夹里都是 `transcript.md`、`metadata.json` 和 `.cache/`（vtt 字幕）。
- 我按 YouTube id 找到 `Spark/会议/2026 OCP Global Summit/*/transcripts/` 下的对应文件，逐个比对正文的英文词序列。
- 4 份逐词相同：Qp0OwKYl6mc（026）、z1xRELMKzrA（138）、5zc5bcxiGYo（104）、6R5ZnYFMNQs（019）。
- 2 份基本相同：LdjbbZV7zCg（140）为 0.998，CS5Iu94q5jE（139）为 0.965。差别来自字幕轨不同（`en-orig`）。
- 结论：6 份都是会议里已有内容的副本。
- 报告里的 6 个 `[[<标题> [<id>]]]` 现在就打不开，因为文件名是 `transcript.md`。搬家不会让它变得更坏。
- 已定：副本原样搬进报告文件夹，不进检索（§6 第 1 条）。

### 1.5 为什么文件名不改
- `[[文件名]]` 照旧能打开。三篇数据中心供电之间的 6 处互链也不受影响。
- md、deck、pptx 在代码里靠「同一文件夹里同名」配对（`notes2insight/server.py:759-760、807、859`，`reader/server.py:979、1499、2366-2371`）。整组一起搬，这部分不用改。
- 阅读页、手机、搜索显示的标题都取正文里的 `# 标题`，不看文件夹名。
- 撤回时按日志原样搬回，不依赖取名规则。

## 2. 代码

新建 `core/output_layout.py`，写法同 `core/layout.py`：只读磁盘，不导入业务模块。内容如下：
- 常量：`REPORTS_DIR="报告"`、`INSIGHT_DIR`、`BRIEF_DIR`、`REVIEW_DIR`。
- 函数：`reports_root(vault_root)`、`brief_dir`、`insight_root`、`is_brief(rel)`、`is_report(rel)`、`folder_name(date, topic, taken)`。
- `reports_root` 的判断：迁移标记 `Spark/报告/.layout` 是个文件，才返回 `Spark/报告`；否则返回 `output`（迁移前行为不变）。
  - 只有一个空的或别人建的 `Spark/报告/`，不算迁移过。
  - 标记由第 6 批的 `--apply` 在最后一步写。写的时机是搬完、别名表写好之后。内容用 `output_layout.marker_content()`。
  - `--undo` 第一步删掉标记，先切回老布局，再往回搬。
  - 标记是点开头的文件，会同步到手机。手机端（第 4 批）用同一个判断。

### 2.1 写文件的地方
| 位置 | 改法 |
|---|---|
| `notes2insight/pipeline.py:934-936`、`output_paths.py:6` | 报告写进 `<报告根>/洞察分析/YYYYMMDD 主题/`，规则见 §5.2 |
| `notes2insight/server.py:288` | YouTube 资料放进同一个文件夹 |
| `summit2md/tracking.py:1277-1278` | 简报目录改用 `brief_dir`。订阅目录不在库里时，保持原来的写法 |
| `tracking.py:1021、1031` | 不改。`relpath` 会自动算出 `../../信息/<订阅>/x.md` |
| `core/review.py:66、892`、`review/server.py:127、264` | 复盘写进 `<报告根>/复盘/` |
| `core/sync_apply.py:30、39`、`remote_tasks.py:405、1180、1602` | 手机交来的复盘和报告：允许 `Spark/报告/`；旧的 `output/…` 按别名表换成新路径 |
| `core/cleanup.py:1247` | 过渡期新旧两处都写 `.cleanup.json` |
| `settings.py:580-583` | notes 的默认输出目录改成 `<报告根>/洞察分析`。真库 `settings.json` 里没有自定义的输出目录，不受影响 |
| iOS `ReportRunner.swift:559`、`ReviewRunner.swift:66`、`DiscussRunner.swift:142` | 手机生成的报告和复盘写到新路径 |

### 2.2 规则、同步、别名表
| 位置 | 改法 |
|---|---|
| `core/layout.py:32-34` | `OTHER_TOP_DIRS` 加「报告」，`RESERVED_NAMES` 随之包含它。不加的话，`layer_of` 会把 `Spark/报告` 判成 legacy，`catalog.place` 会把它当成节目放上书架。真库里目前没有叫「报告」的订阅或节目 |
| `core/vault.py:57-61` | `reports_dir` 改为调用 `output_layout.reports_root`。要逐个核对的调用点：`annotations.py:126、562`、`clips.py:48`、`discuss.py:165、192、345`、`vault_media.py:206`、`notes2insight/server.py:53、996`、`reader/server.py:106` |
| `github_sync.py:31`、`cable_sync.py:80` | `SYNC_DIRS` 过渡期继续保留 `output`，用来把旧路径的删除传到手机，也用来接住老手机写进 `output/复盘/` 的复盘。所有手机换新版后再去掉 |
| `core/vault_moves.py:122`、`normalize` | 加 `files: {旧: 新}` 精确对照，精确匹配优先于前缀。前缀映射：`Spark/信息/简报/`、`output/复盘/`、Scale Across 文件夹 |

### 2.3 列表和分类
| 位置 | 改法 |
|---|---|
| `notes2insight/server.py:744-748`、`activity.py:99-100` | 扫描 `洞察分析/` 下两层，跳过 `简报/` 和 `复盘/` |
| `notes2insight/server.py:411-413、654-658`、`services/notes_run.py:125` | 检索时排除报告根，但保留 `简报/`（§6 第 2 条） |
| `core/search_index.py:54、96-124` | `kind_of` 依次判断 `Spark/报告/简报`、`复盘`、`洞察分析`。来源材料的子文件夹不进检索（§6 第 1 条）。`SUBDIRS` 暂时保留 `output` |
| `core/discuss.py:40、165` | 简报不再按「报告」跳过 |
| `reader/server.py:23、105-137、959-971、1088、1115、1848-1857、2258、2369、2897-2906` | 去掉 `/read/r/` 和 `@r/` 这个第二个根，报告并到 `/read/f/报告/…`。旧的 `/read/r/<路径>` 按别名表 302 跳转到新地址。新增简报列表；书架上的「简报」格改为指向新目录 |
| `tools/search_bench.py:192` | 简报目录改为调用 `brief_dir` |

### 2.4 iOS
- `PathRules.swift:19-20、37、105、107、357-382`：报告根、简报目录、复盘目录都改；`otherTopDirs` 加「报告」。新旧路径都要认。
- `Library.swift:41-42、79-86、185-190`、`LibraryView.swift:229、360-369、440、554`、`LatestView.swift:174`：书架上的报告栏、简报格、复盘页。
- `ReaderPlace.swift:38、70`、`DocEdits.swift:338`、`Vault.swift:1057、1505`、`DiscussRunner.swift:78、90、101`、`TopicSearch.swift:437`。
- `CleanupView.swift:40`：先读新路径，读不到再读 `output/.cleanup.json`。
- `VaultMoves.swift:18-60、99`、`Vault.swift:597、1236`：支持 `files`，并按它在本地复制文件。

### 2.5 界面文字
`summit2md/static/app.js:1585`、`static/settings.js:20`、`tracking.py:7`、`notes2insight/static/app.js:1729-1730`、`review/static/index.html:155`。

### 2.6 核对后不改
`catalog.py:41`、`tags.py:312`、`track_translate.py:24`、`clips.py:41`、`subscriptions_store.py:41`、`remote_tasks.py:674`、`summit2md/server.py:578`、`services/sources.py`、`core/api_v1/*`、`RelatedViews.swift:104`、`TagViews.swift:47`、Mac `Model.swift:210`。
这些都是老位置 `<信息>/简报` 的规则，老库还要用。

## 3. 链接（真库只读统计）

| 种类 | 数量 | 做法 |
|---|---|---|
| 指向要搬文件的 `[[文件名]]` | 8 处，都在 output/ 内部 | 文件名不变，不用改 |
| 指向 output/ 的路径链接、`[[output/…]]`、`obsidian://` | 0 处。查过 Spark/、PPT/、Podcast/、高价值文章、高价值论文、design-system，以及根目录下的 .base/.canvas | 迁移工具 `--apply` 时再扫一遍。发现新增的就改写 |
| 要搬的报告链出去的 `[[Spark/…]]` | 3 处 | 按库根解析，不会断 |
| 要搬的报告链出去的相对链接 | 1 处：`综述_计算终端…` 里的 `../index.md` | 本来就是断的，不改（§6 第 4 条） |
| `.deck.html` | 链出去的都是绝对 `obsidian://` 地址 | 整组一起搬，不用改 |
| `.pptx` | 没法改 | 没有逐个解压核对（未验证） |
| **简报里的 `../<订阅>/x.md`** | **658 处，分布在 13 篇里，指向 17 个订阅** | 改写成 `../../信息/<订阅>/x.md`，复用 `relayout_vault.rewrite_text` |

按路径记着的其它东西：
- `vault-moves.json` 的 `rewritten` 里有 7 个键在 `output/` 下：改成新路径。
- `reading-log.jsonl` 里有 12 条：不改，读的时候按别名表换。
- `.tags.json`、`.related.json`：0 条，不改。
- 全文索引：搬完后刷新。
- 划线、批注：写在文件里，跟着文件走。

## 4. 手机和同步

### 4.1 别名表
- 报告是单个文件换路径，前缀写法表达不了，所以要加 `files`。
- 老服务、老手机读别名表时只取认识的键，`files` 会被跳过。这一点我只核过代码，没有实测（未验证）。

### 4.2 GitHub 镜像
第一次同步时，镜像里会出现 `output/` 少了 73 个文件、`Spark/报告/` 多了 73 个文件。73 = 41 个报告文件 + 13 篇简报 + 6 篇复盘 + Scale Across 的 13 个文件（不算点开头的）。

### 4.3 手机界面
- 书架上的「报告」栏列出 `洞察分析/` 下两层。
- 「简报」格读 `Spark/报告/简报/`。
- 「复盘」页读 `Spark/报告/复盘/`。
- `Spark/报告` 不能被当成节目。
- 手机能不能打开跨文件夹的相对链接，要实测（未验证）。

### 4.4 老版手机
- 报告栏、简报格、复盘页会全部变空。文件没有丢，只是看不到。
- 少了 73 个旧路径，可能触发「少了一大批」保险。保险的门槛我没有核对。
- 老手机会把新复盘写进 `output/复盘/`，要靠别名表和 `SYNC_DIRS` 接住。
- 顺序：**先给手机装新版，再执行 `--apply`。**

## 5. 分批

### 5.1 批次和模型
模型按项目规则选：常规代码用 Sonnet；写文件、同步、数据格式用 Opus；整理文字用 Haiku。

迁移工具新建 `tools/relayout_output.py`，从 `tools/relayout_vault.py` 导入要复用的部分。
原因：relayout_vault 的计划部分只处理 Spark/ 内部（节目、订阅、pending_meetings、show-names）。这次要复用的只有 `Journal`、`undo_records`、`_write_bytes`、`_fsync_dir`、`_trash_dest`、`rewrite_text`、`require_server_down`、`new_snapshot`、`find_resumable`。

| 批 | 内容 | 模型 | 测试 |
|---|---|---|---|
| 1 | `core/output_layout.py`；`layout` 加「报告」；`vault.reports_dir`；`vault_moves` 加 `files`；relayout_vault 的复用函数改成公开名字（行为不变） | Opus（数据格式） | `test_output_layout.py`（取名、重名、新旧判断）；`test_vault_moves.py`（精确匹配优先、链式、没有 `files` 的老表）；`test_layout.py` |
| 2 | §2.1 写文件的地方，含 §5.2 的写入规则 | Opus（写文件） | 新旧布局各跑一遍：`test_tracking.py`、`test_track_brief_option.py`、notes2insight、review、`test_sync_apply*`、remote_tasks |
| 3 | §2.3 列表和分类，含阅读页 `/read/r/` 跳转 | Sonnet | `test_report_routes.py`、reader、search_index、discuss |
| 4 | §2.4 iOS，含 `SYNC_DIRS` 的过渡处理 | Opus（同步） | `test_layout_ios.py`、`test_vault_moves_sync_ios.py`、取名规则的 python↔swift 对照测试；iOS 构建（带字体） |
| 5 | §2.5 界面文字 | Haiku | 字符串检查 |
| 6 | `relayout_output.py`：默认出计划；`--apply` 依次查服务、加锁、记日志、搬、改写简报链接、搬 `.cache`、空文件夹进废纸篓、合并写别名表和 `Spark/.moves.json`、给 `rewritten` 改键、刷新索引，最后写迁移标记 `Spark/报告/.layout`（§2）；`--undo` 先删标记；另有 `--undo`、断电续做、`verify` | Opus（写删文件） | `test_relayout_output.py`：在临时库里按真库结构搭好；apply → verify → undo 后和原样一致；中途崩溃能续做；第二次运行是空计划；目标已存在时停下 |
| 7 | 真库操作：手机装新版 → 按 8760 端口停服务 → dry-run 给用户看 → `--apply` → 起服务验收 | 集成会话，用户在场 | §5.3 |

每批改完，按模板发给集成会话，我不自己提交。第 1、4、6 批各做一轮对抗性审查，只给 diff 和风险清单。

### 5.2 新报告的写入规则（第 2 批）
1. 文件夹名 = `YYYYMMDD` + 一个空格 + 主题。日期取生成当天，和文件名里的日期一致。主题取「分析主题」；没有填就从标题取（同 `pipeline.py:935`）。字符清洗规则和 150 字节上限沿用 `topic_directory`。
2. 新报告一律先建文件夹再写进去（§6 第 5 条）。原因：deck 和 pptx 是之后才生成的，YouTube 资料是之前导入的。如果先单放、以后再搬，阅读记录和任务记录里的路径就会失效。
3. 已经先导入了 YouTube 资料：报告写进同主题、日期最近的那个文件夹。
4. 文件夹已经有别的报告：在名字后面加「 2」「 3」。
5. 文件名规则不变。

### 5.3 验收清单
- [ ] dry-run 和 §1 一致（含 `.organization-backups/` 进废纸篓）：洞察分析下 10 个文件夹（名字和确认过的表一致）+ 16 个文件；简报 13 篇；复盘 6 篇。
- [ ] 服务在跑时执行 `--apply`：拒绝。
- [ ] `output/` 里只剩点开头的文件；`Spark/信息/简报/` 在废纸篓里。
- [ ] 658 处简报链接都指向存在的文件（由 `verify` 逐条检查），在 Obsidian 里能点开。
- [ ] 阅读页：洞察分析下 28 篇 .md 都在；演示和报告能互相跳转，高亮能记回报告；旧的 `/read/r/…` 能跳到新地址。
- [ ] 阅读页和手机：简报 13 篇，里面没有 CTO简报；复盘 6 篇；书架上没有叫「报告」的节目。
- [ ] 新报告落在 `洞察分析/YYYYMMDD 主题/`，deck、pptx 也在这个文件夹里；新简报和手机写的复盘落在新目录。
- [ ] 搜索：简报的种类是「简报」；来源材料副本不会和会议原件一起被搜出来。
- [ ] 手机（iPad 和 Duo 各验一遍）：旧路径上待交的修改落到新路径；没有触发「少了一大批」；清理页能读到。
- [ ] 搬之前已读的报告，搬之后还是已读。
- [ ] `--undo` 后文件、链接、别名表、索引都回到原样。

## 6. 用户已定（第二轮，2026-12-01）
1. Scale Across 的 6 份来源材料副本：原样搬进报告文件夹，不进检索。
2. 简报搬进 `Spark/报告/简报/` 后，仍当检索和讨论的材料。
3. `output/.organization-backups/`（1 篇 10-18 的报告旧稿）：移进废纸篓。
4. `综述_计算终端…` 里本来就断的 `../index.md`：不改。
5. 新报告一律先建「YYYYMMDD 主题」文件夹再写入（§5.2 第 2 条）。
6. §1.2 的 10 个文件夹名已确认，名字里不带「综述」这类类型前缀。

# Spark 智能体与折叠综述：方案（2026-12-04 定）

原型（第二版）：https://claude.ai/artifact/7KBz91VbvnNsG7mjjyPeU1
用户的决定（12-04）：

- 折叠组在列表里用 A 样式（摘要行带篇数）。点它打开这一组的**综述页**，不在原地展开。
- 综述页：上面是智能体写的综述，下面是组里的文章，**默认按主题排**，可以切换成按时间排。文章在综述页里打开，读完回到综述页。每行只出现一次名字（公司名、标题），下面那一句说明不重复名字。
- 综述**第一次点开时生成**，存下来；有新文章进这一组（成员变了）时重写。不在后台自动跑。
- 智能体**默认叫 Spark**，用户可以改名。所有设备共用一个名字。界面上凡是提到它的地方都用当前名字，不写死。
- 入口：Mac 是工具栏按钮加浮层（⌘J；⌘K 是快速跳转）；iPhone 是「最新」右上角按钮加全屏对话。
- **出门也能用**：手机用自己的模型设置、读本机存的文章，说完在手机上马上生效；改动进待交队列，回家交给 Mac，Mac 再核对后写进笔记库。
- 第一版能做的事：折叠、删折叠规则、加标签、去标签（以及只看不改的 query）。**合并标签、合并文章放第二版。**

## 1. 笔记库里的文件

都在 `Spark/` 下，点开头，Obsidian 里看不到，跟着同步走。坏文件读的时候当默认值，写的时候先挪开再写（同 `core/tag_chats.update_store`），不删。

### 1.1 `Spark/.organize-rules.json`（已有，core/organize_rules.py）

不变。

### 1.2 `Spark/.agent.json`（新）

```json
{"version": 1, "name": "Spark"}
```

- name：空白压成一个空格、去掉首尾后 1–12 个字；不合格或没有文件就是 `Spark`。

### 1.3 `Spark/.fold-digests/<rule_id>.json`（新，一条折叠规则一个文件）

```json
{"version": 1,
 "rule_id": "0123456789ab",
 "rule_name": "a16z 投资短讯",
 "members": ["信息/a16z/20261128_Investing in Linq.md", "..."],
 "summary": ["第一段……", "第二段……"],
 "themes": [{"name": "音视频和图像生成", "paths": ["信息/a16z/…", "…"]}],
 "blurbs": {"信息/a16z/20261128_Investing in Linq.md": "把企业里的 iMessage 和短信接进客服系统。"},
 "written_at": 1796411834,
 "written_by": "mac"}
```

- members：生成时这一组的成员，按相对 `Spark/` 的路径排序。**过期的判断**：现在的成员集合和 members 不一样就算过期，打开时重写。
- summary：2–3 段纯文字（不用 Markdown 标题）。讲数量和时间跨度、主要方向、值得注意的、哪些还没读（没读的由客户端按已读记录现算，模型这一段可以不写）。
- themes：3–6 个主题，每篇只归一个主题；归不进去的放「其他」。themes 里的路径都必须在 members 里，members 里的每篇必须恰好出现一次（校验不过就把漏掉的放进「其他」）。
- blurbs：每篇一句话，不带这篇的名字（名字在上面一行已经显示了），中文，40 字以内。
- written_by：`mac`、`iphone`、`ipad`。
- 成员太多时只用最新 60 篇生成，其余归「其他」、blurb 用文件头里的 tldr。
- 文件没了、版本更高、坏了：当没有综述。

## 2. 生成综述（服务端和手机共用一套提示词）

- 提示词在 `core/fold_digest.py` 的 `PROMPT`，手机 Swift 里放同一份文字；测试钉住两边逐字一样（同 `core/paper_read.py` 和 `PaperRead.swift` 的做法）。
- 每篇给模型：路径编号、标题、日期、文件头里的 tldr（没有就用正文开头 400 字）。总长有上限。
- 模型回 JSON：`{"summary": [...], "themes": [{"name", "items": [编号...]}], "blurbs": {"编号": "一句话"}}`；解析、校验后换成路径，写成 1.3 的格式。
- 生成失败：不写文件，页面上显示原因和「再试一次」。

## 3. 服务端（个人版，端口 8760）

- `GET /read/api/fold/<rule_id>`：`{rule, members: [{id, title, date, tldr}], digest 或 null, stale}`。
- `POST /read/api/fold/<rule_id>/digest`：现在生成（或重写），返回 digest。走 `core/llm` 的闸门；Ollama 一次只跑一件。
- `GET /read/fold/<rule_id>`：综述页（HTML），给 Mac 的阅读栏用。没有综述或过期时打开就生成，生成中显示进度。按主题 / 按时间切换。点一篇进 `/read/f/<path>`，阅读页顶上有「回到〈组名〉」。
- `GET /read/api/agent`、`PUT /read/api/agent {name}`：读、改名字（写 `Spark/.agent.json`）。
- `GET /read/spark`：对话页（HTML），给 Mac 的浮层用。用已有的 `/api/tags/organize/chat` 那套接口；显示智能体名字，能改名；卡片能执行、撤销。
- 设备接口（core/api_v1）新任务类型 `organize_plan`：参数 `{op_id: 手机给的 12 位十六进制, plan: {...}, said: "用户那句话"}`。服务端用 `tag_organize.validate_plan` 校验，只收 fold、delete_rule、add_tag、remove_tag；然后执行，跟在 Mac 上点「执行」一样（记日志、可撤销）。
  - fold 的 plan 里带手机给的规则 `id`（12 位十六进制），服务端存规则时**用这个 id**，两边对得上。同样条件的 fold 已经有了、要删的规则已经没了：按成功算（手机已经在本机生效了）。
  - 新任务类型 `organize_undo`：参数 `{op_id}`。按 op_id 找到那次执行，用已有的撤销逻辑精确撤回（加标签只去掉当时真加上的那几篇）。找不到按成功算。
  - 同一个 op_id 交两次只执行一次。

## 4. Mac App

- 列表里 `fold` 字段相同的行收成一行（A 样式：组名、篇数、最新一篇标题、几篇未读和日期跨度），放在组里最新那篇的位置。
- 点这一行：阅读栏打开 `/read/fold/<rule_id>`。
- 工具栏加按钮（显示智能体名字，⌘J），点开浮层，里面是 WebPane 加载 `/read/spark`。名字从 `/read/api/agent` 取。

## 5. iPhone / iPad

- 按本机同步来的 `Spark/.organize-rules.json` 折叠（Swift 照 `core/organize_rules.row_entry` 和 `core/tag_organize._match` 判断；两边用同一份用例 `tests/fixtures/fold_match_cases.json` 钉住一致）。「最新」和订阅列表都折。
- 点折叠行：推出综述页（原生）。读本机的 `.fold-digests/<rule_id>.json`；没有或过期就用手机的模型设置生成，写到本机，再排一件同步存档把这个文件交给 Mac。
- 「最新」右上角加按钮（无障碍标签用智能体名字），推出全屏对话。提示词、解析、校验、预览都在手机上做，读本机的列表和文章。
- 执行：
  - fold、delete_rule：马上改本机的规则文件，列表马上变；同时排一件 `organize_plan` 任务。
  - add_tag、remove_tag：只排 `organize_plan` 任务，卡片显示「待交给 Mac」，交成功前不改本机文章。
  - 撤销：任务还没交就从队列里拿掉、把本机改回去；已经交了就排一件 `organize_undo {op_id}`，本机也马上改回去。
- 改名：改本机 `.agent.json`，排一件同步存档。
- 在家、出门走同一条路（都进队列）；在家时队列马上交。

## 6. 不做（第一版）

- 合并标签、合并文章。
- 语音输入。
- 后台自动生成综述。

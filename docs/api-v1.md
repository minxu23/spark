# `/api/v1/` 接口约定

依据：`docs/电脑端演进方案.md` 决定 8。代码在 `core/api_v1/`。本文写 D1 定下的公共约定和 D2 的任务接口。

## 两个入口

| 入口 | 监听 | 提供 | 防护 |
|---|---|---|---|
| 本机入口 | `127.0.0.1:8760`，明文 HTTP | 现有全部页面和旧接口，加 `/api/v1/` | 本机来源检查（`core/web_guard`）。不要求令牌 |
| 设备入口 | 局域网 `0.0.0.0:8770`，只走 TLS | 只有 `/api/v1/`。别的路径一律 404 | 只接受局域网来源。每个请求都要带令牌 |

- 设备入口默认关。打开它：在设置页「设备入口」一节勾选开关，点「保存设置」，然后重启 Spark。开关对应 `settings.json` 的 `device_entry.enabled`。
- 设置页只改开关。设置页和 `/api/settings` 不返回令牌，不返回私钥。
- 设置页显示这次进程里设备入口的状态：正在运行、没开、没起来（带原因）。证书已经生成时显示证书指纹。打开设置页不会生成证书。
- 设备入口的默认端口是 8770（8761 被本机别的服务占着）。端口用环境变量 `SPARK_DEVICE_PORT` 改。监听地址默认 `0.0.0.0`，用 `SPARK_DEVICE_HOST` 改。
- 设备入口起不来时（例如端口被占），8760 的主服务照常启动。日志里记一行原因，例如「设备入口没启动：监听 0.0.0.0:8770 失败：端口 8770 被占用。主服务照常运行」。证书读不出来时也一样，只记日志。函数：`core.api_v1.device.status()`。

## 来源过滤（设备入口）

- 只接受这些来源 IP：IPv4 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`169.254.0.0/16`、`127.0.0.0/8`；IPv6 `fc00::/7`、`fe80::/10`、`::1`。
- IPv4 映射的 IPv6 地址（`::ffff:a.b.c.d`）按里面的 IPv4 判断。
- 别的来源在接受连接后立刻关掉。这一步在 TLS 握手之前，不占并发名额，不起线程。
- 判定函数：`core.api_v1.device.is_lan_address()`。
- `100.64.0.0/10`（CGNAT 地址，Tailscale 等组网工具用的就是这一段）不在放行范围里，会被拒。
- 监听地址设成 `::`（`SPARK_DEVICE_HOST=::`）时，局域网设备如果用公网 IPv6 地址（如 `2001:` 开头）连进来，也会被拒。要用私有地址（`fd`/`fe80` 开头或 IPv4）连。
- 设备入口不接受明文连接。明文连接在 TLS 握手时被断开，不回任何 HTTP 内容。
- 本机入口不要求令牌。理由：浏览器给图片和页面跳转带不了 `Authorization` 头；本机入口只监听 `127.0.0.1`，来源检查挡住别的网站和 DNS 重绑定。
- 本机入口上带了 `Authorization` 头，服务端也不看。

## 鉴权（设备入口）

- 每个请求带 `Authorization: Bearer <令牌>`。
- 没带令牌、令牌不对、写法不对，都回 401，带 `WWW-Authenticate: Bearer`。
- 鉴权在其他检查之前做。没有令牌时，`/api/v1/` 下不存在的路径也回 401。
- 令牌存在 `SPARK_HOME/device-entry/token`，权限 0600。首次开启设备入口时生成。
- 令牌不写进日志，不写进 `settings.json`，不出现在任何接口返回里。
- 手机在数据线同步时拿到令牌（E1 做）。

## 证书（设备入口）

- 服务端首次开启设备入口时生成自签证书：`SPARK_HOME/device-entry/cert.pem`。私钥是同目录的 `key.pem`，权限 0600。
- 证书用系统的 `openssl` 命令生成：RSA 2048，有效期 3650 天。
- 证书指纹是证书 DER 编码的 SHA-256，写成 64 位小写十六进制，不带冒号。函数：`core.api_v1.credentials.fingerprint()`。
- 手机在数据线同步时拿到指纹（E1 做），以后只认这个指纹，不按系统的证书信任链校验。
- 删掉证书文件会生成新证书。新证书的指纹不同，手机要重新数据线同步。
- 已知限制：两个 Spark 进程同时首次生成证书时，可能各生成一份，后放的那份生效。同一进程内有锁。现在只有一个服务进程，所以不改。

## 错误格式

所有错误都是这个结构：

```json
{"error": {"code": "unauthorized", "message": "需要有效的令牌"}}
```

- `code` 给程序判断。`message` 给人看。
- `message` 不带路径、令牌、异常原文。

已定的 `code`：

| HTTP | code | 什么时候 |
|---|---|---|
| 400 | `bad_path` | 路径参数不合规或越出笔记库 |
| 400 | `bad_client_version` | 版本头写法不对 |
| 400 | `idempotency_key_required` | 写请求没带 `Idempotency-Key` |
| 400 | `bad_idempotency_key` | 幂等键写法不对 |
| 401 | `unauthorized` | 设备入口没有有效令牌 |
| 403 | `forbidden_origin` | 本机入口的来源检查没通过 |
| 404 | `not_found` | 没有这个接口 |
| 405 | `method_not_allowed` | 接口不支持这个方法 |
| 409 | `client_too_old` | 客户端版本过低，写请求被拒 |
| 409 | `idempotency_in_progress` | 同一个幂等键的请求还在执行 |
| 422 | `idempotency_key_reused` | 同一个幂等键用在了不同的请求上 |
| 500 | `internal_error` | 服务端出错 |

任务接口（D2）另用这些 `code`：

| HTTP | code | 什么时候 |
|---|---|---|
| 400 | `bad_request` | 提交的请求体不是 JSON 对象，或 `params` 不是对象 |
| 400 | `unknown_kind` | 提交了不能提交的任务类型 |
| 400 | `unknown_param` | `params` 里有这类任务白名单以外的键 |
| 400 | `bad_path` | `params` 里的路径参数不合规或越出笔记库（规则同「路径规则」一节） |
| 400 | `invalid_request` | 服务函数不接这个请求（例如没勾选内容） |
| 400 | `unsupported_action` | 这类任务没有这个操作（例如复盘不能暂停） |
| 400 | `invalid_state` | 任务眼下的状态不允许这个操作（例如已结束的不能暂停） |
| 404 | `task_not_found` | 没有这个任务，或没有这个任务类型 |
| 409 | `conflict` | 服务函数报冲突（例如输出目录被别的任务占着） |
| 429 | `busy` | 重任务名额满了，稍后再提交 |

## 版本协商

- 客户端每个请求都带 `X-Spark-Client-Version: <正整数>`。这个数是客户端支持的接口格式版本。
- 每个响应都带 `X-Spark-Format-Version: <正整数>`，是服务端的接口格式版本。
- `GET /api/v1/info` 返回 `format_version`（服务端格式版本）和 `min_client_version`（写请求要求的最低客户端版本）。
- 写请求（POST、PUT、PATCH、DELETE）没带版本头，或者版本低于 `min_client_version`：回 409，code 是 `client_too_old`，message 让用户升级 App。
- 读请求可以不带版本头。版本低也照常返回。
- 版本头不是正整数：读写都回 400。
- 现在 `format_version` 是 1，`min_client_version` 是 1。接口有不兼容的改动时，把格式版本加 1。

## 幂等键

- 写请求必须带 `Idempotency-Key`。键是 1 到 200 个可见 ASCII 字符。客户端每次新的操作用一个新键（例如 UUID），重试时用同一个键。
- 同一个键、同样的请求（方法、路径和查询、请求体都一样）：只执行一次。重复提交原样重放第一次的状态码和内容，带 `Idempotency-Replayed: true`。
- 同一个键、不同的请求：回 422。
- 第一次还在执行时又来：回 409，code 是 `idempotency_in_progress`。客户端稍后再试。
- 第一次执行回了 5xx，或暂时性结果（408、409、423、425、429）：不记结果。客户端可以用同一个键重试。
- 记录存在内存里，24 小时过期，最多 10000 条。服务重启后记录清空。
- 版本、鉴权、来源检查没通过的请求不登记。

## 路径规则

路径参数是相对笔记库根目录的规范路径。函数：`core.api_v1.sandbox.resolve(根目录, 相对路径)`，按当前设置的笔记库用 `vault_path(相对路径)`。

- 用 `/` 分段。不以 `/` 开头，不以 `/` 结尾，没有空段。
- 没有以 `.` 开头的段。这条挡住 `.`、`..`，也挡住 `.obsidian`、`.git`、`.trash` 这类目录。`a..b`、`a.` 这样的名字可以用。
- 不含反斜杠、空字节和其他控制字符。
- 不以盘符（例如 `C:`）或 `~` 开头。
- 不超过 1024 个字符。
- 服务端解开符号链接后核对真实位置。真实位置不在笔记库里，就拒绝。笔记库里指向库内的符号链接可以用。
- 不合规回 400，code 是 `bad_path`。

警告：核对之后、读写之前，路径的某一级还可能被换成符号链接。写文件的接口打开文件时要再防一次（见下一节）。

## 给 D3 的安全要求

- 防符号链接的 TOCTOU。写文件时用下面两种做法之一：
  - 从笔记库根目录起逐级打开，每一级都带 `O_NOFOLLOW`（目录用 `O_DIRECTORY | O_NOFOLLOW`，再用 `dir_fd` 打开下一级）；
  - 打开以后用 `fstat` 核对：文件真实位置还在笔记库里，并且和核对时是同一个文件（`st_dev`、`st_ino` 一致）。
- 写临时文件和 `os.replace` 都在目标所在目录里做，不跨目录。
- 定下 Unicode 规范化的规则。macOS 上同一个文件名可能是 NFC，也可能是 NFD。手机和电脑给的写法不同时，要能认成同一个文件，也不能借此建出两个看起来一样的文件。现在的沙箱不做规范化。
- 以 `.` 开头的段已经一律拒绝。确实要放行某个点开头目录时，单独加白名单，并写清理由。
- 大文件上传不要整个读进内存。现在的幂等指纹会读整个请求体，上传接口要换一种指纹（例如客户端给的内容哈希）。

## 接口

### `GET /api/v1/health`

服务活着就回 `{"ok": true}`。设备入口上也要令牌。

### `GET /api/v1/info`

```json
{"server": "Spark", "server_version": "0.1.0", "format_version": 1, "min_client_version": 1, "entry": "device"}
```

`entry` 是 `local` 或 `device`。不返回路径、令牌和用户信息。

### 任务接口（D2）

代码在 `core/api_v1/tasks.py`。两个入口都有；设备入口要令牌。不重复实现：

- 提交走 `core/services/direct.DIRECT`，跟手机任务调同一批服务函数，也跟旧路由调同一个服务函数。
- 详情里的进度走各类任务的状态服务函数。
- 暂停、续跑、取消走 `core/services/job_control`。旧路由（`/summit/api/stop|pause|resume`、`/summit/api/track/stop|pause|resume`、`/notes/api/stop`）也调它。

任务用 `(kind, id)` 认。`kind` 是任务注册表（`core/jobs.REGISTRY`）里的类型。

#### `POST /api/v1/tasks`：提交

请求体：`{"kind": "<提交类型>", "params": {...}}`。`params` 可以不给，不给就是 `{}`。

`params` 只收白名单里的键。多出来的键回 400 `unknown_param`，服务函数不会被调用。代码：`core/api_v1/task_params.py`。

| 提交类型 | 普通字段 | 路径字段 |
|---|---|---|
| `summit` | `entries`、`summit_title`、`content_type`、`source_url`、`do_summary`、`do_speech_script`、`skip_existing`、`summary_length` | `output_dir`（目录） |
| `podcast_update` | `sub_id`、`entry_ids`、`summary_length` | 没有 |
| `track` | `selections`、`summary_length`、`brief` | `output_dir`（目录） |
| `notes` | `topic`、`focus`、`source`、`depth` | `output_dir`（目录）、`notes`（笔记路径列表） |
| `notes_search` | `topic`、`date_from`、`sense`、`senses` | `output_dir`（目录）、`folder`（笔记库里的文件夹） |
| `review` | `kind`、`days`、`months`、`topic`、`tag` | `paths`（笔记路径列表） |

- 路径字段都写成相对笔记库的路径，按「路径规则」一节核对（`sandbox.vault_path`）。绝对路径、`~`、`..`、以 `.` 开头的段、指向库外的符号链接，都回 400 `bad_path`。列表里有一项不合规，整个请求就被拒。
- 目录字段核对后换成库内的绝对路径，再交给服务函数。笔记路径和 `folder` 核对后原样交相对路径，因为服务函数按相对笔记库的路径认笔记。
- 路径字段不给时，用电脑上设置的默认目录。
- 不收的字段：模型后端和密钥（`backend`、`api_key`、`api_base`、`model` 等），一律用电脑上的设置。`notes` 的 `root` 也不收，笔记库固定是设置里的那个。`summit` 的 `from_job`、`collection` 也不收。
- `entries` 里每一条的字段不逐个核对。条目 id 由 `meeting_run.start` 查；标题会被清洗成文件夹名。

| 提交类型 | 服务函数 | 对应的旧路由 | 落在哪类任务 |
|---|---|---|---|
| `summit` | `meeting_run.start` | `POST /summit/api/run` | `summit` |
| `podcast_update` | `subscription_run.update_podcast` | `POST /summit/api/subscriptions/<id>/update` | `summit` |
| `track` | `subscription_run.track_run` | `POST /summit/api/track/run` | `track` |
| `notes` | `notes_run.run` | `POST /notes/api/run` | `notes` |
| `notes_search` | `notes_run.search` | `POST /notes/api/search` | `notes` |
| `review` | `review_run.run` | `POST /review/api/run` | `review` |

- `podcast_update` 要在 `params` 里给 `sub_id`。
- 名额满时，`podcast_update` 先回 429，再联网拉单集列表。这一步只查不占；真正占名额仍在启动任务时做。理由：查名额不需要新的状态，比按分钟限次数简单，也不用调阈值。
- 成功回 202：`{"kind": "summit", "id": "<任务号>"}`，带 `Location: /api/v1/tasks/<kind>/<id>`。
- 别的类型回 400 `unknown_kind`。
- 必须带 `Idempotency-Key`。同一个键、同样的请求体只起一个任务，重复提交重放第一次的 202。同一个键换了请求体回 422。
- 名额满了回 429 `busy`，不记幂等结果。同一个键稍后重试会真的再提交一次。
- 服务函数出错回 500 `internal_error`，不带异常原文。字段类型不对回 400 `invalid_request`，话是「请求参数格式不对」。

#### `GET /api/v1/tasks`：列表

```json
{"tasks": [{"kind": "track", "id": "…", "stage": "running", "done": false, "paused": false, "created_at": 1764500000.0}]}
```

- 列出注册表里有表的各类任务（`cleanup` 只登记了计数，不列）。
- 没结束的在前。同一组里 `created_at` 新的在前。
- 只给这 6 个字段。`stage` 没有时取记录里的 `phase`（剪藏任务），都没有是 `null`。
- 已结束的任务按各类任务原有的规则清掉，清掉以后不再列出。

#### `GET /api/v1/tasks/<kind>/<id>`：详情

列表里那 6 个字段，加 `progress`。`progress` 只给白名单里的字段：

| kind | 给的字段 |
|---|---|
| `summit` | `log`、`stage`、`current`、`total`、`done`、`error`、`result`、`paused`、`pause_after_current` |
| `track` | `log`、`stage`、`current`、`total`、`done`、`error`、`result`、`stop_requested`、`paused`、`brief`、`selections` |
| `notes` | `kind`、`stage`、`current`、`total`、`message`、`log`、`done`、`ok`、`error`、`result`、`topic`、`focus`、`note_count` |
| `review` | `kind`、`stage`、`done`、`ok`、`error`、`result` |

- 不返回本机路径。`log_file`、`materials`、`config` 这类字段不给。
- 留下的字符串里，笔记库里的绝对路径换成相对笔记库的路径；笔记库本身写成 `.`；主目录里的换成 `~/…`。错误的 `message` 也这样换。
- 笔记库和主目录以外的绝对路径（例如外接盘）不换。

进度来源：

| kind | `progress` 来自 | 等于旧路由 |
|---|---|---|
| `summit` | `meeting_run.status` | `GET /summit/api/status/<id>` |
| `track` | `subscription_run.track_status` | `GET /summit/api/track/status/<id>` |
| `notes` | `notes_run.progress` | `GET /notes/api/progress/<id>` |
| `review` | `review_run.progress` | `GET /review/api/progress/<id>` |
| 别的 | `null` | — |

没有这个任务、没有这个类型，都回 404 `task_not_found`。

#### `POST /api/v1/tasks/<kind>/<id>/pause|resume|cancel`

成功回 `{"ok": true}`。必须带 `Idempotency-Key`。规则跟旧路由一样：

| kind | 暂停 | 续跑 | 取消 |
|---|---|---|---|
| `summit` | 已结束的不能暂停 | 总是成功 | 已结束的也成功；放开暂停 |
| `track` | 已结束、正在停止、过了最后一个暂停点的不能暂停 | 总是成功 | 已结束的也成功；放开暂停 |
| `notes` | 不支持 | 不支持 | 只标停止，不改暂停 |
| 别的 | 不支持 | 不支持 | 不支持 |

- 不支持回 400 `unsupported_action`，记录不动。选 400 不选 409：这是请求本身不对，重试也不会变；409 在幂等规则里算暂时性结果，不记。
- 状态不允许回 400 `invalid_state`，`message` 跟旧路由的话一样。
- 没有这个任务、没有这个类型，回 404 `task_not_found`。
- 暂停在当前这一条做完后生效。会议任务的「预约暂停」（`pause_after_current`）只在网页上有，这里不提供。

### 只读数据接口（D4）

只给阶段 E 的手机用。手机今天读同步来的文件；其中 `.tags.json`、`.related.json` 以点开头，文件同步接口读不到，订阅列表是数据线同步时现写的副本。所以从这里取。代码在 `core/api_v1/library.py`。

- 没有搜索接口：手机的搜索和主题检索都在手机本地跑。
- 没有写接口：手机只读标签和推荐。检查订阅是任务（`type: "check"`），走任务接口。
- 返回里的路径都相对笔记库，不含本机绝对路径。

`GET /api/v1/subscriptions`

返回 `{"subscriptions": [...]}`，内容和数据线同步给手机的一样（`core.cable_sync.export_subscriptions`）。每项有 `id`、`name`、`url`、`kind`、`source_type`、`category`、`skip_shorts`、`folder`、`ignored_ids`。`folder` 相对笔记库；在笔记库外面的是空串。

`GET /api/v1/tags`

返回标签索引，格式同 `Spark/.tags.json`：`{"version": 1, "aliases": {}, "kinds": {}, "docs": {}, "sources": {}}`。`docs` 的键相对 `Spark/`。文件没有或坏了，各表为空。

`GET /api/v1/related`

- 不带 `path`：返回整份推荐，格式同 `Spark/.related.json`：`{"version": 1, "docs": {"<主文件，相对 Spark/>": [{"p": "...", "r": "共同：..."}]}}`。
- 带 `path`（相对笔记库，例如 `Spark/剪藏/x.md`）：返回 `{"path": "...", "items": [{"path": "Spark/剪藏/y.md", "reason": "共同：..."}]}`。`items` 里的 `path` 也相对笔记库。不是条目、没有推荐、推荐的那篇已经不在了，都返回空列表。
- `path` 走路径沙箱：不合规或越界回 400 `bad_path`。推荐文件里写了越界路径的那一条丢掉。

## 其他

- 服务端单进程多线程。设备入口的 TLS 握手在每个连接自己的线程里做。
- 设备入口防慢速连接：
  - 同时处理的连接最多 32 个。超出的连接在接受后立刻关掉。
  - 从接受连接起，握手加读完请求头最多 15 秒。超时由看门狗线程断开。
  - 每次读的超时是 10 秒。
  - 一个连接只处理一个请求（HTTP/1.0），不保持连接。
- 每个响应带 `Cache-Control: no-store` 和安全响应头（CSP、`nosniff`、`Referrer-Policy`）。

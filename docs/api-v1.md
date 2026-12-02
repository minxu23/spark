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
- 手机在数据线同步时拿到令牌（见下一节「手机怎么拿到连接信息」）。

## 证书（设备入口）

- 服务端首次开启设备入口时生成自签证书：`SPARK_HOME/device-entry/cert.pem`。私钥是同目录的 `key.pem`，权限 0600。
- 证书用系统的 `openssl` 命令生成：RSA 2048，有效期 3650 天。
- 证书指纹是证书 DER 编码的 SHA-256，写成 64 位小写十六进制，不带冒号。函数：`core.api_v1.credentials.fingerprint()`。
- 手机在数据线同步时拿到指纹，以后只认这个指纹，不按系统的证书信任链校验。
- 删掉证书文件会生成新证书。新证书的指纹不同，手机要重新数据线同步。
- 已知限制：两个 Spark 进程同时首次生成证书时，可能各生成一份，后放的那份生效。同一进程内有锁。现在只有一个服务进程，所以不改。

## 手机怎么拿到连接信息（E1）

- 整个数据线同步的最后一步，电脑写一份 `server.json` 进手机 App Group 的 `Library/Caches/Spark/server-link/`。代码：`core.cable_sync.push_server_link()`。放在 Caches 下，iOS 不把它放进 iCloud 备份和本机备份。
- 内容：`version`（1）、`format_version`、`token`、`fingerprint`、`port`、`hosts`、`generated_at`。`hosts` 先放 `<本机名>.local`，再放 `is_lan_address` 为真的局域网 IPv4（不含 127/8 和 `utun*`），最多 6 个。
- 只在设备入口已开、证书和令牌都已生成时写。没开时不写，手机上旧的那份不动，日志记一行「设备入口没开，没给手机发连接信息」。同一句不重复记。
- 这一步只读，不生成令牌和证书。出错只记日志，这次同步照常算成功。同步结果里 `server_link` 是 `sent`、`off`、`no_cert`、`no_token`、`bad_cert`、`bad_port`、`failed` 或 `unsupported`。
- 本地临时文件 0600，放在 0700 的临时文件夹里，推完就删。日志里没有令牌；推送报错里万一带了令牌，换成 `***`。
- 这个文件夹不在拉回的范围里（`outbox/`、`readlog/`、`pdfs/`），也不在手机那份笔记库里。所以它不会回到电脑，不会进笔记库，不会被 GitHub 推送。
- 手机读到后，令牌和指纹存钥匙串（只在本机、第一次解锁后可读），地址和端口存 UserDefaults，然后删掉这份文件。代码：`apps/mobile-ios/Spark/ServerLink.swift`。
- 手机客户端：`apps/mobile-ios/Spark/ServerAPI.swift`。只比对证书 DER 的 SHA-256；候选地址依次试，上次连上的排最前；连接超时 3 秒，不自动重试；不跟随重定向。每个请求带 `X-Spark-Client-Version: 1`。
- 手机只在家里局域网直连。出门时显示「连不上」，不回退到 GitHub，也不放行 Tailscale（`100.64.0.0/10` 照旧被拒）。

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

同步接口（D3）另外用到的 `code`：

| HTTP | code | 什么时候 |
|---|---|---|
| 400 | `bad_hash` | 没带 `X-Content-SHA256`，或者写法不对 |
| 400 | `incomplete_body` | 请求体没传完（不记幂等结果） |
| 400 | `hash_mismatch` | 请求体跟 `X-Content-SHA256` 对不上（不记幂等结果） |
| 400 | `bad_encoding` | 推送的正文不是 UTF-8 |
| 400 | `bad_if_match` | `If-Match` 写法不对 |
| 400 | `bad_edit_header` | `X-Spark-Edit` 不是 JSON 对象、有不收的字段、有非 ASCII 字符或太长 |
| 400 | `bad_request` | 请求格式不对（例如批量下载的 `paths`、`Content-Length` 写法） |
| 404 | `file_not_found` | 文件不存在，或者不在同步范围里 |
| 409 | `conflict` | 两边都改过（推送存了冲突副本；删除没删） |
| 409 | `taken` | 手机新建的一篇跟电脑上同名的另一篇撞名（存了冲突副本） |
| 410 | `gone` | 电脑上已经没有这篇了 |
| 411 | `length_required` | 上传类接口没带 `Content-Length` |
| 413 | `payload_too_large` | 超过大小上限 |
| 422 | `rejected` | 电脑收不了这份内容（规则同数据线结果里的 `rejected`） |
| 500 | `vault_unavailable` | 没有设置笔记库 |
| 503 | `sync_busy` | 笔记库同步锁被占，等了 10 秒没拿到 |
| 507 | `conflicts_full` | 冲突副本文件夹超过总量上限，这次没存副本 |
| 507 | `readlog_full` | 电脑上的阅读记录超过总量上限，这次没收 |
| 503 | `file_changing` | 下载时文件正在被就地改写 |

一件发件箱任务、阅读设置（E2）另外用到的 `code`：

| HTTP | code | 什么时候 |
|---|---|---|
| 400 | `unknown_type` | `/sync/item` 的 `type` 不在白名单里 |
| 400 | `bad_request` | 请求体不是 JSON 对象；阅读设置格式不对或太长 |
| 503 | `item_unavailable` | 电脑上没加载存信息跟进、节目的模块（不记幂等结果，稍后重试） |

## 版本协商

- 客户端每个请求都带 `X-Spark-Client-Version: <正整数>`。这个数是客户端支持的接口格式版本。
- 每个响应都带 `X-Spark-Format-Version: <正整数>`，是服务端的接口格式版本。
- `GET /api/v1/info` 返回 `format_version`（服务端格式版本）和 `min_client_version`（写请求要求的最低客户端版本）。
- 写请求（POST、PUT、PATCH、DELETE）没带版本头，或者版本低于 `min_client_version`：回 409，code 是 `client_too_old`，message 让用户升级 App。
- 读请求可以不带版本头。版本低也照常返回。
- 版本头不是正整数：读写都回 400。
- 现在 `format_version` 是 1，`min_client_version` 是 1。接口有不兼容的改动时，把格式版本加 1。

## 请求体上限

- 整个应用设了 `MAX_CONTENT_LENGTH`：51 MB（最大的合法请求体是 50 MB 的论文 PDF，再留 1 MB）。werkzeug 按它拦 `Content-Length` 和分块传输，超过回 413 `payload_too_large`。
- 幂等指纹要读整个请求体的写请求（`/sync/files`、D2 的任务提交这类小请求体的 POST）：算指纹之前先看 `Content-Length`，超过 1 MB 回 413，不读请求体。接口函数可以用 `max_body` 属性另定上限。分块传输、不带 `Content-Length` 的回 411。
- 流式上传的接口（推送一篇、上传附件、交阅读记录）不读请求体算指纹，由各自的上限先拦（见「同步接口」）。

## 幂等键

- 写请求必须带 `Idempotency-Key`。键是 1 到 200 个可见 ASCII 字符。客户端每次新的操作用一个新键（例如 UUID），重试时用同一个键。
- 同一个键、同样的请求（方法、路径和查询、请求体都一样）：只执行一次。重复提交原样重放第一次的状态码和内容，带 `Idempotency-Replayed: true`。
- 同一个键、不同的请求：回 422。
- 第一次还在执行时又来：回 409，code 是 `idempotency_in_progress`。客户端稍后再试。
- 第一次执行回了 5xx，或暂时性结果（408、409、423、425、429）：不记结果。客户端可以用同一个键重试。
- 已完成的结果落盘（E2）：`SPARK_HOME/api-idempotency.sqlite3`（SQLite，WAL），两个入口分开记。30 天过期，每个入口最多 10000 条，超了先删最早到期的。服务重启后照样重放。「执行中」只在内存里：进程没了，重启后同一个键当成新的照常执行。库文件坏了挪开（`.corrupt-<时间>`，不删）再新建；打不开、写不进只记日志，退回只存内存。代码：`core/api_v1/idempotency.py`。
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

D3 怎么做的（详见下一节「同步接口」）：

- 读文件：从根目录起逐级 `O_NOFOLLOW` 打开，用 `fstat` 确认是普通文件。
- 写文件：拿到同步锁以后再跑一遍路径沙箱，跟锁外的结果对不上就不写。实际写入沿用数据线的写法（`atomic.write_text`：同目录临时文件加 `os.replace`；附件用 `atomic.copy_new`：同目录临时文件加硬链接，不覆盖）。剩下的窗口：再核对之后、打开之前，本机别的程序把某一级换成符号链接。客户端没有建符号链接的接口，所以只有本机的程序能做到。
- Unicode：不做规范化，见「同步接口 → 公共规则」。
- 上传接口的幂等指纹用 `X-Content-SHA256`，不读请求体（接口函数的 `idempotency_body = False`）。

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
- 暂停、续跑、取消走 `core/services/job_control`。旧路由（`/summit/api/stop|pause|resume`、`/summit/api/track/stop|pause|resume`、`/insight/api/stop`）也调它。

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
| `notes` | `notes_run.run` | `POST /insight/api/run` | `notes` |
| `notes_search` | `notes_run.search` | `POST /insight/api/search` | `notes` |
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
| `notes` | `notes_run.progress` | `GET /insight/api/progress/<id>` |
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

### 手机组合任务、转写批次（E3）

手机直连服务端以后，「处理链接」「检查订阅」「洞察分析」「清理」不再交给 GitHub Issue 或数据线发件箱，改从 `POST /api/v1/tasks` 提交。复盘用上面已有的 `review` 类型。代码：`core/services/remote_run.py`（组合任务）、`core/services/transcribe_run.py`（转写批次）。

| 提交类型 | 做什么 | 普通字段 | 路径字段 | 落在哪类任务 |
|---|---|---|---|---|
| `link` | 处理一个链接 | `url`、`dest`、`summary_length` | `dest.folder`（Spark/ 下一层文件夹名） | `remote` |
| `check` | 检查订阅，新的直接处理 | `subscriptions`、`max_new`、`summary_length` | 没有 | `remote` |
| `report` | 按主题自动选材料洞察分析 | `topic` | `scope`（Spark/ 下一层文件夹名） | `remote` |
| `image_cleanup` | 清理工具：扫描，或按人的选择清理 | `action`、`key`、`scan_id`、`certain`、`merge` | `clean`、`keep`、`delegate`（图片路径列表；`delegate` 也可以是 `"all"`） | `remote` |
| `transcribe` | 开始一批转写（没有字幕的节目） | 没有 | 没有 | `transcribe` |

- 字段跟手机交给 GitHub Issue 的 `spark-task` 一样，校验也是同一个函数（`core/remote_tasks.parse_task`）。内容不对回 400 `invalid_request`，`message` 是那个函数的原话（例如「Spark/ 下没有文件夹「X」」）。
- `dest` 是对象，只收 `kind`、`folder`。多的键回 400 `unknown_param`。
- 文件夹名只能是一段（不含 `/`），按 `Spark/<名字>` 过「路径规则」一节的沙箱。图片路径每一项都过沙箱，最多 5000 项。不合规回 400 `bad_path`。
- 清理叫 `image_cleanup`，不叫 `cleanup`：`cleanup` 是注册表里清理工具自己的计数类型，不能从这里提交。
- 执行用 `core/remote_tasks.Runner`，跟 GitHub、数据线两条路是同一套。没有另写一份。

名额（Busy）：

- 组合任务自己不占重任务名额。它起的子任务（会议、信息跟进、检索、报告、转写）照旧在各自的服务函数里占名额、占 Ollama 闸门。
- 提交时先看名额，只看不占：`link`、`check` 看 summit2md 的名额，`report` 看 notes2insight 的名额，`image_cleanup` 看清理工具在不在跑。满了回 429 `busy`，`message` 是名额对象的那句话。不记幂等结果。
- 没跑完的组合任务最多 4 个。多了也回 429 `busy`。
- 提交成功以后、子任务起来之前名额被占了：任务记成「电脑在忙，稍后自动再试」（`state` 是 `waiting`），等 120 秒从头再跑一遍。等的时候能取消。
- 手机收到 429 时留在离线队列里，显示「电脑在忙，稍后自动再交」。
- 清理工具看「有没有别的任务在跑」时，没结束的组合任务照数（夹在两个子任务之间的空档也算），只不数清理类的组合任务自己。

进度：`GET /api/v1/tasks/remote/<id>` 的 `progress` 给这些字段，跟数据线任务结果一样（`core/cable_sync.PROGRESS_KEYS`）：

`title`、`state`、`text`、`updated_at`、`started_at`、`current`、`total`、`step`、`item`、`subject`、`part`、`parts`，另加 `child`（当前子任务 `{"kind", "id"}`，没有是 `null`）。

- `current`、`total`：当前子任务里做到第几条、一共几条。检查订阅时只算当前这个订阅。
- `part`、`parts`：检查订阅（`check`）时，整个任务做到第几个订阅（从 1 数）、一共勾了几个。别的任务是 `0`（数据线结果里没有这两项）。
  换到下一个订阅时，`current`、`total` 写回 `0`，`subject` 换成这个订阅的名字。
  手机算整个任务的进度：`((part - 1) + (current - 1) / total) / parts`；`total` 是 `0` 时按 `(part - 1) / parts`。
  老版手机不认这两项，照旧按 `current`、`total` 画。GitHub 那条路的状态评论里也带这两项。

- `state`：`waiting`（刚收到，或在等名额）、`running`、`paused`、`done`、`failed`、`stopped`。摘要里的 `stage` 跟它一样。
  暂停接口一回 ok，`state` 就是 `paused`；续跑后写回 `running`（在等名额的写回 `waiting`）。
  服务重启时没跑完的（摘要里 `stage` 是「中断」）：`state` 给 `failed`，`text` 是中断的原因。
- `text`：给人看的一句话。完成是「完成：……」，失败是「没成功：……」。意外出错只写「没成功：意外错误，详情看电脑上的日志」，异常原文只进日志。
- 子任务也会出现在列表里。手机按 `child` 把它跟组合任务对上，不重复显示。

暂停、续跑、取消：

| kind | 暂停 | 续跑 | 取消 |
|---|---|---|---|
| `remote` | 已结束、正在停止的不能暂停 | 总是成功 | 已结束的也成功；放开暂停 |
| `transcribe` | 已结束、正在停止的不能暂停 | 总是成功 | 已结束的也成功（同旧路由 `/summit/api/transcribe_queue/stop`）；放开暂停 |

- 组合任务的线程把暂停、续跑、取消转给当前子任务（子任务这类支持才转，最多晚 5 秒）。转写批次的子任务也能暂停、续跑。洞察分析的子任务只能停不能暂停：暂停在它跑完后生效。
- 暂停中不起下一个子任务。取消后不再起子任务。

转写批次：

- 走 `core/services/transcribe_run.start`。旧路由 `/summit/api/transcribe_queue/start` 和自动转写也调它，行为不变。
- 语音识别没配好：回 400 `asr_unavailable`，`message` 是识别后端给的那句（例如「没有配置语音识别……」）。不建记录，不占名额。旧路由不查这一条，照旧开始、在日志里写明原因。
- 没有等转写的条目：回 400 `invalid_request`「没有等转写的条目」。已经有一批在跑：回 409 `conflict`。名额满：回 429 `busy`。
- 详情的 `progress`：`log`、`stage`、`current`、`total`、`done`、`error`、`result`、`stop_requested`、`paused`。
- 暂停在当前这一条做完后生效（条目之间、文件夹之间停下），等的时候让出 Ollama 闸门，停止能打断等待。暂停中 `stage` 是 `paused`。续跑后：在文件夹之间、信息订阅的条目之间暂停的，`stage` 回到 `running`；在会议、节目文件夹里的条目之间暂停的，回到流水线当时的阶段（例如 `subtitle`）。客户端判断暂停看 `paused`，不要只看 `stage`。旧路由 `/summit/api/transcribe_queue/status/<id>` 也多了 `paused`。

#### `GET /api/v1/transcribe-queue`

```json
{"count": 3, "seconds": 7200, "unknown": 0, "text": "3 条等转写，共 2.0 小时", "job_id": null}
```

`job_id` 是正在跑的那一批，没有是 `null`。每次现扫处理记录，客户端别轮询它。

带 `?detail=1`（Mac 的原生转写队列用）时另给三项，不带时跟上面一样。服务函数是 `core/services/transcribe_run.queue_detail`：

```json
{"count": 3, "seconds": 7200, "unknown": 0, "text": "3 条等转写，共 2.0 小时", "job_id": null,
 "items": [{"rel": "播客/节目甲", "source": "节目甲", "kind": "series", "entry_id": "e2",
            "title": "第二期", "seconds": 1800, "speech": true, "summary": true}],
 "truncated": false,
 "asr": {"ready": true, "label": "语音识别服务", "problem": ""}}
```

- `items`：每一条，按文件夹、条目 id 排，最多 500 条（多了 `truncated` 是 `true`，`count` 仍是全部条数）。`rel` 是文件夹相对 `Spark/` 的路径，不在 `Spark/` 下（设置里另填的输出目录）给空串，不露本机绝对路径；`source` 是文件夹名；`seconds` 是 0 表示时长不知道；`speech`、`summary` 是这条要不要整理稿、小结。
- `asr`：`ready` 是现在能不能识别；`label` 是后端的名字（「语音识别服务」「云端语音识别（模型名）」，不含地址，没配置是空串）；`problem` 是用不了的原因（同提交 `transcribe` 时 400 `asr_unavailable` 的那句）。

重启：组合任务的记录跟别的任务一样落盘。没跑完的读回来标成「中断」，不会自己再跑。手机上点「重试」用新的幂等键，是一个新任务。

手机端怎么用（E3）：

- 配对以后，任务（`link`、`check`、`report`、`review`、`cleanup`、`transcribe`）写进服务端离线队列（kind 是 `task`），由主 App 交。幂等键是队列那件的 id。分享扩展只写队列，不联网。同步类（含 `images`）走 E2，见「手机端怎么用（E2）」。
- 任务件只由主 App 的任务发队交（`Shared/ServerTasks.swift`）；同步件只由 E2 的同步发队交。两边互不删、不改写对方的件。
- 交成功的服务端任务号记在 App Group 的 `Library/Spark/server-tasks.json`。记着的件不再交。
- 422 `idempotency_key_reused`：换一个新键（payload 的 `idem_key`）马上再交一次；换过键还是 422，整个任务队列停下，这件留着不删。同 E2。
- 幂等记录落盘、保留 30 天：手机没收到 202 就断了，30 天内用同一个键重交，服务端重放第一次的 202，不会再起一个任务。只有第一次提交还在执行时服务端进程没了，重交才会当成新的。

### 只读数据接口（D4）

只给阶段 E 的手机用。手机今天读同步来的文件；其中 `.tags.json`、`.related.json` 以点开头，文件同步接口读不到，订阅列表是数据线同步时现写的副本。所以从这里取。代码在 `core/api_v1/library.py`。

- 没有搜索接口：手机的搜索和主题检索都在手机本地跑。
- 没有写接口：手机只读标签和推荐。检查订阅是任务（`type: "check"`），走任务接口。
- 返回里的路径都相对笔记库，不含本机绝对路径。

`GET /api/v1/subscriptions`

返回 `{"subscriptions": [...]}`，内容和数据线同步给手机的一样（`core.cable_sync.export_subscriptions`）。每项有 `id`、`name`、`url`、`kind`、`source_type`、`category`、`skip_shorts`、`folder`、`ignored_ids`。`folder` 相对笔记库；在笔记库外面的是空串。

`GET /api/v1/sources`

返回 `{"sources": [...]}`，列出笔记库里所有上书架的来源（播客、信息源、会议及其他，排除专题子目录），按 `latest` 降序。服务函数在 `core/services/sources.py`。每项有：

- `rel`：相对 `Spark/` 的文件夹路径（可直接传给 `read/api/items?place=<rel>`），不含本机绝对路径；
- `name`：文件夹名；
- `kind`：`core/catalog` 认出的种类（`series` / `track` / `summit` / `other`）；
- `count`：整数，书架条目数（条目 + 散文档，同 `core.catalog.shelf_count`，不含未归档）；
- `latest`：浮点数，目录内 `.md` 文件的最新修改时间（没有 `.md` 时为 `0.0`）；
- `unread`：整数，未读条数，复用 `core.readlog.read_paths` 与 `core.readlog.is_read`，与阅读页 `read/api/items?place=<rel>` 里 `read == false` 的条数一致；
- `category`、`source_type`：来自订阅列表，未匹配或为空时是空串；
- `year`：仅 `kind == "summit"` 时返回整数年份（名称里有独立 4 位 `19xx`/`20xx` 年份时取最新年份，否则取 `latest` 对应年份，空目录为 `null`）；非会议一律为 `null`；
- `cover`：布尔值，本机 `SPARK_HOME/cache/covers/` 里是否已有缓存好的封面图（未取到或会议为 `false`）。

`GET /api/v1/sources/cover?rel=<相对 Spark/ 的路径>`

返回该来源缓存好的封面原图（`Content-Type` 为原图类型），响应带 `Cache-Control: private, max-age=86400`。服务函数在 `core/services/covers.py`。

- `rel` 走路径沙箱（`sandbox.check_relative` + `sandbox.vault_path("Spark/" + rel)`）：不合规、含 `.` / `..`、绝对路径或指向库外的符号链接回 400 `bad_path`。
- 没有缓存封面（未拉取、拉取失败或会议）回 404 `cover_not_found`。
- 封面由服务端在后台补拉到 `SPARK_HOME/cache/covers/`，不写笔记库，不阻塞启动。服务运行期间定期跑：每轮最多 20 个，补满 20 个就 10 分钟后再跑一轮，补齐后 6 小时看一次；播客先补；30 天刷新，失败 7 天内不重试。
- 外发规则：`UA: Spark/1.0`；单张超时 10 秒、上限 2 MB；只收 `image/*`；只跟 `http`/`https` 跳转；不连回环、私有、链路本地地址（跳转后的也查）。
- 图片要求：认得出宽高（PNG、JPEG、GIF、WebP、AVIF），短边至少 120px，长宽比不超过 1.3；`.ico`、SVG 不收。不合格就试下一个候选，都不行就没有封面。
- YouTube 的播放列表和单个视频先找到所属频道，取频道头像，不用视频截图。信息类 RSS 先取频道图，再看网站首页。

`GET /api/v1/tags`

返回标签索引，格式同 `Spark/.tags.json`：`{"version": 1, "aliases": {}, "kinds": {}, "docs": {}, "sources": {}}`。`docs` 的键相对 `Spark/`。文件没有或坏了，各表为空。

`GET /api/v1/related`

- 不带 `path`：返回整份推荐，格式同 `Spark/.related.json`：`{"version": 1, "docs": {"<主文件，相对 Spark/>": [{"p": "...", "r": "共同：..."}]}}`。
- 带 `path`（相对笔记库，例如 `Spark/剪藏/x.md`）：返回 `{"path": "...", "items": [{"path": "Spark/剪藏/y.md", "reason": "共同：..."}]}`。`items` 里的 `path` 也相对笔记库。不是条目、没有推荐、推荐的那篇已经不在了，都返回空列表。
- `path` 走路径沙箱：不合规或越界回 400 `bad_path`。推荐文件里写了越界路径的那一条丢掉。

## 同步接口（D3）

代码在 `core/api_v1/sync.py`。两个入口都挂。这里只是传输方式：收不收、冲突、冲突副本、墓碑、废纸篓的规则跟数据线同步是同一套（决定 7）。规则本身在 `core/sync_apply.py` 和 `core/remote_tasks.py`，本节不重复。

### 公共规则

- 写笔记库时拿笔记库同步锁（`core/sync_lock`），跟数据线、GitHub 同步互斥。锁被占时最多等 10 秒，等不到回 503，code 是 `sync_busy`，带 `Retry-After`。客户端用同一个幂等键重试。
- 写进笔记库以后按实际写了什么发「笔记库变了」，来源名是 `api_sync`。没写（已经是这一版、冲突只存了副本）不发。
- 上传类接口（推送一篇、上传附件、交阅读记录）必须带 `Content-Length` 和 `X-Content-SHA256`（请求体的 SHA-256，64 位小写十六进制）。
  - 没带 `Content-Length`：411，`length_required`。不收分块传输。
  - 超过上限：413，`payload_too_large`。在读请求体之前就回。
  - 哈希写法不对：400，`bad_hash`。
  - 请求体没传完：400，`incomplete_body`。哈希对不上：400，`hash_mismatch`。这两种不记幂等结果，客户端用同一个键重传。
- 上传类接口的幂等指纹不读请求体，改用 `X-Content-SHA256`、`Content-Length` 和 `If-Match`、`X-Spark-Edit`。`DELETE` 的指纹也算上 `If-Match`、`X-Spark-Edit`。同一个键换了这些头，回 422。
- 请求体按 1 MB 一块读。推送一篇的正文先收在内存里（上限 8 MB），写文件由 `remote_tasks.save_file` 做：同目录临时文件加 `os.replace`。附件先收进 `SPARK_HOME/sync-uploads/` 下的临时文件，核对过才放进笔记库。没传完、哈希不对时，笔记库里不留任何文件。
- 路径都经过路径沙箱（上一节）。下载接口另外放行以点开头的**文件名**（例如 `.manifest.json`）：数据线本来就把这类文件拷给手机。文件夹段照样不许点开头。
- Unicode 和大小写：路径按客户端给的写法原样用，不做规范化，跟数据线同步一样。文件树返回磁盘上的写法。macOS 的 APFS 不分大小写、也不分 NFC/NFD：几种写法指同一个文件，也建不出两个看起来一样的文件。
  - 下载接口（单个、批量）要求路径的每一段跟磁盘上的实际名字逐字相同。换了大小写或 NFC/NFD 的写法回 404。客户端照文件树给的写法要。
  - 同步范围的跳过规则（`logs/`、`.edits.json`、`.DS_Store`、`.log`/`.tmp`/`.partial` 等）按 NFC 加小写比，不分大小写。数据线打包用的是同一个函数：磁盘上就叫 `X.LOG`、`Logs/` 的，数据线和文件树也都不带。
  - 别的文件系统（D5 的 Linux）上的规则到时再定。

### `GET /api/v1/sync/tree`

要同步给手机的文件清单。范围跟数据线清单 `.spark-cable.json` 一样（`core/cable_sync.sync_files`）：`Spark/` 和 `output/` 下的文件，跳过点开头的文件夹、`logs/`、`.DS_Store`、`.edits.json`、`.log`/`.tmp`/`.partial` 和 `.bad-` 坏记录。没有增量（数据线也没有），每次给全量。

```json
{"version": 1, "generated_at": "2026-12-01T10:00:00+00:00",
 "files": [{"path": "Spark/剪藏/a.md", "sha": "<blob sha>", "size": 123, "mtime_ms": 1795000000000}],
 "deleted": {"Spark/剪藏/b.md": ["<删掉的各版内容的 SHA-256>"]}}
```

- `sha` 是 git blob sha，跟数据线清单、GitHub 上的一样。
- `deleted` 是墓碑，同数据线清单的 `deleted`。
- `moves`（笔记库分层搬家以后才有，`core/vault_moves`）：别名表 `{"version", "moved_at", "prefixes": {旧前缀: 新前缀}, "files": {旧文件路径: 新文件路径}, "trashed": [进了废纸篓的前缀], "rewritten": {新路径: {"before": [改写前的 SHA-256], "after": 改写后的 SHA-256}}}`，见 docs/笔记库分层方案.md §3.3。`files` 是单个文件的精确对照，先于前缀（docs/output目录整理方案.md §2.2）；老版客户端跳过这个键。没有别名表时不带这一项。老版客户端忽略它。

### `GET /api/v1/sync/file?path=…`

下载一个文件，流式返回原样的字节。

- `ETag` 是内容的 SHA-256（带引号）。推送、删除时 `If-Match` 用的就是这个值。
- `X-Spark-Blob-Sha` 是文件树里的 `sha`。
- 只给文件树范围里的文件。客户端给的路径和解开符号链接后的真实路径都要在范围里，每一段还要是磁盘上的实际名字（两道都核对）。不在范围里、不存在、写法跟磁盘上不一样：404，`file_not_found`。
- 打开文件时从笔记库根目录起逐级打开，每一级带 `O_NOFOLLOW`。

### `POST /api/v1/sync/files`

批量下载。请求体 `{"paths": ["Spark/a.md", …]}`，1 到 500 个，重复的只给一次。是 POST，所以要带版本头和 `Idempotency-Key`（流式响应不记幂等结果）。

- 有一个路径不合规：整个请求 400，`bad_path`。
- 加起来超过 64 MB：413，分几批要。
- 流式返回一个 JSON，按清单顺序：

```json
{"files": [
  {"path": "Spark/a.md", "data": "<base64>", "size": 123, "sha": "<blob sha>", "sha256": "<SHA-256>"},
  {"path": "Spark/没有.md", "error": "not_found"}]}
```

- `error` 还可能是 `too_large`（核对之后文件变大，超了总上限）、`changed`（读的时候被就地截短；这一项没有指纹，客户端重新要一次）。

### `PUT /api/v1/sync/file?path=…`：推送一篇

请求体是正文的 UTF-8 原文，上限 8 MB（正文另有 200 万字的上限）。效果跟数据线发件箱里一个 `save` 任务一样，字段这样放：

| 发件箱任务里的字段 | 接口里放在 |
|---|---|
| `type`、`path` | 方法和查询参数 `path` |
| `content` | 请求体 |
| `base`、`bases` | `If-Match`：带引号的 SHA-256，逗号分隔，最多 32 个。第一个当 `base`，全部当 `bases` |
| 其余：`replace`、`new`、`restore`、`key`、`cancels`、`later`、`images`、`restored_from`、`edited_at` | `X-Spark-Edit`：一个 JSON 对象。只用 ASCII，非 ASCII 字符写成 `\uXXXX`。最长 60000 字符 |

- `If-Match` 不是 HTTP 的「对不上就 412」：它就是手机改之前可能是的那几版。电脑上不是其中任何一版、改动也不在里面时，按冲突处理（见下）。不收 `*` 和 `W/`。
- `X-Spark-Edit` 里出现别的字段（包括 `path`、`content`、`base`、`bases`、`type`）：400，`bad_edit_header`。
- `X-Spark-Edit` 里放不下的大 `images`（几十张图、很长的地址）：先用上传附件把图交上来。
- 带 `images` 的文章：收下以后放开锁，交给后台按地址下图（同数据线）。后台是一个全局队列，配 2 个固定的工作线程，最多排 64 篇。响应里 `images_pending` 是排上队的有几张。
- 队列满了：这一篇的图这次不下，只把原地址记进来源表，记一行日志。以后打开文章时按来源表补下；也可以再推送一次，或者走数据线同步的 `images` 任务。

成功：200。

```json
{"ok": true, "path": "Spark/剪藏/a.md", "result": "<跟数据线结果一样的那句话>", "applied_sha": "<写进去那一版的 blob sha>"}
```

- `actual_path`：服务端按别名表（笔记库搬过家）把旧路径换成了新路径时才有，是实际写到的路径。`/sync/item` 的 `track_item`、`episode_item` 换了文件夹（别名表、新布局下老版手机的 `Spark/<节目>`、电脑按取名规则重定的新节目名）时同样带上实际的文件夹。
- `applied_sha` 只在写了、或者已经是这一版时有。电脑上已经删了、这份是删之前交的（不再建）时，也回 200，没有 `applied_sha`，同数据线的 done。

失败（`kind` 的含义同数据线结果里的 `kind`）：

| HTTP | code | 什么时候 |
|---|---|---|
| 409 | `conflict` | 两边都改过。电脑上的不动，手机这一版存进冲突副本 |
| 409 | `taken` | 手机新建的一篇，电脑上这个名字已经是另一篇。手机这一版存进冲突副本，换个名字重交 |
| 410 | `gone` | 电脑上已经没有这篇了（删了、移进了废纸篓），这次没存 |
| 422 | `rejected` | 内容不合规、路径不让存、修改记录读不了。message 是跟数据线结果一样的那句话 |

冲突副本有总量上限：`SPARK_HOME/note-conflicts/` 里的文件加上这一份超过 200 MB 时，不存副本，回 507 `conflicts_full`，笔记库也不动。不自动删已有的副本：用户处理掉一些以后，用同一个键重交（507 不记幂等结果）。数据线和 GitHub 任务队列不受这个上限管。

409 的响应体在 `error` 旁边多两项：`path`（客户端给的路径）、`conflict_copy`（冲突副本的名字，形如 `note-conflicts/<名>-<时刻>.md`，在 `SPARK_HOME` 下，不在笔记库里）。409 照常记幂等结果：同一个键重放回同样的 409，不再存第二份副本。

### `DELETE /api/v1/sync/file?path=…`：删一篇

效果跟数据线发件箱里一个 `delete` 任务一样：移进 macOS 废纸篓，记墓碑，从不直接删。只能删复盘、文章（剪藏、论文、信息文章）和随手记。已经没有了也算成功。

- `X-Spark-Edit` 可以放 `key`、`keys`、`shas`、`edited_at`，含义同数据线。
- `If-Match` 可选。带了就比基准版本：电脑上这篇在手机删之前又改过，回 409 `conflict`，不删，没有冲突副本。不带跟数据线一样（数据线的删除任务不比基准版本）。
- 成功：200，`{"ok": true, "path": …, "result": …}`。路径不让删：422 `rejected`。

### `POST /api/v1/sync/attachment?path=…`：上传附件

请求体是文件原样的字节。只新建，不覆盖。两种：

| 路径 | 上限 | 校验 |
|---|---|---|
| `Spark/论文/attachments/<16 位小写十六进制>.pdf` | 50 MB | 同数据线收论文 PDF（`cable_sync.receive_pdf`）：以 `%PDF-` 开头，内容 SHA-256 前 16 位等于文件名 |
| `<文章文件夹>/attachments/<16 位小写十六进制>.(jpg\|png\|gif\|webp)` | 8 MB | `vault_media.receive_image`：文件头跟扩展名对得上。文件名按原地址起名，不按内容核对 |

- 文章文件夹是 `Spark/剪藏`、`Spark/论文` 或一个信息订阅文件夹。别的路径：400，`bad_path`。
- 电脑上已有同名的普通文件：算已有，回 200，`created` 是 false，不重写。
- 校验没过、同名的不是普通文件、`attachments/` 经符号链接指到库外：422 `rejected`（指到库外的，路径沙箱先回 400）。
- 成功：200，`{"ok": true, "path": …, "result": …, "created": true}`。

### `POST /api/v1/sync/readlog`、`GET /api/v1/sync/readlog`：阅读记录

- POST：请求体是手机的阅读记录，一行一条 JSON，跟手机写进 App Group `readlog/*.jsonl` 的一样。上限 4 MB。电脑上的 `reading-log.jsonl` 加上这一次超过 50 MB 时不收，回 507 `readlog_full`，已有的记录不动、不自动删。解不开的行跳过，字段由 `core/readlog.merge` 挑，按 `id` 去重。回 `{"ok": true, "received": <解开几行>, "added": <新增几条>}`。不写笔记库，不拿同步锁，不发通知。
- GET：电脑上的阅读记录（`SPARK_HOME/reading-log.jsonl`，含之前收到的手机记录），一行一条 JSON。数据线带给手机的 `.spark-readlog.jsonl` 也是这一份。没有记录时回空。

### 已知限制

- 图片名可以被抢占：图片按原地址起名，接口不按内容核对文件名，只核对文件头和扩展名，而且只新建。客户端可以先放上一张名字对、内容不是那张的图，之后真的那张就放不上了。
- 幂等记录 30 天过期（E2 起落盘，重启不丢）。过期以后用同一个键重放一次冲突，会再存一份冲突副本。
- 文件树里，库内指向库外的符号链接会带出目标文件的 `sha` 和 `size`（跟数据线清单一样）。下载接口不给它的内容（路径沙箱拒绝）。
- 下图用的 User-Agent、图片文件头的检查都沿用数据线的做法，接口没有另加。
- `/api/v1/subscriptions` 原样返回订阅 url。带私密令牌的订阅链接只靠设备入口令牌保护。数据线同步也会把这些地址写到手机上。用户 2026-12-01 决定接受现状。

### 跟数据线的差别

- 数据线按任务 id 记账（`cable-tasks.json`），同一个任务不会做第二遍。接口靠幂等键，记录落盘（E2），30 天内重放原样返回；过期以后再交：内容已经收下的算做过；冲突的会再存一份冲突副本。
- 数据线拉论文 PDF 时，电脑上已有同名文件就不拉、直接算收下。接口收到的是内容，先校验再看同名文件：内容跟文件名对不上时拒收。
- 数据线的 `images`、`purge_images`、`track_item`、`episode_item` 任务走 `POST /sync/item`（E2，见下一节）。

## 同步接口（E2）：一件发件箱任务、阅读设置

代码在 `core/api_v1/sync.py`（`post_item`、`get_prefs`、`put_prefs`）。两个入口都挂，设备入口要令牌。写请求要 `Idempotency-Key` 和版本头，错误格式同上。

### `POST /api/v1/sync/item`：一件发件箱任务

请求体是一个 JSON 对象，就是数据线发件箱里那件的 `task`（`{"type": …, …}`），上限 16 MB。

| `type` | 做什么（跟数据线同步就地做这一件一样） |
|---|---|
| `purge_images` | `remote_tasks.purge_images`：手机彻底删除了一篇，没人用的图移进废纸篓 |
| `images` | `remote_tasks.save_images`：手机下好的图电脑也按地址下一份。交给推送用的同一个下图队列，响应里 `images_pending` 是排上队的张数；队列满了只记来源表 |
| `track_item` | `remote_tasks.save_track_item`：手机写好的一条信息跟进 |
| `episode_item` | `remote_tasks.save_episode_item`：手机写好的一期节目 |
| `save` | 同 `PUT /sync/file`（同一个 `_apply`）。只在 `X-Spark-Edit` 放不下时用（例如几十张图的 `images`）。成功、冲突的响应跟 PUT 一样 |

- 别的 `type`（`delete`、`link`、`check`……）回 400 `unknown_type`。删除走 `DELETE /sync/file`，要电脑跑的任务走任务接口。
- 路径都过路径沙箱：`path`、`folder`、`folder/name`、`images` 的键（`purge_images` 是列表里的每一项）。有一个越界整个请求 400 `bad_path`，什么都不做。拿到同步锁后再核对一次。
- 在笔记库同步锁里调上表的函数（规则在 `core/remote_tasks`、`core/sync_apply`，不另写一份）。锁被占同 PUT：503 `sync_busy`。
- 成功：200，`{"ok": true, "type": …, "path": …, "result": "<跟数据线结果一样的那句话>"}`。
- 失败：内容不合规 422 `rejected`；修改记录读不了 422 `rejected`；`save` 的冲突同 PUT（409，记幂等结果）。
- 重放：`track_item`、`episode_item` 按条目 id 认，已经有了的不再写（「已经有了」），换了幂等键再交也不会重复记行。同一个键原样重放第一次的响应，不再执行。

### `GET /api/v1/sync/prefs`、`PUT /api/v1/sync/prefs`：阅读设置

- GET：电脑存着的那份（各设备里最后改的），`{"prefs": {...}, "at": <秒>}`；没有时 `{"prefs": null, "at": 0}`。数据线带给手机的 `.spark-prefs.json` 也是这一份。
- PUT：请求体 `{"prefs": {...}, "at": <秒>}`，JSON 最长 4096 字。`NaN`、`Infinity` 不收（400）。谁后改用谁的：`at` 比电脑存着的大才换上，一样大不换。规则跟数据线同一个函数（`cable_sync.keep_prefs`）。回 `{"ok": true, "kept": <换上了没有>, "prefs": …, "at": …}`（收完以后电脑上的那份）。不写笔记库，不拿同步锁。
- 格式不对、太长：400 `bad_request`。

### 手机端怎么用（E2）

代码：`apps/mobile-ios/Spark/ServerSyncCore.swift`（拼请求、认结果、交队列）、`ServerSync.swift`（跟 App 打交道）。

- 配对以后，新的同步类改动（存、删、彻底删除的图片、手机下好的图、信息跟进、节目）只写进服务端离线队列（`Shared/ServerQueue.swift`），不再进 GitHub 或发件箱。配对前已交出去的 GitHub 任务和发件箱任务照旧由原来的路走完。
- 交队列：先传论文 PDF（`POST /sync/attachment`），再按 `ServerQueue.ready` 的顺序交，同一路径串行。存 → `PUT /sync/file`（`base`、`bases` 放 `If-Match`，其余字段放 `X-Spark-Edit`，非 ASCII 写成 `\uXXXX`）；`X-Spark-Edit` 超过 60000 字时整件改走 `POST /sync/item`。删 → `DELETE /sync/file`。其余 → `POST /sync/item`。幂等键是队列里那件的 id。
- 422 `idempotency_key_reused` 不算终结：换一个新的幂等键再交一次（队列 id 不变）；换过一次还是 422 就整队停，不删。
- 只交同步类的件；任务件由任务发队（E3）自己交。
- 结果：成功、终结的失败写进 App 的 `Application Support/server-results.json`，出队。200 → done（带 `applied_sha`）；409 `conflict`/`taken`、410、422、其余终结 4xx → failed（`kind` 同数据线）。暂时性的（连不上、503、507、429、5xx）留着；401、`client_too_old`、证书不对整队停。待确认修改按这份结果对账，状态机不变。
- 拉内容：已配对时同步用 `/sync/tree`、`/sync/files`、`/sync/file`，不用 GitHub 的树。先交队列，再拉树，再对账（全量树，同数据线清单）。连不上时不拉树、不删任何文件。
- 阅读记录 `POST/GET /sync/readlog`，阅读设置 `/sync/prefs`，订阅列表 `GET /api/v1/subscriptions`，拿回来的写成跟数据线一样的 `.spark-readlog.jsonl`、`.spark-prefs.json`、`.spark-subscriptions.json`。

## 其他

- 服务端单进程多线程。设备入口的 TLS 握手在每个连接自己的线程里做。
- 设备入口防慢速连接：
  - 同时处理的连接最多 32 个。超出的连接在接受后立刻关掉。
  - 从接受连接起，握手加读完请求头最多 15 秒。超时由看门狗线程断开。
  - 每次读的超时是 10 秒。
  - 一个连接只处理一个请求（HTTP/1.0），不保持连接。
- 每个响应带 `Cache-Control: no-store` 和安全响应头（CSP、`nosniff`、`Referrer-Policy`）。

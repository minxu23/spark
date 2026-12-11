# Spark Server 对外接口（云端第 1、2 步）

方案见 `docs/云端第1步方案.md` 5.1–5.4 节。代码在 `cloud/api/`，测试在 `tests/test_cloud_api.py`。
第 2 步加的公共目录、关注、我的最新见 `docs/云端第2步方案.md` 3.1–3.3 节和下面「公共目录、关注、我的最新」一节，测试在 `tests/test_cloud_api_catalog.py`。
第 2 步加的私有区见方案 3.5 节、第 5 节和下面「私有区」一节，测试在 `tests/test_cloud_api_private.py`、`tests/test_cloud_isolation.py`。
发邮件那一批加的忘记密码见下面「忘记密码」一节，测试在 `tests/test_cloud_password_reset.py`。
2026-12-04 第 2 步第 10 批跟代码逐条核对过：接口、错误码、上限。本机端到端走查见 `docs/云端第2步验收记录.md`。

## 进程和入口

```
外网 ──443──▶ Caddy（只放行 /api/v1/*）──▶ http://127.0.0.1:8780 ──▶ spark-cloud api
```

- 启动：`bin/spark-cloud api --data-root /mnt/spark --domain <对外域名>`。端口默认 8780（`--port`、`SPARK_CLOUD_PORT`、`cloud.json` 的 `port`）。
- 只听 `127.0.0.1`，没有改监听地址的选项。TLS 在 Caddy 结束。
- 启动时打开数据库并跑迁移，再先算好一次假的密码哈希（`passwords.warm_up()`）。
- 服务器是 werkzeug 的线程服务器。慢连接交给 Caddy；单个连接的读写超时 30 秒。
- 启动失败（库打不开、端口被占）返回 1，只报异常的类名。
- 接口进程不看预算，也不联网：预算到上限、`worker` 暂停处理时，公共内容照常能读（第 10 批本机走查核对过 `/latest`、`/public/tree`；暂停时私有区的读写没有走查，代码上接口进程不读预算）。
- 管理功能不在这个进程里。管理后台是另一个进程（`spark-cloud console`，只听 `127.0.0.1:8781`，`Caddyfile` 里没有通向它的规则），见 `cloud/deploy/README.md`。

## 每个请求的检查顺序

1. **Host** 必须等于对外域名（不分大小写，可以带末尾的点，不能带端口）。不对回 400 `bad_host`，不看路径。
   本机做存活检查时要带上 Host 头：`curl -H 'Host: <对外域名>' http://127.0.0.1:8780/api/v1/health`。
2. **网址参数里有 `token` 或 `access_token`**：回 400 `token_in_url`。令牌只能放在 `Authorization` 头里。
3. **路径**不在下表里回 404 `not_found`（双斜杠、末尾多斜杠也是 404，不跳转）；路径对、方法不对回 405。不自动回 OPTIONS。
4. **登录**：除了 `/health`、`/auth/register`、`/auth/login`、`/auth/password/forgot`、`/auth/password/reset`，都要 `Authorization: Bearer <令牌>`。
   没有、写法不对、过期、被作废、账号停用、改过密码：一律 401 `unauthorized`，带 `WWW-Authenticate: Bearer`。
5. **请求体上限**：登录通过的 `PUT /private/file` 是私有区三类单个文件上限里最大的（默认 PDF 的 50 MB；按扩展名的上限见「私有区」的写）；登录通过的 `POST /square/clips` 是 13 MB，`PUT /square/clips/<id>/images/<name>` 是 20 MB；别的接口一律 64 KB。超了回 413。

## 接口

路径前缀 `/api/v1`。请求体都是 JSON 对象，上限 64 KB（超了回 413）。例外：`PUT /private/file` 的请求体是文件原始字节，上限按扩展名（`.md` 8 MB、图片 20 MB、PDF 50 MB）；`POST /square/clips` 上限 13 MB；`PUT /square/clips/<id>/images/<name>` 的请求体是图片，上限 20 MB。

| 接口 | 要登录 | 请求 | 返回 |
|---|---|---|---|
| `GET /health` | 否 | | `{"ok": true, "api": 1}`。`api` 是整数，接口兼容版本（`cloud/api/app.py` 的 `API_COMPAT_VERSION`）；接口有不兼容的改动时才加 1，不放提交号和别的版本字符串 |
| `POST /auth/register` | 否 | `invite_code`、`email`、`password`、`device_name`（可选）、`nickname`（可选） | 201，`{"token", "expires_at", "account": {"id", "email", "role", "nickname"}}`。`nickname` 是可选请求字段（见「昵称、推荐、广场」），账号对象里没设时是 `null` |
| `POST /auth/login` | 否 | `email`、`password`、`device_name`（可选） | `{"token", "expires_at", "account"}`。`account.role` 可能是 `user` 或 `editor`（内容管理员，v0.3 第 d 批起；接口里跟 `user` 一样，客户端不要按 `role == "user"` 拦）。系统管理员（`admin`）账号不能用接口登录，只能用管理后台和主机上的命令：密码对也回 401 `login_failed`，跟密码错逐字节相同，也照样算哈希、计入限速 |
| `POST /auth/logout` | 是 | | `{"ok": true}`，当前令牌作废 |
| `GET /auth/session` | 是 | | `{"account": {"id", "email", "role", "nickname"}, "device_name", "expires_at"}` |
| `POST /auth/password` | 是 | `old_password`、`new_password`（管理员账号一律被拒；接口令牌对管理员无效） | `{"token", "expires_at", "sessions_revoked"}` |
| `POST /auth/password/forgot` | 否 | `email` | 202，`{"ok": true, "message"}`，见「忘记密码」 |
| `POST /auth/password/reset` | 否 | `email`、`code`、`new_password` | `{"ok": true, "sessions_revoked"}`，见「忘记密码」 |
| `GET /info` | 是 | | `{"server": "Spark Server", "version", "format_version": 1}` |
| `GET /public/subscriptions` | 是 | | `{"subscriptions": [...], "count"}`。用 `/catalog` 代替，第 3 步删 |
| `GET /public/tree` | 是 | | `{"files": [{"path", "sha", "size"}], "count"}` |
| `GET /public/file?path=…` | 是 | `path`：相对公共库的路径，只能给一个 | 文件内容。`.md` 是 `text/markdown`；png、jpg、jpeg、gif、webp 按图片类型发；`.pdf` 发 `application/pdf` 加 `Content-Disposition: attachment`；其余（含 `.html`、`.svg`、`.js`）一律 `application/octet-stream` 加 `Content-Disposition: attachment`。`/private/file` 同（私有区的 `.pdf` 也是 `application/pdf` 加 attachment） |
| `GET /catalog` | 是 | | `{"subscriptions": [...], "count"}`，见下 |
| `GET /follows` | 是 | | `{"follows": ["<订阅 id>", …], "count"}` |
| `PUT /follows/<订阅 id>` | 是 | | `{"sub_id", "following": true}` |
| `DELETE /follows/<订阅 id>` | 是 | | `{"sub_id", "following": false}` |
| `GET /latest?before=&limit=` | 是 | `limit`：1–200，默认 50；`before`：上一页的 `next_before` | `{"items": [...], "next_before"}`，见下 |
| `PUT /account/nickname` | 是 | `nickname` | `{"nickname"}`，见「昵称、推荐、广场」 |
| `POST /recommend` | 是 | `path`、`note`（可选） | `{"path", "recommended": true, "created", "note", "count"}` |
| `DELETE /recommend?path=…` | 是 | `path`：只能给一个 | `{"path", "recommended": false, "count"}` |
| `GET /recommendations?path=…` | 是 | `path`：只能给一个 | `{"path", "count", "items": [{"nickname", "note", "at", "mine"}]}` |
| `GET /square?cursor=…` | 是 | `cursor`：上一页的 `next_cursor` | `{"items": [...], "next_cursor"}` |
| `POST /square/clips` | 是 | `markdown`、`note`（可选）、`images`（可选）：`[{"name", "sha256", "size"}]` | `{"id", "path", "need", "existing"}`，见「剪藏推荐进广场」 |
| `PUT /square/clips/<id>/images/<name>` | 是 | 请求体：图片原始字节 | `{"name", "sha256"}` |
| `POST /square/clips/<id>/publish` | 是 | | `{"path", "rec_count"}` |
| `GET /private/tree` | 是 | | `{"version": 1, "files": [{"path", "sha", "size", "mtime_ms"}]}`，见下 |
| `GET /private/file?path=…` | 是 | `path`：相对本人私有库的路径，只能给一个 | 文件内容，`ETag: "<sha>"` |
| `PUT /private/file?path=…` | 是 | 请求体是文件原始字节（`.md` 要 UTF-8），要带 `Content-Length`；`If-None-Match: *`（新建）或 `If-Match: <sha>`（覆盖） | 201（新建）或 200，`{"path", "sha", "size", "mtime_ms", "created"}` |
| `DELETE /private/file?path=…` | 是 | `If-Match: <sha>` | `{"path", "sha", "trashed": true}` |
| `GET /private/usage` | 是 | | `{"used_bytes", "vault_bytes", "trash_bytes", "quota_bytes", "file_max_bytes", "entries", "max_entries", "upload_types", "trash"}`，按占盘算，见下 |
| `GET /private/trash` | 是 | | `{"items": [...], "count", "retention_days"}`，见「回收区」 |
| `POST /private/trash/<id>/restore` | 是 | 无请求体 | `{"path", "sha", "size", "mtime_ms"}` |
| `DELETE /private/trash/<id>` | 是 | 无请求体 | `{"id", "purged": true}` |

- `expires_at` 是 Unix 秒。令牌有效 90 天，用一次往后顺延；但从发放起最长 180 天（`cloud/accounts/sessions.API_MAX_SECONDS`），到了要重新登录。
- **改密码**：这个账号的全部会话作废，包括发请求的这个。返回里的新令牌给当前设备接着用，设备名沿用当前会话的。
- `/public/subscriptions`、`/public/tree`、`/public/file` 是第 1 步的临时只读接口（第 1 步方案 11.6 节），格式在第 3 步重定。
  - 公共库是 `<数据根目录>/public/vault/`，路径相对这一层（如 `Spark/播客/节目/单集.md`）。
  - `sha` 是 git 的 blob sha：`sha1("blob <大小>\0" + 内容)`，跟个人版的同步清单一样。
  - 清单不进点开头的文件夹，不列点开头的文件和 `.log`、`.tmp`、`.partial`，不跟随文件夹的符号链接，不列指向库外的文件。清单里有的都能下载。
  - 订阅列表只回 `id`、`kind`、`name`、`category`、`url`、`source_type`、`auto_check`、`skip_shorts`、`created_at`、`last_checked_at`。`output_dir`、`folder` 是主机上的路径，不回。

## 忘记密码（发邮件那一批）

代码在 `cloud/api/auth.py`、`cloud/accounts/resets.py`；发信在 `cloud/mailer/`（单独的进程 `spark-cloud mailer`）。部署和发信服务的配置见 `cloud/deploy/README.md` 第 3.14 节。

**没开发信时**（`cloud.json` 没有 `mail` 段，或 `mail.enabled` 不是 `true`）：两个接口一律回 503 `reset_unavailable`「现在不能自助找回密码，请联系管理员」，不查账号、不写库。接口进程只在启动时读 `mail.enabled`。

`POST /auth/password/forgot`，请求体 `{"email"}`：

- 返回一律是 202 `{"ok": true, "message": "如果这个邮箱有账号，验证码会发到这个邮箱，15 分钟内有效"}`。账号不存在、已停用、是管理员，返回逐字节相同，库里都不记请求、不生成验证码。管理员只能在主机上用 `admin account reset-password` 改密码。
- 接口进程只往 `password_resets` 表插一行 `pending`：不生成验证码，不联网（单元是 `IPAddressDeny=any`）。
- 发信进程每 5 秒看一次：生成 8 位数字验证码，库里只存 HMAC-SHA256（16 字节随机盐）的散列，再经 SMTP 发出。验证码原文不落盘、不进日志。同一个账号有新请求时，旧请求和旧码作废，只发最新的那个。发失败换新码重试，一共 3 次，之后标失败、打告警行。
- 邮箱格式不对：400 `bad_email`。
- 限速：同一来源 1 小时 20 次，同一邮箱 24 小时 5 次（先查限速再查账号，429 不透露账号在不在），带 `Retry-After`。

`POST /auth/password/reset`，请求体 `{"email", "code", "new_password"}`：

- 验证码 15 分钟内有效（从发出时算），只能用一次，错 5 次作废。`code` 里的空格、连字符会去掉。
- 新密码先过密码规则（至少 10 个字符；v0.4 起只收可打印 ASCII 0x20–0x7E），不合要求回 400 `weak_password`，不占验证码的次数。
- 邮箱不存在、账号停用或是管理员、没有发出的码、码错了、过期、用过、作废：一律 400 `code_invalid`「验证码无效」，返回逐字节相同。核对用常量时间比较。
- 成功：改密码，作废这个账号的全部会话（`auth_epoch` 加一），写审计 `account.reset_by_code`，这个账号别的请求和码也作废。不发新令牌：用新密码登录。
- 两个请求同时用同一个码，只有一个成功（核对和改密码在同一个 `BEGIN IMMEDIATE` 写事务里）。
- 要算密码哈希，跟登录一样先过哈希闸门（满了回 503 `busy`）。新密码的哈希在核对验证码之前就算，邮箱不存在也算，耗时相近。
- 限速：同一来源加邮箱 15 分钟 5 次（成功的那一次不算）。另有按来源的限速（跟登录、注册共用，`guard.SourceLimiter`）：同一来源换着邮箱请求，超过上限回 429，在算密码哈希之前就拒。

**找回密码网页**：`https://<域名>/account/reset`，由 Caddy 直接发的三个静态文件（`cloud/web/reset/`），网页用同源 `fetch` 调上面两条接口：先填邮箱发验证码，再填验证码和新密码两遍重设。不经接口进程，不带令牌，邮箱、验证码只在请求体里。验证码邮件里的网页地址来自 `/etc/spark/mailer.conf` 的 `SPARK_CLOUD_PUBLIC_URL`（可选，没配就不写；不放 `cloud.json`）。部署见 `cloud/deploy/README.md` 第 3.14 节。

客户端（Mac、手机）的「忘记密码」界面还没做；眼下用这个网页。

## 公共目录、关注、我的最新（第 2 步）

代码在 `cloud/api/catalog.py`。账号一律取自令牌：任何接口都没有「账号」参数，网址参数、请求体、请求头里带了也不看。

**在目录里**：`public_catalog` 表里是 `active`，而且 `subscriptions.json` 里也有。两边由 `cloud/public/catalog.reconcile()` 对齐（`worker` 每轮、主机上的 `sub add`、`sub remove`）。对齐之前，JSON 里新加的不显示、不能关注；JSON 里已经没有的当作已拿掉。

`GET /catalog`：

- 列出在目录里的全部订阅，加上我正关注着、已经拿掉的。按表里加入的先后排，同时加入的按 id 排。
- 每条：`subscriptions.json` 里白名单的字段（同 `/public/subscriptions`），加 `description`、`is_default`、`following`（本人）、`removed`。`kind` 的取值：`podcast`（播客）、`track`（信息）、`meetings`（会议）、`papers`（论文）。**客户端遇到不认得的 `kind`，一律归「其他」，不报错、不丢订阅。**已拿掉的只有 `id`、`kind`、`name` 加这四项。
- 不回 `folder`、`output_dir`，不回关注人数。

关注：

- `PUT /follows/<订阅 id>`：订阅要在目录里，否则 404 `not_found`（不存在和已拿掉一样）。重复调结果一样。取消过的再关注，记成本人关注。
- `DELETE /follows/<订阅 id>`：没关注过、已拿掉的都回成功。重复调结果一样。
- 两个写接口不接幂等记录：操作本身幂等。
- 注册成功时，同一个事务里自动关注当时全部默认订阅（管理员标的 `is_default`）。以后新标的默认订阅不补给已有用户。

`GET /latest`（我的最新）：

- 范围：本人正关注着的订阅，含已拿掉的（旧内容还看得到）。第 2 步只有公共内容，每条 `scope` 是 `"public"`。
- 每条：`{"sub_id", "sub_name", "kind", "title", "date", "path", "scope", "rec_count"}`。`rec_count` 是这一条现在显示的推荐人数（见「昵称、推荐、广场」），没有是 0。
  - `kind`：这一条的种类，`episode`（单集）、`article`（信息文章）、`meeting`（会议）或 `paper`（论文）。订阅的种类看 `/catalog`。**客户端遇到不认得的条目 `kind`，一律归「其他」，不报错。**
  - 论文的 PDF 原件在论文文件夹的 `attachments/` 下，`GET /public/file` 回 `application/pdf` 加 `Content-Disposition: attachment`（仍带 `nosniff` 和 CSP）。
  - `date`：`YYYY-MM-DD`，取处理记录里的日期（没有就看文件名开头的日期），原样返回；都没有是空串。
  - `path`：这一条的主文件（小结、整理稿、文字记录、文章、英文整理稿里第一个在的），相对公共库根目录，能直接交给 `GET /public/file`。按 `/public/file` 的规则下载不了的条目不列。
  - `episode_files`：播客单集有多份可读稿件时附带的对象。键为 `note`（小结）、`speech`（整理稿）、`transcript`（文字记录），值为可用 `GET /public/file` 读取的路径。旧客户端可继续用 `path`。
- 条目从订阅文件夹的处理记录推导（`core/catalog.scan`，书架用的同一份），只取处理成功、文件在的行，不含散文档。处理记录读不出来的订阅跳过，别的照常返回。
- 已拿掉的订阅按表里的名字和种类推文件夹（`core/subscriptions_store.default_folder`）。管理员改过 `folder` 的推不准，这时它的旧内容不出现。
- 订阅文件夹解开符号链接以后要在公共库的 `Spark/` 下面，否则跳过。
- 顺序：按 `(date, path)` 从大到小；没日期的排最后，同一天按 `path` 从大到小。`path` 全局唯一，所以翻页不重不漏。
- 分页：`next_before` 是不透明的字符串，原样放进下一次的 `before`；没有下一页时是 `null`。翻页期间出的新内容不会插进后面的页，回到第一页才看得到。`limit` 超过 200 按 200。`limit`、`before` 写法不对或给了两个：400。
- 缓存：推导结果按订阅文件夹缓存在进程里，处理记录（大小、修改时刻、inode）或文件夹、`notes/`、`speech/`、`transcripts/` 的修改时刻变了就重算。这是公共数据，跟账号无关。
- 不做已读（第 5 步）。

## 昵称、推荐、广场（Spark Cloud v0.3 第 b 批）

代码在 `cloud/api/account.py`（昵称）、`cloud/api/square.py`（推荐、广场）；规则在 `cloud/accounts/nicknames.py`、`cloud/accounts/recommend.py`。账号一律取自令牌。

**能力探测**：`PUT /account/nickname`、`GET /square` 回 404 `not_found`，表示这台服务器还没有这个功能（v0.2 及以前）：客户端隐藏昵称入口，广场栏显示「广场还在做」。账号对象里没有 `nickname` 这个键（不是 `null`，是没有）也是同一个意思。不改 `/health`，`api` 保持 1。

昵称：

- 去掉首尾空白后 2–20 个字符（按 NFC 码位数）；中间连续的空白合成一个空格。允许 Unicode 字母、数字、组合符号、空格，以及 `_`、`-`、`.`、`·`。不允许 `@`、表情、控制字符、零宽字符、双向控制字符、别的标点符号；不能全是数字；至少有一个字母或数字；组合符号不能打头、连续最多 2 个；看不见的字符（Unicode 的 Default_Ignorable_Code_Point，如 U+3164 填充符、变体选择符）一律不收；保留名（`管理员`、`admin`、`administrator`、`spark`、`sparkcloud`、`系统`、`system`、`官方`，比较时按下面的规整写法）不能用。
- **不能重名**：比较用规整写法 `nickname_key`（NFKC → 不分大小写 → 去掉全部空格）。`张 三` 和 `张三`、`Ａｌｉｃｅ` 和 `alice` 算同名。存的是 NFC 写法，显示用它。
- `PUT /account/nickname`：返回 `{"nickname"}`。新昵称跟现在的一样（按规整写法比）：直接 200，不算改名次数。**设了不能清空**（空、缺、`null` 都是 400 `bad_nickname`）。每个账号滚动 24 小时最多改 3 次，第 4 次 429 `rate_limited`，带 `Retry-After`。改名后旧名字马上能被别人用。
- 注册可以带 `nickname`：不合规 400 `bad_nickname`、重名 409 `nickname_taken`，都不建账号、不占邀请码。两个注册同时抢同一个昵称，后到的 409，整个注册回滚。
- `/auth/register`、`/auth/login`、`/auth/session` 返回的 `account` 都有 `nickname`，没设时是 `null`。
- 昵称只在推荐相关的返回里出现。任何接口都不返回别人的邮箱、账号 id。推荐只存账号 id，显示时取当前昵称，所以改名后以前的推荐显示新昵称。

推荐（对象是公共库里的条目）：

- **可推荐的 `path`**：出现在某个「在目录里」的订阅里的条目主文件（跟 `/latest` 的 `path` 同一套），或广场里已经公开的剪藏副本。图片、散文档、已拿掉的订阅的文件、文件夹、`..`、绝对路径、私有库的路径，一律 404 `not_found`「没有这个条目」，不区分原因，响应逐字节相同。检查只在公共库里做。
- `POST /recommend`：要先设昵称，否则 403 `nickname_required`（不占限速名额）。第一次推荐 `created: true`；已经推荐过：更新 `note`，`created: false`；撤回后再推荐算新推荐，`created: true`，推荐时刻更新。`count` 是这个条目现在显示的推荐人数。
- `DELETE /recommend?path=…`：撤回自己的推荐，没推荐过、已撤回都成功，只动自己的。不计入限速。返回的 `count`：条目还可推荐时是显示的推荐人数；不可推荐了（订阅拿掉等）是 0。
- `note`：去首尾空白后最多 140 个字符（NFC 码位数），只能一行，不能有控制、零宽、双向字符和别的看不见的字符（Unicode 的 Default_Ignorable_Code_Point，如 U+3164、变体选择符）；超了 400 `bad_note`。客户端一律当纯文本显示。
- **限速**：每个账号滚动 24 小时最多 20 次 `POST /recommend`（新推荐、改附言、撤回后再推荐都算一次；撤回不算），第 21 次 429 `rate_limited`，带 `Retry-After`。被 400、403、404、409 拒绝的请求退回名额，不算。以后剪藏推荐跟它共用这 20 次。
- 同时有效的推荐最多 500 条，再推荐新的 409 `too_many_recommendations`；已有的改附言不受限。
- **显示规则**：一条推荐显示，要同时满足：没撤回、没被管理员下架、这个条目没被管理员整篇隐藏、推荐人账号是在用的、推荐人现在有昵称。不显示的推荐不删，条件恢复后再显示。被下架的那一条，推荐人再 `POST` 回 409 `recommend_hidden`（`DELETE` 照常成功）；整篇隐藏的条目，任何人 `POST` 都回 409 `recommend_hidden`。
- `GET /recommendations?path=…`：这个条目的全部显示的推荐，最近的在前，最多 200 条；`count` 是总人数。每条只有 `nickname`、`note`、`at`（Unix 秒）、`mine`。

广场：

- `GET /square?cursor=`：按最近一次推荐的时刻从新到旧，每页 50 条，范围是全部可推荐条目，不按关注过滤。每条 `{"path", "kind", "title", "source", "date", "sub_name", "rec_count", "recommenders": [{"nickname", "note", "at"}], "last_at"}`：
  - `kind`：条目种类（`episode`、`article`、`meeting`、`paper`；广场里的剪藏是 `clip`）。**客户端遇到不认得的 `kind` 当普通文档显示，不报错。**
  - `source`：原链接。公共订阅的条目没有，是空串；剪藏是原文链接。`sub_name` 是订阅名（剪藏是空串）。`date`：`YYYY-MM-DD` 或空串。
  - `recommenders`：最多 20 个，最近的在前；`rec_count` 是全部显示的推荐人数。`last_at`：这个条目最近一次推荐的时刻。
- 分页：`next_cursor` 是不透明的字符串，原样放进下一次的 `cursor`；没有下一页时是 `null`。游标是上一页最后一条的 `(last_at, path)`。翻页期间有新推荐的条目会移到最前面，这一轮翻页可能漏掉它；**客户端按 `path` 去重，下次从头取时补上**。写法不对 400 `bad_cursor`。
- `GET /latest` 每条加 `rec_count`（整数，没有推荐是 0）。只加字段，不影响排序和分页。订阅不在目录里（已拿掉）的旧条目一律是 0，跟广场一致。
- 管理（主机命令和管理后台）：广场审核（整篇隐藏、恢复，单条推荐下架、恢复）在管理后台里系统管理员和内容管理员都能做，v0.3 第 d 批起公网入口 `/admin/` 也能做。主机命令：`spark-admin square list`、`square hide <path>`（整篇不显示）、`square unhide <path>`、`recommend list`、`recommend hide <推荐 id>`（只藏一条附言）、`recommend unhide <推荐 id>`、`account set-nickname <邮箱> <昵称>`。都写审计。

## 剪藏推荐进广场（Spark Cloud v0.3 第 c 批）

代码在 `cloud/api/square_clips.py`（接口）、`cloud/public/square_clips.py`（规则、文件）；去笔记在 `core/annotations.py`（`strip_notes`、`notes_left`）。规格：`docs/云端规格/v0.3-分类订阅和广场.md` 4.2–4.5 节。

**能力探测**：`POST /square/clips` 回 404 `not_found`，表示这台服务器还不能推荐剪藏（v0.3 第 b 批及以前）。

客户端上传前（Python `core/annotations.strip_notes`；Swift 版跟它用同一组用例 `tests/fixtures/strip_notes_cases.json` 对表）：
- 划线 `==…==` 还原成原文；批注号 `[^note-N]`、批注脚注定义行去掉；整节 `## 读后感`、整节 `## 以前的划线` 去掉；正文第一个 `## ` 前面的 `- 备注：` 一行去掉。
- 代码块和行内代码（同一行里成对的单个反引号）里的不动。代码块照 CommonMark 的围栏：开头行最多 3 个空格缩进、3 个以上反引号、信息串里没有反引号；关闭行只有反引号和空格，反引号不少于开头行。**没关上的不算代码**，当正文处理。
- 文件头只留 `title`、`source`、`url`、`author`、`date`、`published`、`lang`。
- 只报本篇引用的 `attachments/<16 位十六进制>.<jpg|png|gif|webp>`。占位剪藏、空正文不推荐。

三步：
1. `POST /square/clips`：建草稿。
   - `markdown` 解出来最多 2 MB（请求体上限 13 MB，留给 JSON 转义）。超了 413 `too_large`。
   - 服务器跳过代码再查一遍：还有划线、`[^note-`、`## 读后感`、第一个 `## ` 前的 `- 备注：` 行，400 `has_notes`。另外不跳过代码查行首的 `## 读后感` 和 `[^note-`：代码块里有这两样也拒（从严）。文件头不在白名单的键丢掉，不报错。换行先统一成 `\n` 再判断。
   - 原链接取文件头 `url`，没有再取 `source`，都要是 http(s) 网址，否则 400 `no_source`。占位剪藏、空正文 400 `bad_request`。
   - 图片：最多 30 张、每张 20 MB、一篇共 50 MB，超了 413 `too_large`。名字不合格、重复、正文没引用，400 `bad_request`。
   - 同一篇按 `core/clips.link_identity(原链接)` 认。广场里已有、或是公共订阅里的文章：`existing: true`，`need` 为空，`path` 是那一篇。直接 publish 即算你的推荐。
   - 每个账号同时最多 3 个没发布的草稿，超了 429 `too_many_drafts`。
   - 重试安全（v0.3.1）：同一账号、同一原链接已有没过期的草稿时，复用这个草稿，回同一个 `id`。正文、图片清单、附言换成这次的；`need` 只列还没传或 sha256 对不上的图。复用不算新草稿，不回 429，不占新的推荐名额，过期时间不顺延。回包丢了直接再 POST 一次即可。
   - 没昵称 403 `nickname_required`。这一步占一次推荐名额（跟 `POST /recommend` 共用 24 小时 20 次）；被拒的退回，没发布的草稿不退。
2. `PUT /square/clips/<id>/images/<name>`：传 `need` 里的图。文件头跟扩展名对不上 400 `type_mismatch`；sha256 或大小跟第一步报的不一样 400 `sha_mismatch`；第一步没报的名字 404 `not_found`。`existing` 为真的草稿不收图，409 `conflict`。重传同一张照样 200。
3. `POST /square/clips/<id>/publish`：图片没传齐 409 `images_missing`，返回体多一个 `need`。被管理员隐藏 409 `recommend_hidden`；推荐满 500 条 409 `too_many_recommendations`；同一篇刚被别人放进广场 409 `conflict`（再发布一次就落到那一篇）。已发布过的再调一次，结果一样。放文件和记推荐在同一个事务里，任何一步失败都整体回滚，文件回到草稿，草稿可以再发布。

- 草稿只有本人能传图、发布；别人的草稿 id 跟不存在的一样，404 `not_found`。草稿不出现在广场。24 小时没发布的草稿由 worker 清掉。
- 存放：`public/vault/Spark/广场/<YYYY-MM>/<YYYYMMDD>_<标题>.md`（日期按 UTC 发布那天，重名加 `_2`），图片在同目录 `attachments/`。同名不同内容的图另取一个没用过的名字（先试内容 sha256 前 16 位 + 扩展名），正文里的 `](attachments/<名>)` 引用一次换好。副本文件头不写账号 id，建立人只记在库里。
- 新副本的路径避开管理员隐藏过的路径和推荐表里有记录的路径（撤到回收区的旧副本的推荐不会被新副本继承）。
- 管理员隐藏的剪藏副本：`/public/tree` 不列，`/public/file` 回 404，恢复后照旧。只被隐藏副本引用的图片（同目录 `attachments/<名>`）同样不列、回 404；有 active 副本也引用的照旧能看。公共订阅的文章被隐藏只从广场去掉，照旧能下载。对剪藏副本 `POST /recommend` 时它要是 active，不是回 409 `recommend_hidden`。
- 撤回：`DELETE /recommend?path=`。剪藏的最后一个推荐人撤回，副本和只有它用的图片移进 `public/trash/square/`，不删；广场不再显示，同一篇以后可以重新推荐。
- 管理：剪藏条目跟公共条目一样出现在 `spark-admin square list` 和管理后台「广场」页，`square hide <path>` 同样管用。

## 私有区（第 2 步）

代码在 `cloud/api/private.py`，文件操作在 `cloud/private/files.py`。这是给第 5 步客户端直连打底的最小一版，不是完整的同步协议（没有墓碑，第 5 步可能大改）。

**账号只来自令牌**。处理函数拿库的唯一办法是 `private_root()`，它只读令牌验出来的账号。任何接口都没有「账号」参数：网址参数只读 `path`，请求头只读 `If-Match`、`If-None-Match`，请求体只当文件正文。路径永远解析在本人的库里，所以「别人的文件」对你就是不存在。

**位置**：`<数据根目录>/users/<账号 id>/vault/`，路径相对这一层（如 `Spark/笔记/a.md`）。第一次访问私有区时建库骨架（`Spark/` 下七个顶层目录：会议、播客、信息、剪藏、论文、笔记、报告）。`users/` 本身由 `admin init` 建；不在时回 503 `private_unavailable`，不顺手建。

**清单** `GET /private/tree`：

- `sha` 是 git 的 blob sha，同 `/public/tree`。`mtime_ms` 是修改时刻的毫秒数。按路径排序。
- 不进点开头的文件夹，不列点开头的文件和 `.log`、`.tmp`、`.partial`，不跟随任何符号链接（库内的也不认）。

**读** `GET /private/file`：路径检查同 `/public/file`（见下一节），另外：路径上任何一级（含文件本身）是符号链接，都当作不在（404）；文件夹、不存在、`.tmp` 这类也是 404。返回带 `ETag: "<sha>"`，覆盖、删除时原样放进 `If-Match`。

**写** `PUT /private/file`：

- 路径必须在 `Spark/<七个顶层目录之一>/` 下，每一段按 UTF-8 不超过 200 字节。缺的子文件夹自动建。
- 收哪些（v0.4 第 2 批，扩展名不分大小写）：

  | 扩展名 | 单个上限 | 文件头必须是 | 下载时的类型 |
  |---|---|---|---|
  | `.md` | 8 MB（`private_file_mb`） | 正文是 UTF-8 | `text/markdown`，内嵌 |
  | `.png` | 20 MB（`private_image_mb`） | `89 50 4E 47 0D 0A 1A 0A` | `image/png`，内嵌 |
  | `.jpg` `.jpeg` | 20 MB | `FF D8 FF` | `image/jpeg`，内嵌 |
  | `.gif` | 20 MB | `GIF87a` 或 `GIF89a` | `image/gif`，内嵌 |
  | `.webp` | 20 MB | 0–3 字节 `RIFF`，8–11 字节 `WEBP` | `image/webp`，内嵌 |
  | `.pdf` | 50 MB（`private_pdf_mb`） | `%PDF-` | `application/pdf`，加 `Content-Disposition: attachment` |

  别的扩展名（含 `.svg`、没有扩展名）回 400 `bad_type`。文件头跟扩展名对不上回 400 `type_mismatch`，什么都不写。
  超过这一类的上限回 413 `too_large`，消息写明这一类的上限。
- 没带 `Content-Length` 回 411 `length_required`。`Content-Length` 超过这一类的上限回 413 `too_large`；
  新建时 `Content-Length` 加上现在的用量超过总量回 413 `quota_exceeded`。这两种都不收请求体。
- `Spark/` 往下最多 12 层文件夹（含七个顶层目录那一层），超了回 400 `too_deep`，什么都不建。删除也按这条查。
- 请求体不超过 8 MB 的：先读请求体、后写盘。同时在读请求体的最多 8 个（每个最多 8 MB 进内存），读完才进写盘的闸门，同时在写盘的最多 4 个。哪一道满了都马上回 503 `busy`，带 `Retry-After: 2`，不排队。
- 请求体超过 8 MB 的：边收边写进 `users/<id>/tmp/` 的临时文件，同时算 sha，不整个进内存。同时最多 2 个，满了回 503 `busy`，带 `Retry-After: 5`。传一半断开、没收全：删掉临时文件，库里不留东西（回 400）。
- 跟已有的兄弟名字只差大小写或只差 NFC/NFD 的，回 409 `name_conflict`（拉到 Mac 会撞名）。
- 必须带条件，二者只能带一个：新建带 `If-None-Match: *`；覆盖带 `If-Match: <现有文件的 sha>`（可以带双引号，不收 `W/`、`*`、多个值）。都不带回 428 `precondition_required`；写法不对回 400 `bad_precondition`。
- 条件写对图片、PDF 跟 `.md` 完全一样，`sha` 都是按文件原始字节算的 git blob sha。
- 条件对不上回 412 `precondition_failed`，返回体是 `{"error": {"code", "message", "current_sha"}}`，`current_sha` 是当前文件的 sha（文件不在时是 `null`），响应头 `ETag` 也有。
- 重发：第一次其实成功了、客户端没收到，重发得到 412；`current_sha` 等于自己这份内容的 sha，就当成功。所以不接幂等记录。
- 写在这个账号的库锁里，先写到 `users/<id>/tmp/` 再原子地放到位置上。中途出错不留半个文件。

**删** `DELETE /private/file`：必须带 `If-Match`，路径规矩同写。文件移进 `users/<id>/trash/<UTC 日期>/…`，不直接删；回收区不在库里，清单里看不到。回收区的列出、恢复、彻底删除见下面「回收区」（v0.4 第 3 批）。

**上限**：

- 用量按占盘算：每个文件按大小向上取整到 4096 字节、至少 4096（空文件也算 4096）；每个文件夹算 4096。库、回收区、`tmp/` 一起算（删掉的也算，不然「写了删、删了写」能把盘写满）。只加文件大小的话，空文件、深文件夹不占用量，能绕过上限。
- 总量上限默认 2048 MB（`private_quota_mb`）。写之前比一下（新文件和要新建的文件夹都算进去），超了回 413 `quota_exceeded`「云端空间满了（已用 X MB，上限 Y MB）…」，什么都不写。大文件按 `Content-Length` 先比一次（只在新建时），收完在锁里按实际大小再比一次。
- `GET /private/usage` 的 `upload_types`：扩展名 → 单个文件的字节上限，取当前配置，例 `{".md": 8388608, ".png": 20971520, …, ".pdf": 52428800}`。旧服务器没有这个键：客户端当作只收 `.md`、上限 8 MB。
- `GET /private/usage` 的 `trash`：有回收区接口时是 `{"retention_days": N}`（N 取 `private_trash_days`，默认 30）。旧服务器没有这个键：客户端当作没有回收区。客户端回收区界面要写明「N 天后自动清除」。
- 条目数上限（文件加文件夹，含回收区）默认 50000 个（`private_max_entries`），超了回 413 `too_many_entries`，什么都不写。
- 删除、恢复、彻底删除不受这两个上限挡，满了也能做（删除会让回收区多出东西，彻底删除才腾出空间）。恢复时要新建文件夹的，照样查条目数上限。
- 用量按账号缓存 60 秒，是软上限：并发写可能超出一点。

**缓存**：指纹缓存和用量缓存一个账号一份，键是令牌里的账号 id。第 1 步 `/public/tree` 的缓存只按相对路径做键，私有区不照抄。

**日志**：路径放在网址参数里，访问日志不记网址参数，所以私有文件名不进日志。错误消息里不带路径。

**经 Caddy 的上限**（第 2 步第 9 批，v0.4 第 2 批改，`cloud/deploy/Caddyfile`）：`PUT /api/v1/private/file` 的请求体上限 50 MiB（跟三项上限里最大的 `private_pdf_mb` 默认值一致），不缓冲；别的 `/api/v1/*` 上限 64 KiB，`reverse_proxy` 先收完请求体（`request_buffers 64KiB`）再转给接口进程。把三项上限里任何一项调到 50 以上的，`Caddyfile` 里的 50MiB 要跟着改成最大的那个，否则大文件在 Caddy 那一层就被 413 挡回。Caddy 读请求的时限是 300 秒（整个站点一个值，Caddy 不能按路径分）。

## `/public/file` 的路径检查

复用个人版的沙箱 `core/api_v1/sandbox.resolve`。下面这些回 400 `bad_path`：

- 空、超过 1024 个字符；
- 绝对路径、`~` 开头、盘符、反斜杠、控制字符和空字节；
- 空段、多余的 `/`；
- 任何以点开头的段：`.`、`..`、`.obsidian/…`、`Spark/.hidden.md`；
- 解开符号链接以后落到公共库外面的（包括前缀相同的兄弟目录）。

文件夹、不存在的文件、FIFO 等非普通文件、`.log`、`.tmp`、`.partial` 回 404。库内的符号链接解开以后，真实位置也要过同一套规则（`x.md -> .git/config` 回 404）。打开文件时不跟随最后一级的符号链接，用非阻塞方式打开。

**回收区**（v0.4 第 3 批，`cloud/private/trash.py`；规格 `docs/云端规格/v0.4-私有区上传和回收区.md` 第 2 节）：

- id：`<YYYYMMDD>-<HHMMSS>-<16 位小写十六进制>`，例 `20261206-101530-0123456789abcdef`，就是格子在 `trash/<YYYY-MM-DD>/<HHMMSS>-<十六进制>` 的位置。只收完全符合这个格式的（只认 ASCII 数字）；别的写法、别人的 id 一律 404 `not_found`。
- `GET /private/trash` 每条：`{"id", "path", "name", "size", "deleted_at", "expires_at", "restorable"}`。`path` 是原路径（取自格子里的 `.origin`）；`.origin` 坏了、缺了或原路径不合写入规则时 `path` 是 `null`、`restorable` 是 `false`。格子里的文件跟原路径最后一段对不上（或者是符号链接）也是 `false`。`deleted_at` 取自 id（Unix 秒），`expires_at` = `deleted_at` + `retention_days` 天。按 `deleted_at` 从新到旧，同一秒按 id。最多返回 5000 条，超了加 `"truncated": true`；`count` 是回收区里的总条数。不列不合格式的目录，不跟随符号链接。
- `POST /private/trash/<id>/restore`：在本人的库锁里放回原路径，文件的字节不动（`sha` 跟删除前一样），格子和空了的日期目录一并去掉。原路径的父文件夹不在就按写入的规则新建（含 12 层上限）。原位置已有文件或文件夹 409 `exists`；只差大小写或 NFC/NFD 409 `name_conflict`；路径上有一段不是文件夹 409 `path_conflict`；`restorable` 为 `false` 的 409 `not_restorable`；新建文件夹会超条目数上限 413 `too_many_entries`。这些情况回收区和库都不动。从不覆盖已有文件。
- `DELETE /private/trash/<id>`：彻底删掉这个格子（文件和 `.origin`），不能恢复。客户端要先让用户确认，服务器不做二次确认。写审计 `private.trash_purged`（`actor`、`target` 都是账号 id），`detail` 只有原路径和大小。
- 自动清理：worker 每天（UTC）一次，清掉进回收区满 `retention_days` 天的格子，每个写审计 `private.trash_expired`（`actor` 是 `worker`，`target` 是账号 id，`detail` 只有原路径和大小）。同时清掉每个账号 `tmp/` 里一小时以前的临时文件。
- 管理员没有删用户某个文件的命令，也不读用户的私有文件。访问日志记得到 id，记不到文件名。

## 错误

格式：`{"error": {"code": "...", "message": "..."}}`。消息里不带路径、令牌、密码、异常原文。

| 状态 | code | 什么时候 |
|---|---|---|
| 400 | `bad_host` | Host 不对 |
| 400 | `token_in_url` | 令牌放在了网址里 |
| 400 | `bad_request` | 请求体不是 JSON 对象，或缺字段、字段不是文字 |
| 400 | `bad_email`、`weak_password` | 注册、改密码、忘记密码时输入不合要求（密码至少 10 个字符；v0.4 起新密码只收可打印 ASCII，正文是「新密码只收英文键盘的字符（字母、数字、符号）。请切到英文输入（ABC）再输。」）。登录不查字符范围，v0.4 以前设的密码照样能登录 |
| 400 | `code_invalid` | 凭验证码重设时：验证码不对、过期、用过、作废，或邮箱没有可用的码，都是「验证码无效」 |
| 400 | `invite_invalid` | 邀请码没有、过期、用过、作废、邮箱对不上、邮箱已注册：都是「邀请码无效」 |
| 400 | `bad_path` | 见「`/public/file` 的路径检查」 |
| 400 | `bad_cursor` | `/latest` 的 `before` 不是上一页给的 `next_before`；`/square` 的 `cursor` 不是上一页给的 `next_cursor` |
| 400 | `bad_precondition` | 私有区的 `If-Match`、`If-None-Match` 写法不对，或两个都带了 |
| 400 | `bad_type` | 私有区写入：扩展名不在 `.md`、png、jpg、jpeg、gif、webp、pdf 里（v0.4 起；以前回 `not_markdown`） |
| 400 | `type_mismatch` | 私有区写入、剪藏图片：文件头跟扩展名对不上 |
| 400 | `name_too_long`、`not_utf8`、`too_deep` | 私有区写入：某一段超过 200 字节、`.md` 正文不是 UTF-8、`Spark/` 往下超过 12 层 |
| 400 | `incomplete_body` | 私有区写入：请求体比 `Content-Length` 少（连接断了），什么都没写 |
| 400 | `bad_nickname` | 昵称不合规：长度、字符、保留名、全数字，或缺了、空了 |
| 400 | `bad_note` | 推荐的附言超过 140 个字符，或有换行、控制字符 |
| 400 | `has_notes` | 推荐的剪藏里还有划线、批注或读后感（代码里的不算） |
| 400 | `no_source` | 推荐的剪藏没有原链接 |
| 400 | `sha_mismatch` | 剪藏图片跟第一步报的 sha256 或大小不一样 |
| 401 | `unauthorized` | 没有有效的令牌 |
| 401 | `login_failed` | 邮箱不存在、密码不对、账号停用：都是「邮箱或密码不对」，状态码和返回体逐字节相同 |
| 403 | `wrong_password` | 改密码时旧密码不对 |
| 403 | `nickname_required` | 没设昵称就推荐 |
| 404 | `not_found` | 没有这个接口，或没有这个文件，或要关注的订阅不在目录里，或回收区里没有这个 id（含写法不对、别人的 id） |
| 405 | `method_not_allowed` | 方法不对 |
| 409 | `name_conflict`、`path_conflict`、`not_regular` | 私有区写入、恢复：只差大小写或 NFC/NFD 的同名；路径上有不是文件夹的东西；位置上不是普通文件 |
| 409 | `exists` | 回收区恢复：原位置已经有同名文件，没有覆盖 |
| 409 | `not_restorable` | 回收区恢复：这一项找不到原位置，只能彻底删除 |
| 409 | `nickname_taken` | 昵称已被占用（按规整写法比） |
| 409 | `recommend_hidden` | 这条推荐或这个条目被管理员下架了 |
| 409 | `too_many_recommendations` | 同时显示的推荐到了 500 条 |
| 409 | `images_missing` | 发布剪藏时图片还没传完，返回体带 `need` |
| 409 | `conflict` | 发布剪藏时同一篇刚被别人放进广场，或同名文件、图片刚出现。再发布一次 |
| 409 | `changed` | 私有区写、删：核对条件时文件正好被换掉了。重试即可 |
| 412 | `precondition_failed` | 私有区的条件对不上，返回体带 `current_sha` |
| 411 | `length_required` | `PUT /private/file` 没带 `Content-Length` |
| 413 | `payload_too_large` | 请求体超过 64 KB（`PUT /private/file` 是三类上限里最大的，默认 50 MB；`POST /square/clips` 13 MB；剪藏图片 20 MB） |
| 413 | `quota_exceeded`、`too_large`、`too_many_entries` | 私有区总量到了上限；单个文件超过上限；条目数到了上限。`too_large` 也用于剪藏：正文超过 2 MB、图片超过张数或大小 |
| 428 | `precondition_required` | 私有区写、删没带条件 |
| 429 | `rate_limited` | 限速，带 `Retry-After`（秒） |
| 429 | `too_many_drafts` | 同时没发布的剪藏草稿到了 3 个 |
| 500 | `internal_error` | 服务端出错 |
| 503 | `busy` | 同时在算密码哈希的请求满了，或同时在传、在写的私有文件满了，或数据库忙，或私有库的锁 10 秒内拿不到，或广场锁 30 秒内拿不到，带 `Retry-After`（私有库的锁拿不到时可能不带） |
| 503 | `public_unavailable`、`subscriptions_unavailable` | 公共库还没建，或订阅列表读不出来（`/catalog`、`/latest`、`PUT /follows/…` 也会回后者） |
| 503 | `private_unavailable` | `users/` 不在，私有库建不了 |
| 503 | `reset_unavailable` | 没开发信：「现在不能自助找回密码，请联系管理员」 |

## 防护

- **来源 IP**：直连方是回环地址（Caddy）时，才认 `X-Forwarded-For` 的最右一项；写坏了用直连地址。只用于限速和访问日志。IPv6 按 /64 算一个来源。
- **限速**，两层，都是 15 分钟窗口：
  - 同一来源加邮箱，登录错 5 次（第 4 批，存在数据库里）。注册、改密码各有自己的一份。
  - 同一来源，登录加注册一共 30 次，不分成败（这一批加的，放在进程内存里，重启清零）。挡住换着邮箱试同一个密码。
  - 不按邮箱锁账号：那样谁都能故意锁住别人的账号。
- **同时算密码哈希**：scrypt 同时最多算 2 个（`cloud/accounts/passwords`）。登录、注册、改密码三个接口同时最多处理 4 个，多的马上回 503，不让等哈希的线程越堆越多。被 503 挡回的请求不计入按来源的 30 次。
- **邮箱不存在**也算一次假的哈希，耗时跟密码不对相近。
- **响应头**：`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`、
  `Content-Security-Policy: default-src 'none'; …; frame-ancestors 'none'; form-action 'none'; sandbox`。`Server` 只写 `Spark`。
- **日志**：每个请求一行「方法 路径 状态 来源」，路径不带网址参数，控制字符转成 `\xNN`。不记请求体、请求头。出错只记异常的类名，不记堆栈。werkzeug 自带的访问日志关掉了。审计（谁登录了）在数据库的 `audit_log` 表里，由 `cloud/accounts` 写。
- 第 1 步没有写内容的接口，所以不接幂等记录。以后接的时候要把 `/auth/*` 排除在外（登录返回里有令牌）。私有区的写、删靠条件（`If-Match`、`If-None-Match`）防重发，也不接幂等记录。

## 私有工作台（v0.5）

全部要登录。后台任务由单独的 `spark-workbench` 进程做，接口只收任务、查状态。钥匙文件 `SPARK_CLOUD_REPORT_KEY_FILE` 不在时，写入类接口回 503。细节见 `docs/云端规格/v0.5-私有工作台.md`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET、POST | `/workbench/reports` | 报告任务列表；提交洞察、复盘（带用户的 API 密钥和同意标记） |
| POST | `/workbench/meeting-topics` | 提交会议整理的预览；`GET …/<preview_id>` 查结果 |
| POST、PUT | `/workbench/transcriptions` | 上传录音排队；`PUT` 的 `action` 为 `pause`、`resume`、`stop` |
| DELETE | `/workbench/transcriptions/<job_id>` | 把未开始的录音移出队列 |
| POST | `/workbench/transcription-links` | 提交录音链接（只收 HTTPS） |
| GET、POST | `/workbench/subscriptions` | 私人订阅列表、新增 |
| PUT、DELETE | `/workbench/subscriptions/<feed_id>` | 修改、删除 |
| GET、POST | `/workbench/subscriptions/<feed_id>/candidates` | 候选集 |
| GET | `/workbench/subscriptions/<feed_id>/items` | 条目 |
| GET | `/workbench/subscription-inbox`、`/workbench/subscription-library` | 收件箱、库 |
| GET、PUT | `/reading/annotations`、`/reading/flags` | 批注、已读标记 |
| GET、POST、PUT | `/reading/jottings` | 随手记 |

- 用户提交的 API 密钥由服务器加密保存，任务结束、失败或账号停用时清掉。
- 进程重启时正在跑的任务标为失败，用户重新提交。

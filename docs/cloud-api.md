# Spark Server 对外接口（云端第 1 步）

方案见 `docs/云端第1步方案.md` 5.1–5.4 节。代码在 `cloud/api/`，测试在 `tests/test_cloud_api.py`。

## 进程和入口

```
外网 ──443──▶ Caddy（只放行 /api/v1/*）──▶ http://127.0.0.1:8780 ──▶ spark-cloud api
```

- 启动：`bin/spark-cloud api --data-root /mnt/spark --domain <对外域名>`。端口默认 8780（`--port`、`SPARK_CLOUD_PORT`、`cloud.json` 的 `port`）。
- 只听 `127.0.0.1`，没有改监听地址的选项。TLS 在 Caddy 结束。
- 启动时打开数据库并跑迁移，再先算好一次假的密码哈希（`passwords.warm_up()`）。
- 服务器是 werkzeug 的线程服务器。慢连接交给 Caddy；单个连接的读写超时 30 秒。
- 启动失败（库打不开、端口被占）返回 1，只报异常的类名。

## 每个请求的检查顺序

1. **Host** 必须等于对外域名（不分大小写，可以带末尾的点，不能带端口）。不对回 400 `bad_host`，不看路径。
   本机做存活检查时要带上 Host 头：`curl -H 'Host: <对外域名>' http://127.0.0.1:8780/api/v1/health`。
2. **网址参数里有 `token` 或 `access_token`**：回 400 `token_in_url`。令牌只能放在 `Authorization` 头里。
3. **路径**不在下表里回 404 `not_found`（双斜杠、末尾多斜杠也是 404，不跳转）；路径对、方法不对回 405。不自动回 OPTIONS。
4. **登录**：除了 `/health`、`/auth/register`、`/auth/login`，都要 `Authorization: Bearer <令牌>`。
   没有、写法不对、过期、被作废、账号停用、改过密码：一律 401 `unauthorized`，带 `WWW-Authenticate: Bearer`。

## 接口

路径前缀 `/api/v1`。请求体都是 JSON 对象，上限 64 KB（超了回 413）。

| 接口 | 要登录 | 请求 | 返回 |
|---|---|---|---|
| `GET /health` | 否 | | `{"ok": true}` |
| `POST /auth/register` | 否 | `invite_code`、`email`、`password`、`device_name`（可选） | 201，`{"token", "expires_at", "account": {"id", "email", "role"}}` |
| `POST /auth/login` | 否 | `email`、`password`、`device_name`（可选） | `{"token", "expires_at", "account"}` |
| `POST /auth/logout` | 是 | | `{"ok": true}`，当前令牌作废 |
| `GET /auth/session` | 是 | | `{"account": {"id", "email", "role"}, "device_name", "expires_at"}` |
| `POST /auth/password` | 是 | `old_password`、`new_password` | `{"token", "expires_at", "sessions_revoked"}` |
| `GET /info` | 是 | | `{"server": "Spark Server", "version", "format_version": 1}` |
| `GET /public/subscriptions` | 是 | | `{"subscriptions": [...], "count"}` |
| `GET /public/tree` | 是 | | `{"files": [{"path", "sha", "size"}], "count"}` |
| `GET /public/file?path=…` | 是 | `path`：相对公共库的路径，只能给一个 | 文件内容 |

- `expires_at` 是 Unix 秒。令牌有效 90 天，用一次往后顺延。
- **改密码**：这个账号的全部会话作废，包括发请求的这个。返回里的新令牌给当前设备接着用，设备名沿用当前会话的。
- 最后三个是临时的只读接口（方案 11.6 节），格式在第 3 步重定。
  - 公共库是 `<数据根目录>/public/vault/`，路径相对这一层（如 `Spark/播客/节目/单集.md`）。
  - `sha` 是 git 的 blob sha：`sha1("blob <大小>\0" + 内容)`，跟个人版的同步清单一样。
  - 清单不进点开头的文件夹，不列点开头的文件和 `.log`、`.tmp`、`.partial`，不跟随文件夹的符号链接，不列指向库外的文件。清单里有的都能下载。
  - 订阅列表只回 `id`、`kind`、`name`、`category`、`url`、`source_type`、`auto_check`、`skip_shorts`、`created_at`、`last_checked_at`。`output_dir`、`folder` 是主机上的路径，不回。

## `/public/file` 的路径检查

复用个人版的沙箱 `core/api_v1/sandbox.resolve`。下面这些回 400 `bad_path`：

- 空、超过 1024 个字符；
- 绝对路径、`~` 开头、盘符、反斜杠、控制字符和空字节；
- 空段、多余的 `/`；
- 任何以点开头的段：`.`、`..`、`.obsidian/…`、`Spark/.hidden.md`；
- 解开符号链接以后落到公共库外面的（包括前缀相同的兄弟目录）。

文件夹、不存在的文件、FIFO 等非普通文件、`.log`、`.tmp`、`.partial` 回 404。库内的符号链接解开以后，真实位置也要过同一套规则（`x.md -> .git/config` 回 404）。打开文件时不跟随最后一级的符号链接，用非阻塞方式打开。

## 错误

格式：`{"error": {"code": "...", "message": "..."}}`。消息里不带路径、令牌、密码、异常原文。

| 状态 | code | 什么时候 |
|---|---|---|
| 400 | `bad_host` | Host 不对 |
| 400 | `token_in_url` | 令牌放在了网址里 |
| 400 | `bad_request` | 请求体不是 JSON 对象，或缺字段、字段不是文字 |
| 400 | `bad_email`、`weak_password` | 注册、改密码时输入不合要求（密码至少 10 个字符） |
| 400 | `invite_invalid` | 邀请码没有、过期、用过、作废、邮箱对不上、邮箱已注册：都是「邀请码无效」 |
| 400 | `bad_path` | 见上一节 |
| 401 | `unauthorized` | 没有有效的令牌 |
| 401 | `login_failed` | 邮箱不存在、密码不对、账号停用：都是「邮箱或密码不对」，状态码和返回体逐字节相同 |
| 403 | `wrong_password` | 改密码时旧密码不对 |
| 404 | `not_found` | 没有这个接口，或没有这个文件 |
| 405 | `method_not_allowed` | 方法不对 |
| 413 | `payload_too_large` | 请求体超过 64 KB |
| 429 | `rate_limited` | 限速，带 `Retry-After`（秒） |
| 500 | `internal_error` | 服务端出错 |
| 503 | `busy` | 同时在算密码哈希的请求满了，或数据库忙，带 `Retry-After` |
| 503 | `public_unavailable`、`subscriptions_unavailable` | 公共库还没建，或订阅列表读不出来 |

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
- 第 1 步没有写内容的接口，所以不接幂等记录。以后接的时候要把 `/auth/*` 排除在外（登录返回里有令牌）。

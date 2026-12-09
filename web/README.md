# Spark Web 独立客户端

面向桌面端「纸质书桌 + 宽阔留白 + 整页沉浸阅读」设计的独立 Web 客户端（React 19 + TypeScript + Vite），通过同源代理仅以 HTTP API 与 Spark 后端（默认 `http://127.0.0.1:8760`）通信。

## 前置条件

先在仓库根目录启动 Spark 后端服务：

```bash
python3 spark.py
```

## 本地开发（热更新）

```bash
cd web
npm install
npm run dev
```

开发服务器默认监听 `http://127.0.0.1:5173`，并将 `/api`、`/read`、`/summit/api`、`/insight/api`、`/review/api` 等请求自动代理至后端。

## Spark Cloud 本机测试

在 `web/` 里用已部署的 Spark Cloud 地址启动 Web 客户端：

```bash
npm install
SPARK_CLOUD_URL=https://spark.example.com npm run dev
```

打开 `http://127.0.0.1:5173/cloud`，使用云端账号登录，或用邀请码注册。可在「订阅目录」按论文、会议、播客、信息筛选并关注订阅，再到「我的最新」按类阅读。云端返回同一期播客的多份稿件时，阅读页会显示小结、整理稿和文字记录切换。云端目录为空时，先由管理员添加公共订阅并等待处理完成。这个入口只需云端服务运行。

在「广场」浏览公开推荐。在公共笔记的阅读页可以查看、发表和撤回推荐。第一次推荐前先设置公开昵称。「我的」可浏览云端私有文件、按服务器允许的类型上传文件、从回收区恢复或彻底删除文件。打开 `/` 仍可连接本机 Spark 个人版。

发布版用 `npm run build` 构建，在 `npm start` 时设置同一个 `SPARK_CLOUD_URL`，再打开 `http://127.0.0.1:8761/cloud`。令牌在当前页面内存中，刷新页面后重新登录。

## 独立部署 Spark Cloud 网页

在 `web/` 运行 `npm ci` 和 `npm run build:cloud`，把 `dist-cloud/` 的内容放到 Caddy 可读的目录。
`deploy/cloud-web.caddy` 是供同一台 Spark Cloud 主机使用的站点示例。先为网页域名添加 DNS 记录，再在 Caddy 的站点配置中导入此文件。给 Caddy 设置以下环境变量。

| 变量 | 示例 |
| --- | --- |
| `SPARK_WEB_HOST` | `app.example.com` |
| `SPARK_WEB_BACKEND_HOST` | `spark.example.com`，现有后端接受的域名 |
| `SPARK_WEB_ROOT` | `/srv/spark-cloud-web/current`，包含 `cloud.html` 和 `assets/`，可省略 |

用 `caddy validate` 验证完整配置后，再按主机的 Caddy 服务配置应用。网站首页显示 Spark Cloud 登录页。`/cloud-api/health` 可检查网页与后端的连通性。公网构建仅包含云端界面，接口转发到同机的 Spark API。

## 生产构建与独立端口运行

```bash
cd web
npm run build
npm start
```

独立静态托管与安全代理默认运行在 `http://127.0.0.1:8761`。支持环境变量：

- `SPARK_WEB_HOST`：监听地址，默认 `127.0.0.1`
- `SPARK_WEB_PORT`：监听端口，默认 `8761`
- `SPARK_SERVER_URL`：Spark 后端地址，默认 `http://127.0.0.1:8760`
- `SPARK_API_TOKEN`：可选 Bearer Token，自动附带到上游请求头

## 检查与测试

```bash
cd web
npm run typecheck
npm test
npm run build
```

### 云端工作台

在「工作台」里选本人私有库中的 Markdown 笔记，可以创建洞察分析报告或所选笔记的综合复盘。每次提交要确认将所选笔记交给 OpenRouter，并输入本人使用的模型密钥。后台任务按账号保存到「我的 → 报告」。原有工作台的定期阅读复盘等入口有各自的数据来源。

该功能需要部署包含私有报告队列的后端。给 API 与 worker 配置同一份 32 字节的任务加密密钥文件，路径通过 `SPARK_CLOUD_REPORT_KEY_FILE` 提供给两个进程。默认不开启。任务加密密钥应与数据盘分开保存。可以用 systemd drop-in 配置以下两行，源文件由管理员以 root 读取。

```ini
[Service]
LoadCredential=spark-report-key:/etc/spark/report-jobs.key
Environment=SPARK_CLOUD_REPORT_KEY_FILE=%d/spark-report-key
```

工作台使用服务器配置的 OpenRouter 模型，以及用户为本次任务提供的密钥。任务入队时加密密钥，完成、失败或排队过期时清除队列中的加密密钥。不保存供下次使用的默认密钥。

会议整理可粘贴最多 18,000 字的文字记录，或选择私有库中的一篇 Markdown。录音转写使用本次提供的 OpenAI API 密钥，支持最多 24 MB 的音频。录音临时保存在提交者的私有区供队列读取，任务处理后清理。文字记录和纪要保存在「我的 → 会议」。

私人订阅接收 HTTPS RSS 或 Atom 地址。后台每小时检查一次，也可手动检查。播客和信息条目分别保存在当前账号的「我的 → 播客」和「我的 → 信息」。一条订阅可选用 OpenRouter 生成小结，播客也可选用 OpenAI 转写不超过 24 MB 的音频。用于自动处理的密钥与订阅地址加密保存，移除订阅会删掉配置，已生成的笔记仍在私有库。

「采集与处理」沿用 Mac 的四个入口。会议整理可从粘贴的文字提取至多六条 HTTPS 链接，接受公开正文、文本、字幕，以及提供公开中英文字幕的 YouTube 视频或播放列表。导入材料与纪要分别保存在「我的 → 会议」。网页和字幕按可读取的公开内容处理。

播客和信息订阅可直接填写 RSS/Atom，也可填写提供公开 RSS/Atom 的站点主页。播客同时支持 Apple Podcasts 节目地址。查看已导入条目时可以按标题搜索。填了 OpenAI 密钥的播客会把可用的音频单集加入转写队列，结果写在相应私有播客目录。

转写队列可上传多个文件或加入 HTTPS 音视频直链，每个最多 24 MB。暂停会让当前一项处理完，之后不再领取本账号的待转写任务。续跑会接着处理已排队的录音。暂停状态跨服务重启保留，待转写录音最长保留七天。

# Spark Cloud 线上源码与迁移差异

## 线上后端

线上 API 使用提交 `80d46db1ecd16fbccf58c89ced304ece92a38988`，于 2026 年 12 月 11 日 15:42（伦敦时间）切换。这个提交保留了原始 Git 历史，依次为：

| 提交 | 内容 |
| --- | --- |
| `cb960183edc942c66c8c51087fcebf015df8bd12` | 官方标签 `cloud-v0.5` |
| `bbb78f24ac0ab5239ef05cc0fc808b5186d02e04` | v0.5 兼容构建，保留线上工作台的账号密钥、默认模型和既有迁移 |
| `80d46db1ecd16fbccf58c89ced304ece92a38988` | 支持 WebVTT 的短时间戳，数据库迁移与上一个发布一致 |

部署由 `bhb12138` 授权、Codex 辅助执行。后端使用 `cloud/deploy/make-release.sh` 构建发布包，通过 SSH 上传到 GCP Compute Engine VM，核对 SHA-256 并备份 SQLite 后，用 `spark-release` 切换。API、公共 worker 和私有工作台由 systemd 管理。

## 线上网页

Caddy 独立提供网页静态发布 `22181c4a4816-web-48fcca4c`。本分支的 `web/` 来自该发布的源码快照。使用 Node.js 24.23.0 与仓库锁文件可重建网页。三个构建文件已逐字节与线上文件核对。

```bash
cd web
npm ci
npm run build:cloud
```

| `web/dist-cloud/` 下的文件 | SHA-256 |
| --- | --- |
| `cloud.html` | `48fcca4c47c203bd13b0b0442908cf236baf96e7003dfa3ae68e2b90a9e8d5a1` |
| `assets/cloud-ChtDiqLc.js` | `9906a8b23db81dc05b528e39a2bd1d1ced6bfa6e2e0fead68204545fef1efb66` |
| `assets/cloud-BZX9qyiP.css` | `86e7d83566b119c348ead53d93bf5973bd718018ca16f8e3a17f625b21fa80ac` |

## 两份 0014

| 来源 | 迁移文件 | 建立的表 |
| --- | --- | --- |
| 线上，v0.5 切换前后均核对为 `0014` | [0014_private_workbench_settings.sql](../cloud/db/migrations/0014_private_workbench_settings.sql) | `private_workbench_settings` |
| 作者的 `main`，核对点为 `c20315f` | [0014_subscription_suggestions.sql](https://github.com/minxu23/spark/blob/c20315f51ee93d04ea8e5df21fb36ef331988c6e/cloud/db/migrations/0014_subscription_suggestions.sql) | `subscription_suggestions` |

**请在迁移方案通过验证前暂停运行 `update.sh`。** 迁移记录以数字为准。对已有线上 `0014` 的库，直接换成作者的 `0014` 后，迁移器会认定编号已执行，从而跳过订阅建议建表。发布脚本比较迁移文件名时，也会把移走原文件判作移除迁移。

已用新建的本地 SQLite 数据库复现跳过建表。保留生产 `0014` 并给订阅建议追加一个新编号的 SQL 实验通过，空库和已应用生产 `0014` 的库都能建齐两张表。正式编号由集成时的迁移顺序决定。若其他环境已经应用过订阅建议的 `0014`，集成方案也要识别并兼容那条迁移历史。正式升级前，在生产数据库副本上验证迁移、外键以及工作台设置和订阅建议两项功能。

## 工作台凭据

用户提交的 OpenRouter 和 OpenAI 密钥用 AES-256-GCM 加密，SQLite 保存密文。加密使用随机 nonce，关联数据绑定账号和任务、订阅或服务商设置。设置接口返回是否配置及默认模型。32 字节主密钥由 VM 上的 systemd `LoadCredential` 提供给 API 和私有工作台。分支内容为源码和迁移说明。

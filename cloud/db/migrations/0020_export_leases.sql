-- 0020：导出的租约（v0.7 批 7b，docs/云端规格/v0.7-社交与数据主权.md 第四节）。
-- 导出是流式下载，不落盘；这张表只用来限制「每个账号同时只能一个导出」和「全服务同时最多几个」。
-- 租约有到期时间（防进程被杀后留下死租约）；正常结束、客户端断线时由生成器的 finally 释放。
CREATE TABLE export_leases (
    account_id TEXT    PRIMARY KEY REFERENCES accounts (id) ON DELETE CASCADE,
    started_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
) STRICT;

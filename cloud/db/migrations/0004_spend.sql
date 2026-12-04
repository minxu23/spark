-- 0004：费用统计和预算上限（云端第 2 步方案第 6 节，第 8 批）。
-- 时间一律是 UTC 整数秒。金额一律是整数，单位是百万分之一美元（micros），不用浮点。
-- 只加表、加列，不改已有行。

-- 向 OpenRouter 查到的用量快照（GET https://openrouter.ai/api/v1/key，worker 写）。
-- total_micros：这把钥匙的累计花费（返回里的 usage）。
-- month_micros：这把钥匙在当前 UTC 自然月的花费（返回里的 usage_monthly）。
-- key_epoch：钥匙的分段号。写入时 total_micros 比上一条小（累计值倒退），就当换了钥匙，分段号加 1。
-- 表里不存钥匙，也不存钥匙的指纹。本月花费怎么算见方案 6.2 节。
CREATE TABLE spend_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    at           INTEGER NOT NULL,
    source       TEXT    NOT NULL CHECK (source IN ('openrouter')),
    total_micros INTEGER NOT NULL CHECK (total_micros >= 0),
    month_micros INTEGER NOT NULL CHECK (month_micros >= 0),
    key_epoch    INTEGER NOT NULL DEFAULT 0 CHECK (key_epoch >= 0)
) STRICT;
CREATE INDEX spend_snapshots_at ON spend_snapshots (source, at);

-- 每个任务的模型花费：任务后的累计值减任务前的累计值（同一段钥匙才算，否则记 0）。
ALTER TABLE jobs ADD COLUMN cost_micros INTEGER NOT NULL DEFAULT 0;
-- 转写花费的估算。Spark Cloud 暂不处理需要转写的节目（方案 6.1 节），眼下总是 0，表示没算。
ALTER TABLE jobs ADD COLUMN asr_cost_micros INTEGER NOT NULL DEFAULT 0;

-- 管理员在后台能改的少量设置。第一版只有预算上限（键 budget_micros，值是整数的文字）。
CREATE TABLE server_settings (
    key        TEXT    PRIMARY KEY,
    value      TEXT    NOT NULL,
    updated_by TEXT    NOT NULL,
    updated_at INTEGER NOT NULL
) STRICT;

-- 预算事件：warn（到提醒线）、pause（到上限，暂停处理）、resume（上限调高后恢复）。
-- warn 一个月只能有一条（下面的部分唯一索引保证）；pause、resume 只在状态翻转时写。
CREATE TABLE budget_events (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    month  TEXT    NOT NULL,                      -- 'YYYY-MM'（UTC）
    kind   TEXT    NOT NULL CHECK (kind IN ('warn', 'pause', 'resume')),
    at     INTEGER NOT NULL,
    detail TEXT    NOT NULL DEFAULT ''
) STRICT;
CREATE INDEX budget_events_month ON budget_events (month, id);
CREATE UNIQUE INDEX budget_events_warn_once ON budget_events (month) WHERE kind = 'warn';

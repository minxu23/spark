-- 0002：任务记录（云端第 1 步方案 7.3、8.1 节）。
-- 一条记录是「检查一个公共订阅、处理它的新内容」的一次。时间一律是 UTC 整数秒。
-- 条数：found 检查到的新内容；selected 这次选来处理的（不超过每次上限）；processed 写成笔记的；
-- failed 失败的；waiting 等转写的；pending_fetch 被 YouTube 拦了、等补取的。
-- error 只写给人看的原因，不写钥匙、令牌。

CREATE TABLE jobs (
    id            TEXT    PRIMARY KEY,
    sub_id        TEXT    NOT NULL,
    sub_name      TEXT    NOT NULL DEFAULT '',
    kind          TEXT    NOT NULL CHECK (kind IN ('podcast', 'track')),
    trigger       TEXT    NOT NULL CHECK (trigger IN ('schedule', 'admin')),
    status        TEXT    NOT NULL CHECK (status IN ('running', 'ok', 'failed', 'stopped', 'interrupted')),
    started_at    INTEGER NOT NULL,
    finished_at   INTEGER,
    found         INTEGER NOT NULL DEFAULT 0,
    selected      INTEGER NOT NULL DEFAULT 0,
    processed     INTEGER NOT NULL DEFAULT 0,
    failed        INTEGER NOT NULL DEFAULT 0,
    waiting       INTEGER NOT NULL DEFAULT 0,
    pending_fetch INTEGER NOT NULL DEFAULT 0,
    error         TEXT    NOT NULL DEFAULT '',
    pid           INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE INDEX jobs_started ON jobs (started_at);
CREATE INDEX jobs_status ON jobs (status);

-- 0005：忘记密码的验证码（发邮件那一批）。
-- 时间一律是 UTC 整数秒。只加表，不改已有行。
-- 库里不存验证码原文，只存加盐的散列：code_hash = HMAC-SHA256(盐, 验证码)，十六进制。
-- 接口进程只插一行 pending（不生成验证码）；发信进程（mailer）生成验证码、写散列、发信、改成 sent。
--
-- status：
--   pending  等 mailer 发。code_hash 可能已写（正在发），这时验证码还不能用
--   sent     已发出。expires_at 之前、attempts 不到上限时验证码能用
--   used     用过了（一次有效）
--   void     作废：同一个账号有了新请求、错的次数到了上限、过期、账号停用或不是普通用户
--   failed   发了几次都没发出去
CREATE TABLE password_resets (
    id            TEXT    PRIMARY KEY,
    account_id    TEXT    NOT NULL REFERENCES accounts (id),
    status        TEXT    NOT NULL CHECK (status IN ('pending', 'sent', 'used', 'void', 'failed')),
    created_at    INTEGER NOT NULL,
    next_try_at   INTEGER NOT NULL,
    send_attempts INTEGER NOT NULL DEFAULT 0 CHECK (send_attempts >= 0),
    code_salt     TEXT,                                   -- 16 字节随机数（十六进制）
    code_hash     TEXT,                                   -- HMAC-SHA256(盐, 验证码)（十六进制）
    sent_at       INTEGER,
    expires_at    INTEGER,
    attempts      INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),   -- 验证码输错的次数
    finished_at   INTEGER,                                -- 变成 used、void、failed 的时刻
    reason        TEXT    NOT NULL DEFAULT ''             -- 作废、失败的原因（固定的几个词，不带邮箱和验证码）
) STRICT;

CREATE INDEX password_resets_account ON password_resets (account_id, status);
CREATE INDEX password_resets_pending ON password_resets (status, next_try_at);

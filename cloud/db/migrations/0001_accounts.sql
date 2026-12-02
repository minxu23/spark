-- 0001：账号、邀请码、会话、登录限速、审计（云端第 1 步方案第 3 节、5.3、5.4 节）。
-- 时间一律是 UTC 整数秒。表都加 STRICT。
-- 库里只存密码哈希、令牌哈希、邀请码哈希，不存原文。

CREATE TABLE accounts (
    id                  TEXT    PRIMARY KEY,
    email               TEXT    NOT NULL UNIQUE,          -- 存规整后的写法（去空白、转小写）
    password_hash       TEXT    NOT NULL,                 -- scrypt$n=…,r=…,p=…$盐$哈希
    role                TEXT    NOT NULL CHECK (role IN ('admin', 'user')),
    status              TEXT    NOT NULL CHECK (status IN ('active', 'disabled')),
    auth_epoch          INTEGER NOT NULL DEFAULT 0,       -- 改密码、停用时加一；会话里记的号对不上就无效
    created_at          INTEGER NOT NULL,
    password_changed_at INTEGER NOT NULL,
    disabled_at         INTEGER
) STRICT;

CREATE TABLE invites (
    id          TEXT    PRIMARY KEY,
    code_hash   TEXT    NOT NULL UNIQUE,                  -- 邀请码的 SHA-256（十六进制）
    email       TEXT    NOT NULL,                         -- 绑定的邮箱（规整后的写法）
    created_by  TEXT    NOT NULL,
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    used_at     INTEGER,
    used_by     TEXT    REFERENCES accounts (id),
    revoked_at  INTEGER
) STRICT;

CREATE TABLE sessions (
    id           TEXT    PRIMARY KEY,
    token_hash   TEXT    NOT NULL UNIQUE,                 -- 令牌的 SHA-256（十六进制）
    account_id   TEXT    NOT NULL REFERENCES accounts (id),
    auth_epoch   INTEGER NOT NULL,                        -- 发放时账号的 auth_epoch
    device_name  TEXT    NOT NULL DEFAULT '',
    created_at   INTEGER NOT NULL,
    last_used_at INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL,
    revoked_at   INTEGER
) STRICT;

CREATE INDEX sessions_account ON sessions (account_id);

CREATE TABLE login_attempts (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    key_hash TEXT    NOT NULL,                            -- SHA-256(用途|来源|邮箱)，不存原样的来源和邮箱
    at       INTEGER NOT NULL
) STRICT;

CREATE INDEX login_attempts_key_at ON login_attempts (key_hash, at);

CREATE TABLE audit_log (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    at     INTEGER NOT NULL,
    actor  TEXT    NOT NULL,                              -- 账号 id，或 admin-cli
    action TEXT    NOT NULL,
    target TEXT    NOT NULL DEFAULT '',
    detail TEXT    NOT NULL DEFAULT ''                    -- 不写密码、令牌、邀请码
) STRICT;

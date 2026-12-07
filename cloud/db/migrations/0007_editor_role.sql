-- spark:foreign_keys=off
-- 0007：accounts.role 加一种 editor（内容管理员，v0.3 第 d 批，方案 6a.6）。只往前，跟 0006 同一次上线。
-- SQLite 改不了 CHECK，只能重建表：建新表、原样搬数据、删旧表、新表改名、重建索引。
-- 第一行的标记让 cloud/db/migrate.py 在事务外关掉外键（事务里改 PRAGMA foreign_keys 不起作用），
-- 在同一个事务里做完，PRAGMA foreign_key_check 为空才提交，提交后再打开外键。
-- 别的表的 REFERENCES accounts (id) 是按名字写的：删旧表、新表改名成 accounts 以后照样指向它。
-- 列的顺序、类型、约束跟 0001 加 0006 的结果一样，只有 role 的 CHECK 多了 'editor'。

CREATE TABLE accounts_new (
    id                  TEXT    PRIMARY KEY,
    email               TEXT    NOT NULL UNIQUE,          -- 存规整后的写法（去空白、转小写）
    password_hash       TEXT    NOT NULL,                 -- scrypt$n=…,r=…,p=…$盐$哈希
    role                TEXT    NOT NULL CHECK (role IN ('admin', 'editor', 'user')),
    status              TEXT    NOT NULL CHECK (status IN ('active', 'disabled')),
    auth_epoch          INTEGER NOT NULL DEFAULT 0,       -- 改密码、停用、改角色时加一；会话里记的号对不上就无效
    created_at          INTEGER NOT NULL,
    password_changed_at INTEGER NOT NULL,
    disabled_at         INTEGER,
    nickname            TEXT,
    nickname_key        TEXT,
    totp_secret_enc     TEXT,
    totp_last_step      INTEGER
) STRICT;

INSERT INTO accounts_new (id, email, password_hash, role, status, auth_epoch, created_at, password_changed_at,
                          disabled_at, nickname, nickname_key, totp_secret_enc, totp_last_step)
    SELECT id, email, password_hash, role, status, auth_epoch, created_at, password_changed_at,
           disabled_at, nickname, nickname_key, totp_secret_enc, totp_last_step
    FROM accounts;

DROP TABLE accounts;

ALTER TABLE accounts_new RENAME TO accounts;

CREATE UNIQUE INDEX accounts_nickname_key ON accounts (nickname_key) WHERE nickname_key IS NOT NULL;

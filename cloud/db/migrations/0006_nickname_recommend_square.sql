-- 0006：昵称、推荐、广场、管理员两步验证的存放处（Spark Cloud v0.3 一次做完；只往前，不回退）。
-- 时间一律是 UTC 整数秒。只加表、加列，不改已有行。新表都 STRICT。
-- 回滚不能靠切发布链接：库的版本比代码新，旧代码拒绝启动。升级前给数据盘打快照，回滚 = 恢复快照。
-- jobs 表不动：会议、论文的种类存在 subscriptions.json 的 cloud_kind 里，不进 jobs。

-- 昵称。nickname 是 NFC 写法（显示用）；nickname_key 是 NFKC → casefold → 去空格（查重用）。NULL = 没设。
ALTER TABLE accounts ADD COLUMN nickname     TEXT;
ALTER TABLE accounts ADD COLUMN nickname_key TEXT;
CREATE UNIQUE INDEX accounts_nickname_key ON accounts (nickname_key) WHERE nickname_key IS NOT NULL;

-- 管理员两步验证（第 d 批用；这一批只建列）。
-- totp_secret_enc：加密后的密钥（密钥文件在 /etc/spark/，不在库里）。
-- totp_last_step：最后用过的 30 秒时间片编号，不大于它的动态码一律拒绝。
ALTER TABLE accounts ADD COLUMN totp_secret_enc TEXT;
ALTER TABLE accounts ADD COLUMN totp_last_step  INTEGER;

-- 改昵称的记录，给「每个账号滚动 24 小时最多改 3 次」数次数用。成功的改动才记。
CREATE TABLE nickname_changes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   TEXT    NOT NULL REFERENCES accounts (id),
    at           INTEGER NOT NULL,
    old_nickname TEXT,                                -- 第一次设昵称时是 NULL
    new_nickname TEXT    NOT NULL
) STRICT;
CREATE INDEX nickname_changes_account_at ON nickname_changes (account_id, at);

-- 推荐。撤回不删行（跟 follows 一样）。first_at：这一轮推荐的时刻（撤回后再推荐会更新；改附言不动它）。
-- hidden_at：管理员下架这一条。
CREATE TABLE recommendations (
    id           TEXT    PRIMARY KEY,
    account_id   TEXT    NOT NULL REFERENCES accounts (id),
    path         TEXT    NOT NULL,                    -- 相对公共库根目录
    note         TEXT    NOT NULL DEFAULT '',
    first_at     INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    withdrawn_at INTEGER,
    hidden_at    INTEGER,
    UNIQUE (account_id, path)
) STRICT;
CREATE INDEX recommendations_path ON recommendations (path);

-- 管理员下架整个条目：这个 path 以后的推荐都不显示，也不能再推荐。
CREATE TABLE recommend_blocks (
    path       TEXT    PRIMARY KEY,
    blocked_by TEXT    NOT NULL,
    blocked_at INTEGER NOT NULL
) STRICT;

-- 广场里放进公共库的剪藏副本（第 c 批写入；这一批只建表，列表读它）。
-- 状态：draft 草稿（只有本人看得到）、active、hidden（管理员隐藏）、removed（撤到回收区）。
-- link_key：core/clips 里 link_identity(source) 的结果。active、hidden 里同一篇只能有一行；草稿可以有多行，removed 不占。
-- path 同理：只有 active、hidden 要唯一。草稿的路径可以跟别的草稿或已公开的副本相同（第 c 批发布时再定最终路径）。
-- images：草稿第一步报的图片 [{"name", "sha256", "size"}]（JSON 文字）。note：草稿里发起人的附言。
CREATE TABLE square_items (
    id           TEXT    PRIMARY KEY,
    path         TEXT    NOT NULL,                    -- 相对公共库根目录
    link_key     TEXT    NOT NULL,
    kind         TEXT    NOT NULL DEFAULT 'clip' CHECK (kind IN ('clip')),
    title        TEXT    NOT NULL,
    source       TEXT    NOT NULL DEFAULT '',         -- 原链接
    date         TEXT    NOT NULL DEFAULT '',         -- YYYY-MM-DD 或空串
    created_by   TEXT    NOT NULL REFERENCES accounts (id),
    created_at   INTEGER NOT NULL,
    published_at INTEGER,
    removed_at   INTEGER,
    status       TEXT    NOT NULL CHECK (status IN ('draft', 'active', 'hidden', 'removed')),
    images       TEXT    NOT NULL DEFAULT '[]',
    note         TEXT    NOT NULL DEFAULT ''
) STRICT;
CREATE UNIQUE INDEX square_items_link_live ON square_items (link_key) WHERE status IN ('active', 'hidden');
CREATE UNIQUE INDEX square_items_path_live ON square_items (path) WHERE status IN ('active', 'hidden');
CREATE INDEX square_items_link ON square_items (link_key);
CREATE INDEX square_items_status ON square_items (status, created_at);

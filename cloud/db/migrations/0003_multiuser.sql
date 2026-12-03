-- 0003：公共目录的管理属性、关注关系、管理请求、worker 状态、会话分种类（云端第 2 步方案 2.3 节）。
-- 时间一律是 UTC 整数秒。表都加 STRICT。只加表、加列，不改已有行。
-- 公共订阅本身仍在 public/subscriptions.json；public_catalog 由 cloud/public/catalog.reconcile() 补行，
-- 迁移不读文件。

-- 公共目录的管理属性。订阅本身在 public/subscriptions.json。
CREATE TABLE public_catalog (
    sub_id      TEXT    PRIMARY KEY,
    is_default  INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),   -- 新用户默认关注
    description TEXT    NOT NULL DEFAULT '',
    status      TEXT    NOT NULL CHECK (status IN ('active', 'removed')),
    name        TEXT    NOT NULL DEFAULT '',     -- 最后一次对账时的名字、种类：订阅拿掉以后还能显示
    kind        TEXT    NOT NULL DEFAULT '',
    added_at    INTEGER NOT NULL,
    removed_at  INTEGER
) STRICT;

-- 关注关系。取消关注不删行：留着才分得清「没表过态」和「取消过」。
-- sub_id 不加外键：订阅不在数据库里。
CREATE TABLE follows (
    account_id    TEXT    NOT NULL REFERENCES accounts (id),
    sub_id        TEXT    NOT NULL,
    source        TEXT    NOT NULL CHECK (source IN ('default', 'user')),
    followed_at   INTEGER NOT NULL,
    unfollowed_at INTEGER,
    PRIMARY KEY (account_id, sub_id)
) STRICT;
CREATE INDEX follows_sub ON follows (sub_id);

-- 管理后台交给 worker 做的事（要联网或要写 subscriptions.json 的）。
CREATE TABLE admin_requests (
    id           TEXT    PRIMARY KEY,
    action       TEXT    NOT NULL CHECK (action IN ('sub_add', 'sub_remove', 'sub_check', 'sub_auto_check')),
    payload      TEXT    NOT NULL,               -- JSON：链接、种类、名字、订阅 id。不放钥匙
    status       TEXT    NOT NULL CHECK (status IN ('pending', 'running', 'done', 'failed')),
    requested_by TEXT    NOT NULL REFERENCES accounts (id),
    requested_at INTEGER NOT NULL,
    finished_at  INTEGER,
    result       TEXT    NOT NULL DEFAULT ''     -- 给人看的结果或原因
) STRICT;
CREATE INDEX admin_requests_status ON admin_requests (status, requested_at);

-- worker 的心跳和少量运行状态（上一轮什么时候开始、什么时候结束）。
CREATE TABLE worker_state (
    key   TEXT    PRIMARY KEY,
    value TEXT    NOT NULL,
    at    INTEGER NOT NULL
) STRICT;

-- 会话分两种：接口令牌（api）、管理后台的浏览器会话（console）。互相不能代用。
-- 已有的会话都成 api。SQLite 3.50.4、3.54.1 上实测：STRICT 表上这样加列可行，表仍是 STRICT，
-- 已有行取默认值，CHECK 和 NOT NULL 对之后的写入生效。
ALTER TABLE sessions ADD COLUMN kind TEXT NOT NULL DEFAULT 'api' CHECK (kind IN ('api', 'console'));

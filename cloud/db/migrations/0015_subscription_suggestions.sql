-- v0.6 批 6a：订阅建议（docs/云端规格/v0.6-内容流转.md 第三节）。
-- 用户提「请把这个播客或信息源变成公共订阅」，管理员在后台批准或拒绝。
-- url 明文存：管理员要看。提交前已经拒掉带令牌、带账号密码的链接（cloud/public/linkrules.py）。
-- identity 是规整后链接的 sha256，只用来判重。
-- probe_*：worker 联网探过这个链接没有。探过且通过，后台的「批准」才能点（管理后台进程不联网）。
-- 批准后是否已上线，看 admin_requests 里那条 sub_add，不在这张表里。

CREATE TABLE subscription_suggestions (
    id            TEXT    PRIMARY KEY,
    account_id    TEXT    NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    kind          TEXT    NOT NULL CHECK (kind IN ('podcast', 'track')),
    url           TEXT    NOT NULL,
    identity      TEXT    NOT NULL,
    title         TEXT    NOT NULL,
    reason        TEXT    NOT NULL DEFAULT '',
    from_feed_id  TEXT,
    status        TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected', 'withdrawn')),
    decided_by    TEXT    REFERENCES accounts (id),
    decided_at    INTEGER,
    decision_note TEXT    NOT NULL DEFAULT '',
    probe_status  TEXT    NOT NULL DEFAULT 'pending' CHECK (probe_status IN ('pending', 'ok', 'failed')),
    probe_detail  TEXT    NOT NULL DEFAULT '',
    probe_at      INTEGER,
    request_id    TEXT,
    created_at    INTEGER NOT NULL
) STRICT;

-- 同一个人对同一个源，同时只能有一条等着处理的
CREATE UNIQUE INDEX subscription_suggestions_open ON subscription_suggestions (account_id, identity)
    WHERE status = 'pending';
CREATE INDEX subscription_suggestions_status ON subscription_suggestions (status, created_at);
CREATE INDEX subscription_suggestions_account ON subscription_suggestions (account_id, created_at DESC);

-- v0.6 批 6d：YouTube 补取（docs/云端规格/v0.6-内容流转.md 第六节）。
-- 服务器被 YouTube 拦下的条目记成补取任务；管理员授权过的账号（fetch_grants）用自己的网络取回字幕，传回服务器。
-- 第一版只收字幕（want 的 audio 留着，服务器还不做转写，接口一律拒收音频）。
-- leased_by 一直保留，任务做完也不清：后台要看每份结果是谁交的。账号被删时它只是一段文字，不做外键。
-- status：open 等人领；leased 租出去了（lease_until 到期没结果就回 open，attempts 加 1）；
--   done 收到并通过检查；failed 试满 3 次；cancelled 订阅或条目已不在。

CREATE TABLE fetch_tasks (
    id          TEXT    PRIMARY KEY,
    job_id      TEXT    NOT NULL DEFAULT '',
    sub_id      TEXT    NOT NULL,
    item_id     TEXT    NOT NULL,
    video_id    TEXT    NOT NULL CHECK (length(video_id) = 11),
    want        TEXT    NOT NULL DEFAULT 'subtitle' CHECK (want IN ('subtitle', 'audio')),
    status      TEXT    NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'leased', 'done', 'failed', 'cancelled')),
    leased_by   TEXT,
    leased_at   INTEGER,
    lease_until INTEGER,
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    done_at     INTEGER,
    error       TEXT    NOT NULL DEFAULT '',
    UNIQUE (sub_id, item_id)
) STRICT;
CREATE INDEX fetch_tasks_status ON fetch_tasks (status, created_at);
CREATE INDEX fetch_tasks_lessee ON fetch_tasks (leased_by, leased_at);

-- 谁能领补取任务。领任务的人能往公共库喂文件，所以要管理员逐个授权。
CREATE TABLE fetch_grants (
    account_id TEXT    PRIMARY KEY REFERENCES accounts (id) ON DELETE CASCADE,
    granted_by TEXT    NOT NULL,
    granted_at INTEGER NOT NULL
) STRICT;

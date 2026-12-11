ALTER TABLE private_report_jobs RENAME TO old_private_report_jobs;

CREATE TABLE private_report_jobs (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('insight', 'review', 'meeting', 'transcribe')),
    title TEXT NOT NULL,
    sources TEXT NOT NULL,
    credential BLOB,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed')),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    path TEXT,
    error TEXT,
    CHECK ((status IN ('queued', 'running')) = (credential IS NOT NULL))
) STRICT;

INSERT INTO private_report_jobs SELECT * FROM old_private_report_jobs;
DROP TABLE old_private_report_jobs;

CREATE INDEX private_report_owner_idx ON private_report_jobs(account_id, created_at DESC, id DESC);
CREATE INDEX private_report_queue_idx ON private_report_jobs(status, created_at, id);

CREATE TABLE private_feeds (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('podcast', 'track')),
    host TEXT NOT NULL,
    identity BLOB NOT NULL,
    config BLOB NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at INTEGER NOT NULL,
    next_at INTEGER NOT NULL,
    checked_at INTEGER,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    detail TEXT,
    UNIQUE (account_id, kind, identity)
) STRICT;
CREATE INDEX private_feeds_due_idx ON private_feeds(enabled, status, next_at, id);

CREATE TABLE private_feed_items (
    feed_id TEXT NOT NULL REFERENCES private_feeds(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    path TEXT NOT NULL,
    saved INTEGER NOT NULL DEFAULT 0 CHECK (saved IN (0, 1)),
    PRIMARY KEY (feed_id, item_id)
) STRICT;

CREATE TABLE private_report_jobs (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('insight', 'review')),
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

CREATE INDEX private_report_owner_idx ON private_report_jobs(account_id, created_at DESC, id DESC);
CREATE INDEX private_report_queue_idx ON private_report_jobs(status, created_at, id);

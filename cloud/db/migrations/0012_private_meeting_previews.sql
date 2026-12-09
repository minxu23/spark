CREATE TABLE private_meeting_previews (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed')),
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    payload BLOB
) STRICT;

CREATE UNIQUE INDEX private_meeting_preview_active_idx ON private_meeting_previews(account_id)
    WHERE status IN ('queued', 'running');
CREATE INDEX private_meeting_preview_queue_idx ON private_meeting_previews(status, created_at);

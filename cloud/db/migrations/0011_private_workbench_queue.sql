CREATE TABLE private_transcription_pauses (
    account_id TEXT PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE
) STRICT;

ALTER TABLE private_report_jobs ADD COLUMN dedup_key TEXT;
CREATE UNIQUE INDEX private_report_dedup_idx ON private_report_jobs(account_id, dedup_key)
    WHERE dedup_key IS NOT NULL;
ALTER TABLE private_feed_items ADD COLUMN title TEXT NOT NULL DEFAULT '';
ALTER TABLE private_feed_items ADD COLUMN published TEXT NOT NULL DEFAULT '';

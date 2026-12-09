ALTER TABLE private_feeds ADD COLUMN run_mode TEXT NOT NULL DEFAULT 'auto'
    CHECK (run_mode IN ('auto', 'manual', 'once'));

CREATE TABLE private_feed_candidates (
    feed_id TEXT NOT NULL REFERENCES private_feeds(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    title TEXT NOT NULL,
    published TEXT NOT NULL DEFAULT '',
    payload BLOB NOT NULL,
    requested INTEGER NOT NULL DEFAULT 0 CHECK (requested IN (0, 1)),
    PRIMARY KEY (feed_id, item_id)
) STRICT;
CREATE INDEX private_feed_candidates_requested ON private_feed_candidates(feed_id, requested, published DESC);

ALTER TABLE private_transcription_pauses ADD COLUMN stopped INTEGER NOT NULL DEFAULT 0 CHECK (stopped IN (0, 1));

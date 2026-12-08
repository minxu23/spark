CREATE TABLE reading_flags (
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    scope TEXT NOT NULL CHECK (scope IN ('public', 'private')),
    path TEXT NOT NULL,
    flag TEXT NOT NULL CHECK (flag IN ('starred', 'later')),
    title TEXT NOT NULL,
    added_at INTEGER NOT NULL,
    PRIMARY KEY (account_id, flag, scope, path)
) STRICT;

CREATE INDEX reading_flags_list_idx ON reading_flags(account_id, flag, added_at DESC, scope, path);

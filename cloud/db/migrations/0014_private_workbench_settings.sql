CREATE TABLE private_workbench_settings (
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK (provider IN ('openrouter', 'openai')),
    credential BLOB,
    model TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, provider)
) STRICT;

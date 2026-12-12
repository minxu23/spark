-- v0.6 批 6c：合并询问（docs/云端规格/v0.6-内容流转.md 第五节）。
-- 订阅建议批准并上线后，别的用户私订了同一个源的，先问他：同意就停用私人订阅、改关注公共订阅。不复制任何文件。
-- status：asked 等他回答；accepted 同意了；declined 保持私人；expired 30 天没回答，按不同意处理。
-- applied_at：同意后「停用私人订阅 + 关注公共订阅」做完的时刻；空 = 还没做完，worker 会接着做。
-- detail：没做成的原因（公共订阅已被拿掉等），给人看。

CREATE TABLE merge_offers (
    id          TEXT    PRIMARY KEY,
    account_id  TEXT    NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    feed_id     TEXT    NOT NULL,
    sub_id      TEXT    NOT NULL,
    title       TEXT    NOT NULL,
    status      TEXT    NOT NULL CHECK (status IN ('asked', 'accepted', 'declined', 'expired')),
    detail      TEXT    NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    answered_at INTEGER,
    applied_at  INTEGER,
    UNIQUE (feed_id, sub_id)
) STRICT;
CREATE INDEX merge_offers_account ON merge_offers (account_id, status);
CREATE INDEX merge_offers_open ON merge_offers (status, expires_at);

-- 这条建议批准的订阅，扫过私人订阅没有（1 = 扫过，不再扫）。
ALTER TABLE subscription_suggestions ADD COLUMN offers_scanned INTEGER NOT NULL DEFAULT 0 CHECK (offers_scanned IN (0, 1));

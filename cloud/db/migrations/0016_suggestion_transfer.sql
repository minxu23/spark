-- v0.6 批 6b：批准后转公共（docs/云端规格/v0.6-内容流转.md 第四节，12-11 改为「不复制」）。
-- 转公共只做一件事：提建议者的私人订阅停用，保留 30 天，之后清掉里面的钥匙。私有文件、星标一个字节不动。
-- transfer_status：none = 不需要（建议没带 from_feed_id，或还没批准）；pending = 等公共订阅上线；
--   done = 私人订阅已停用；failed = 公共订阅没加成，私人订阅照旧；purged = 30 天到了，钥匙已清掉。
-- transfer_at：转完的时间（done 起算 30 天）。

ALTER TABLE subscription_suggestions ADD COLUMN transfer_status TEXT NOT NULL DEFAULT 'none'
    CHECK (transfer_status IN ('none', 'pending', 'done', 'failed', 'purged'));
ALTER TABLE subscription_suggestions ADD COLUMN transfer_detail TEXT NOT NULL DEFAULT '';
ALTER TABLE subscription_suggestions ADD COLUMN transfer_at INTEGER;

CREATE INDEX subscription_suggestions_transfer ON subscription_suggestions (transfer_status)
    WHERE transfer_status IN ('pending', 'done');

-- 0021：账号注销（v0.7 批 7c，docs/云端规格/v0.7-社交与数据主权.md 第五节）。
-- closing_at：申请注销的时间，空表示没申请。closing_by：发起人的账号 id（本人是自己，管理员是管理员的 id）。
-- purging_at：worker 开始清除的时间，有值后不能取消。closed_at：清除完成的时间，有值表示这个账号是墓碑。
-- status 的 CHECK 不动：墓碑账号 status = 'disabled'。
ALTER TABLE accounts ADD COLUMN closing_at INTEGER;
ALTER TABLE accounts ADD COLUMN closing_by TEXT;
ALTER TABLE accounts ADD COLUMN purging_at INTEGER;
ALTER TABLE accounts ADD COLUMN closed_at INTEGER;

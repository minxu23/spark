-- 0018：公共文章上的划线、批注、读后感（v0.7 批 7a，docs/云端规格/v0.7-社交与数据主权.md）。
-- 时间一律是 UTC 整数秒。新表 STRICT。只往前，不回退；编号合入时核对。
--
-- 公共文章只读，直连用户的笔记存在这里，按账号分。
-- kind：highlight 划线（只进「N 人划过」，不能公开）、note 批注（选中的原文加一段话）、reflection 读后感（不挂原文）。
-- quote、before、start、end：选中的原文、前面最多 40 个字、在文章「骨架文本」里的位置（cloud/public/skeleton.py）。读后感都是空。
-- doc_sha：写入时文章的 blob sha。文章更新后读取时按 quote 加 before 重新定位，不回写。
-- visibility：划线只能是 private。note、reflection 可以 public（署名，只有登录的同事看得到）。
CREATE TABLE public_notes (
    id           TEXT    PRIMARY KEY,
    account_id   TEXT    NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    path         TEXT    NOT NULL,                              -- 相对公共库根目录
    kind         TEXT    NOT NULL CHECK (kind IN ('highlight', 'note', 'reflection')),
    quote        TEXT    NOT NULL DEFAULT '',
    before       TEXT    NOT NULL DEFAULT '',
    start        INTEGER,
    "end"        INTEGER,
    doc_sha      TEXT    NOT NULL DEFAULT '',
    text         TEXT    NOT NULL DEFAULT '',
    visibility   TEXT    NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'public')),
    created_at   INTEGER NOT NULL,
    updated_at   INTEGER NOT NULL,
    published_at INTEGER,
    CHECK (kind <> 'highlight' OR visibility = 'private'),
    CHECK ((kind = 'reflection') = (start IS NULL))
) STRICT;

CREATE INDEX public_notes_path ON public_notes (path, kind);
CREATE INDEX public_notes_account ON public_notes (account_id, updated_at DESC);
-- 同一账号同一篇同一段只留一条划线；读后感每人每篇一条。
CREATE UNIQUE INDEX public_notes_highlight_once ON public_notes (account_id, path, start, "end") WHERE kind = 'highlight';
CREATE UNIQUE INDEX public_notes_reflection_once ON public_notes (account_id, path) WHERE kind = 'reflection';

-- 计入「N 人划过」。默认计入；关掉以后他的划线不进别人的人数，但仍存着。
ALTER TABLE accounts ADD COLUMN count_highlights INTEGER NOT NULL DEFAULT 1 CHECK (count_highlights IN (0, 1));

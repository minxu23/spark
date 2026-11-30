import Foundation

/// 信息文章在处理记录（<订阅>/.manifest.json 拆出来的字典）里的那一行：手机上删掉、放回原处、电脑没删成时恢复。
/// 行的样子同电脑 core/feed_ledger：删掉的写成 ok: false、no_content: true、deleted: true，relative_path 挪到 deleted_path；
/// 放回时挪回来（换了名字放回的写新名字，同电脑 remote_tasks._revive_feed_row）。不按时钟做任何事，不写 updated_at。
/// 只依赖 Foundation：tests/test_feed_rows_ios.py 用 swiftc 单独编出来，和电脑 feed_ledger 的结果对照
enum FeedRows {
    static let deletedNote = "删掉了（移进了废纸篓），不再列进新内容"   // 同电脑 feed_ledger.DELETED_NOTE

    /// relative_path 是 name 的那一行标成删掉了。返回（新的处理记录, 条目 id, 改之前的那一行）；没有这一行是 nil
    static func markDeleted(_ m: [String: Any], name: String) -> (manifest: [String: Any], id: String, before: [String: Any])? {
        guard var rows = m["entries"] as? [String: Any],
              let (id, raw) = rows.sorted(by: { $0.key < $1.key }).first(where: { ($0.value as? [String: Any])?["relative_path"] as? String == name }),
              var row = raw as? [String: Any] else { return nil }
        let before = row
        row["ok"] = false; row["no_content"] = true; row["deleted"] = true
        row["deleted_path"] = name; row["relative_path"] = NSNull(); row["error"] = deletedNote
        rows[id] = row
        var out = m
        out["entries"] = rows
        return (out, id, before)
    }

    /// 标着删掉了、deleted_path 是 old 的那一行恢复成 ok，relative_path 写成 new（原名放回时就是 old）。没有这样的行是 nil
    static func revive(_ m: [String: Any], old: String, new: String) -> (manifest: [String: Any], id: String, row: [String: Any])? {
        guard var rows = m["entries"] as? [String: Any],
              let (id, raw) = rows.sorted(by: { $0.key < $1.key }).first(where: {
                  let r = $0.value as? [String: Any]
                  return r?["deleted_path"] as? String == old && r?["deleted"] as? Bool == true
              }),
              var row = raw as? [String: Any] else { return nil }
        for k in ["no_content", "deleted", "deleted_path"] { row[k] = nil }
        row["ok"] = true; row["error"] = NSNull(); row["relative_path"] = new
        rows[id] = row
        var out = m
        out["entries"] = rows
        return (out, id, row)
    }

    /// 电脑没删成：手机上标成删掉的那一行（id）换回删之前存下的那一行（before）。
    /// 只在那一行现在还是手机标的样子（deleted、deleted_path 是 before 里的 relative_path）时换；不是（同步来了电脑的新一份）是 nil
    static func putBack(_ m: [String: Any], id: String, before: [String: Any]) -> [String: Any]? {
        guard var rows = m["entries"] as? [String: Any], let now = rows[id] as? [String: Any],
              now["deleted"] as? Bool == true, let name = before["relative_path"] as? String,
              now["deleted_path"] as? String == name else { return nil }
        rows[id] = before
        var out = m
        out["entries"] = rows
        return out
    }
}

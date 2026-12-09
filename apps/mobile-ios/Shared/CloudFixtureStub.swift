#if DEBUG
import Foundation

/// 样例库模式的云端替身：不联网，按路径返回写死的内容（形状同 docs/cloud-api.md，字段同 tests/test_cloud_client_ios.py 里录的真实返回体）。
/// 只在 DEBUG 构建编进去；真机和 Release 里没有这个类型
enum CloudFixtureStub {
    static let png = Data(base64Encoded: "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")!

    private static func json(_ status: Int, _ text: String, _ headers: [String: String] = [:]) -> CloudResponse {
        CloudResponse(status: status, body: Data(text.utf8), headers: headers.merging(["content-type": "application/json"]) { a, _ in a })
    }

    private static func error(_ status: Int, _ code: String, _ message: String) -> CloudResponse {
        json(status, "{\"error\": {\"code\": \"\(code)\", \"message\": \"\(message)\"}}")
    }

    private static let latestPage1 = """
    {"items": [
      {"sub_id": "p1", "sub_name": "示例播客", "kind": "episode", "title": "第三期：把笔记变成习惯", "date": "2026-12-03", "path": "Spark/播客/示例播客/notes/20261203 第三期.md", "scope": "public", "episode_files": {"note": "Spark/播客/示例播客/notes/20261203 第三期.md", "speech": "Spark/播客/示例播客/speech/20261203_第三期.md", "transcript": "Spark/播客/示例播客/transcripts/20261203_第三期.md"}},
      {"sub_id": "t1", "sub_name": "示例周刊", "kind": "article", "title": "一份给长期阅读者的清单", "date": "2026-12-02", "path": "Spark/信息/示例周刊/20261202_清单.md", "scope": "public"},
      {"sub_id": "p1", "sub_name": "示例播客", "kind": "episode", "title": "第二期：没有日期的一期", "date": "", "path": "Spark/播客/示例播客/speech/002_第二期.md", "scope": "public"}
    ], "next_before": "stub-page-2"}
    """
    private static let latestPage2 = """
    {"items": [
      {"sub_id": "p1", "sub_name": "示例播客", "kind": "episode", "title": "第一期：开场", "date": "2026-11-20", "path": "Spark/播客/示例播客/speech/001_第一期.md", "scope": "public"}
    ], "next_before": null}
    """
    private static func catalog(_ follows: Set<String>) -> String {
        func item(_ id: String, _ name: String, _ kind: String, _ desc: String, removed: Bool = false) -> String {
            let d = desc.isEmpty ? "" : ", \"description\": \"\(desc)\""
            return "{\"id\": \"\(id)\", \"kind\": \"\(kind)\", \"name\": \"\(name)\"\(d), \"is_default\": false, \"following\": \(follows.contains(id)), \"removed\": \(removed)}"
        }
        return "{\"subscriptions\": [" + [item("p1", "示例播客", "podcast", "每周一期，聊读书和笔记"), item("t1", "示例周刊", "track", "一周值得读的文章"),
                                          item("t2", "示例科技简报", "track", ""), item("old", "已停更的节目", "podcast", "", removed: true)].joined(separator: ", ")
            + "], \"count\": 4}"
    }
    nonisolated(unsafe) private static var follows: Set<String> = ["p1", "old"]

    static func respond(_ spec: CloudRequestSpec) throws -> CloudResponse {
        let comps = URLComponents(url: spec.url, resolvingAgainstBaseURL: false)
        let path = (comps?.path ?? "").replacingOccurrences(of: CloudRequest.apiPrefix, with: "")
        let q = Dictionary((comps?.queryItems ?? []).map { ($0.name, $0.value ?? "") }, uniquingKeysWith: { a, _ in a })
        let authed = spec.headers["Authorization"]?.hasPrefix("Bearer ") == true
        let body = spec.body.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
        let account = "{\"id\": 7, \"email\": \"\(body["email"] as? String ?? "reader@example.com")\", \"role\": \"user\"}"
        let exp = Int(Date().timeIntervalSince1970) + 90 * 86400
        switch (spec.method, path) {
        case ("POST", "/auth/login"):
            if (body["password"] as? String) == "wrong-password" { return error(401, "login_failed", "邮箱或密码不对") }
            return json(200, "{\"token\": \"fixture-token\", \"expires_at\": \(exp), \"account\": \(account)}")
        case ("POST", "/auth/register"):
            if (body["invite_code"] as? String) == "bad" { return error(400, "invite_invalid", "邀请码无效") }
            return json(201, "{\"token\": \"fixture-token\", \"expires_at\": \(exp), \"account\": \(account)}")
        default: break
        }
        guard authed else { return error(401, "unauthorized", "未登录") }
        switch (spec.method, path) {
        case ("POST", "/auth/logout"): return json(200, "{\"ok\": true}")
        case ("GET", "/catalog"): return json(200, catalog(follows))
        case ("GET", "/latest"): return json(200, q["before"] == "stub-page-2" ? latestPage2 : latestPage1)
        case ("PUT", _) where path.hasPrefix("/follows/"):
            let id = String(path.dropFirst(9)).removingPercentEncoding ?? ""
            if id == "t2" { return error(503, "subscriptions_unavailable", "订阅列表暂时读不出来") }   // 看「开关拨回去」的样子
            follows.insert(id)
            return json(200, "{\"sub_id\": \"\(id)\", \"following\": true}")
        case ("DELETE", _) where path.hasPrefix("/follows/"):
            let id = String(path.dropFirst(9)).removingPercentEncoding ?? ""
            follows.remove(id)
            return json(200, "{\"sub_id\": \"\(id)\", \"following\": false}")
        case ("GET", "/private/tree"):
            let names = ["Spark/笔记/随手记.md", "Spark/笔记/读书/第一章.md", "Spark/论文/示例论文笔记.md", "Spark/论文/示例论文.pdf", "Spark/剪藏/截图.png"]
            let files = names.map { "{\"path\": \"\($0)\", \"sha\": \"0000000000000000000000000000000000000000\", \"size\": 120, \"mtime_ms\": 1796000000000}" }
            return json(200, "{\"version\": 1, \"files\": [" + files.joined(separator: ", ") + "]}")
        case ("GET", "/private/file"):
            let p = q["path"] ?? ""
            guard p.hasSuffix(".md") else { return error(404, "not_found", "没有这个文件") }
            let text = "# 我的样例笔记\n\n这是私有区的样例文件，只读。\n\n- 路径：\(p)\n- 在这里不能改、不能删\n"
            return CloudResponse(status: 200, body: Data(text.utf8), headers: ["content-type": "text/markdown"])
        case ("GET", "/private/usage"):
            return json(200, """
            {"used_bytes": 5242880, "vault_bytes": 4194304, "trash_bytes": 1048576, "quota_bytes": 2147483648, "file_max_bytes": 8388608,
             "entries": 12, "max_entries": 50000,
             "upload_types": {".md": 8388608, ".png": 20971520, ".jpg": 20971520, ".jpeg": 20971520, ".gif": 20971520, ".webp": 20971520, ".pdf": 52428800},
             "trash": {"retention_days": 30}}
            """)
        case ("GET", "/private/trash"):
            let now = Int(Date().timeIntervalSince1970)
            return json(200, """
            {"items": [
              {"id": "20261206-101530-0123456789abcdef", "path": "Spark/笔记/旧的随手记.md", "name": "旧的随手记.md", "size": 1234, "deleted_at": \(now - 86400), "expires_at": \(now + 29 * 86400), "restorable": true},
              {"id": "20261201-080000-fedcba9876543210", "path": null, "name": "找不到原位置.pdf", "size": 204800, "deleted_at": \(now - 6 * 86400), "expires_at": \(now + 24 * 86400), "restorable": false}
            ], "count": 2, "retention_days": 30}
            """)
        // 写、恢复、彻底删除：样例库模式不改东西，也不假装成功
        case ("PUT", "/private/file"), ("DELETE", "/private/file"): throw CloudError.offlineFixture
        case ("POST", _) where path.hasPrefix("/private/trash/"): throw CloudError.offlineFixture
        case ("DELETE", _) where path.hasPrefix("/private/trash/"): throw CloudError.offlineFixture
        case ("GET", "/public/file"):
            let p = q["path"] ?? ""
            if p.hasSuffix(".png") { return CloudResponse(status: 200, body: png, headers: ["content-type": "image/png"]) }
            // 第三期：小结、整理稿、文字记录三份，阅读页上能切换
            if p.hasSuffix("第三期.md") {
                let text = p.contains("/notes/")
                    ? "## 一句话\n\n这是第三期的小结。\n\n---\n[整理稿](<../speech/20261203_第三期.md>) · [完整文字记录](<../transcripts/20261203_第三期.md>) · [原链接](https://example.com/ep3)\n"
                    : p.contains("/speech/") ? "这是第三期的整理稿。\n\n主持人：今天聊把笔记变成习惯。\n" : "这是第三期的文字记录。\n\n[00:00] 大家好。\n"
                return CloudResponse(status: 200, body: Data(text.utf8), headers: ["content-type": "text/markdown"])
            }
            if p.hasSuffix(".md") {
                let text = "# 一份给长期阅读者的清单\n\n这是云端样例文章，只读：没有划线和批注。\n\n![示例图](attachments/x.png)\n\n- 先读标题，再读小结\n- 想留下的，存进自己的笔记库\n\n![外链图不取](https://example.com/a.png)\n"
                return CloudResponse(status: 200, body: Data(text.utf8), headers: ["content-type": "text/markdown"])
            }
            return error(404, "not_found", "没有这个文件")
        default: return error(404, "not_found", "没有这个接口")
        }
    }
}
#endif

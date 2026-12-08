import Foundation

/// 「我的」栏的读：私有区的清单和文件。只有两个 GET（/private/tree、/private/file），
/// 不取图，不缓存（不进 CloudCache，不落盘）。令牌只由 CloudSession.authed 带上。
/// 上传（只新建）、移到回收区和回收区在共用的 CloudMine（CloudClient.swift），不在这里。
@MainActor
enum CloudPrivate {
    /// 清单里的文件路径（上传表单要用它列出已有的子文件夹）
    static func paths() async throws -> [String] {
        let r = try await CloudSession.shared.authed { ep, t in try CloudRequest.make(ep, method: "GET", path: "/private/tree", token: t) }
        CloudMine.shared.rememberTree(r.body)   // 每个文件的 sha：移到回收区时要带
        return CloudLogic.TreeNode.paths(r.body)
    }

    static func file(_ path: String) async throws -> String {
        guard CloudPath.valid(path) else { throw CloudError.api(status: 400, code: "bad_path", message: "", retryAfter: nil) }
        let r = try await CloudSession.shared.authed { ep, t in
            try CloudRequest.make(ep, method: "GET", path: "/private/file", query: [("path", path)], token: t, accept: "text/markdown, */*")
        }
        return String(decoding: r.body, as: UTF8.self)
    }
}

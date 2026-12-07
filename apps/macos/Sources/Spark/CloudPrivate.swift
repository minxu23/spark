import Foundation

/// 「我的」栏的联网：私有区的清单和文件。只有两个 GET（/private/tree、/private/file），
/// 不写、不删、不传，不取图，不缓存（不进 CloudCache，不落盘）。令牌只由 CloudSession.authed 带上。
@MainActor
enum CloudPrivate {
    static func tree() async throws -> [CloudLogic.TreeNode] {
        let r = try await CloudSession.shared.authed { ep, t in try CloudRequest.make(ep, method: "GET", path: "/private/tree", token: t) }
        return CloudLogic.TreeNode.build(CloudLogic.TreeNode.paths(r.body))
    }

    static func file(_ path: String) async throws -> String {
        guard CloudPath.valid(path) else { throw CloudError.api(status: 400, code: "bad_path", message: "", retryAfter: nil) }
        let r = try await CloudSession.shared.authed { ep, t in
            try CloudRequest.make(ep, method: "GET", path: "/private/file", query: [("path", path)], token: t, accept: "text/markdown, */*")
        }
        return String(decoding: r.body, as: UTF8.self)
    }
}

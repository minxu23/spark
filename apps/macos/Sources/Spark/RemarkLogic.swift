import Foundation

/// 备注的纯逻辑：哪些路径能写、写什么算有改动、服务返回怎么认。不依赖 SwiftUI，供单元测试直接编译。
/// 接口见 docs/规格-备注与智能助手.md §4.0、§4.1：GET/POST /read/api/remark，GET/POST /read/api/remark/source。
enum RemarkLogic {
    /// 备注最长 2000 字（同服务端 core/remarks）；超长服务端拒绝，不截断
    static let maxLength = 2000

    static let conflictMessage = "这篇的备注在别处改过了，刷新后再写"
    static let offlineMessage = "连不上 Spark 服务"

    // MARK: 哪些路径能写

    /// 能写备注的路径（相对 Spark/）：文章（剪藏、论文、信息文章），以及播客、会议里的单集和演讲。
    /// 复盘、保险箱、散文档不能写。服务端是最后的裁判（不支持的路径返回 400），这里只决定要不要显示入口。
    static func canRemark(path: String) -> Bool {
        let rel = path.hasPrefix("Spark/") ? String(path.dropFirst("Spark/".count)) : path
        guard rel.hasSuffix(".md") else { return false }
        let parts = rel.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        if parts.contains(where: { $0.isEmpty || $0.hasPrefix(".") }) { return false }
        // 保险箱：Unicode 的组合写法不同也要认（同 core/layout.is_vault_rel）
        if let top = parts.first, top.precomposedStringWithCanonicalMapping == "保险箱" { return false }
        if MacPathRules.isReview(rel) { return false }
        if MacPathRules.isArticle(rel) { return true }
        // 单集、演讲：播客/<节目>/…、会议/<会议>/… 下 notes/、speech/、transcripts/ 里的 .md（总览页不算）
        guard let top = parts.first, top == "播客" || top == "会议", parts.count >= 4 else { return false }
        return parts[2..<(parts.count - 1)].contains { ["notes", "speech", "transcripts"].contains($0) }
    }

    // MARK: 文字

    /// 跟服务端同一套：去首尾空白，换行换成空格
    static func normalize(_ text: String) -> String {
        text.replacingOccurrences(of: "\r\n", with: " ")
            .replacingOccurrences(of: "\n", with: " ")
            .replacingOccurrences(of: "\r", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    static func length(_ text: String) -> Int { normalize(text).unicodeScalars.count }

    static func isTooLong(_ text: String) -> Bool { length(text) > maxLength }

    /// 「保存」能不能点：有改动、没超长
    static func canSave(text: String, base: String) -> Bool {
        normalize(text) != normalize(base) && !isTooLong(text)
    }

    /// 「清除备注」能不能点：原来有备注
    static func canClear(base: String) -> Bool { !normalize(base).isEmpty }

    /// 字数提示；超长时写明超了多少
    static func counter(_ text: String) -> String {
        let n = length(text)
        return n > maxLength ? "超出 \(n - maxLength) 字" : "\(n) / \(maxLength)"
    }

    // MARK: 服务返回

    /// GET 的结果
    enum Loaded: Equatable {
        case note(String)
        case failed(String)
    }

    /// POST 的结果
    enum Outcome: Equatable {
        /// 写好了；note 是服务端存下的值（清除时是空串）
        case saved(note: String)
        /// 别处改过了；cur 是服务端现在的备注
        case conflict(cur: String)
        case failed(String)
    }

    private static func object(_ data: Data) -> [String: Any]? {
        (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    static func loaded(status: Int, data: Data) -> Loaded {
        let body = object(data)
        guard status == 200 else {
            switch status {
            case 404: return .failed(body?["error"] as? String ?? "没找到这一篇")
            case 400: return .failed(body?["error"] as? String ?? "这一篇不能写备注")
            default: return .failed(body?["error"] as? String ?? "没读到备注")
            }
        }
        guard let body else { return .failed("没读到备注") }
        return .note((body["note"] as? String) ?? "")
    }

    static func outcome(status: Int, data: Data, sent: String) -> Outcome {
        let body = object(data)
        switch status {
        case 200:
            return .saved(note: (body?["note"] as? String) ?? normalize(sent))
        case 409:
            return .conflict(cur: (body?["cur"] as? String) ?? "")
        case 400:
            return .failed(body?["error"] as? String ?? "电脑没接受这条备注")
        case 404:
            return .failed(body?["error"] as? String ?? "没找到这一篇")
        case 503:
            return .failed(body?["error"] as? String ?? "电脑暂时没法保存，稍后再试")
        default:
            return .failed(body?["error"] as? String ?? "备注没存成")
        }
    }

    // MARK: 文案

    /// 冲突时面板里的说明：写明服务端现在的值，输入的文字保留
    static func conflictText(cur: String) -> String {
        cur.isEmpty
            ? conflictMessage + "。电脑上现在没有备注。你写的还在，再点「保存」会用你的版本。"
            : conflictMessage + "。电脑上现在是：" + cur + "。你写的还在，再点「保存」会覆盖它。"
    }

    /// 入口的名字：有备注叫「改备注」，没有叫「写备注」
    static func buttonTitle(hasNote: Bool) -> String { hasNote ? "改备注" : "写备注" }

    /// 列表行的标记说明（VoiceOver）
    static let markLabel = "有备注"
}

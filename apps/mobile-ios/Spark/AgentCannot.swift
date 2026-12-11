import Foundation

/// 「做不到的事」清单（规格 §6.7）的手机本地版：智能助手回「这个我做不了」，或给了不认识的动作时，把用户那句话记下来。
/// 格式、去重、上限同电脑 core/agent_cannot.py：{"version":1,"items":[{id, at, ask, why, alt, count}]}。
/// 只记用户的话和一句原因，不记文章内容；只存在这台手机上，不上传（设置页「智能体」里看和清）。
/// 只用 Foundation，tests/test_agent_ops_ios.py 用 swiftc 单独编出来跑。读写文件在 AgentOpCards.swift 的 AgentCannotStore。
struct AgentCannotItem: Codable, Equatable, Identifiable {
    var id: String
    var at: Double
    var ask: String
    var why: String
    var alt: String
    var count: Int
}

enum AgentCannot {
    static let askMax = 300, whyMax = 120, altMax = 120
    static let itemsMax = 200
    static let keyChars = 60
    /// 模型拒绝时第一句的开头（提示词里规定的，同电脑 CANNOT_LEAD）
    static let lead = "这个我做不了"

    private static func clip(_ s: String, _ n: Int) -> String {
        let one = s.split(whereSeparator: { $0.isWhitespace || $0.isNewline }).joined(separator: " ")
        return String(String.UnicodeScalarView(one.unicodeScalars.prefix(n)))
    }

    private static func key(_ ask: String) -> String {
        let t = String(ask.unicodeScalars.filter { !$0.properties.isWhitespace })
        return String(String.UnicodeScalarView(t.unicodeScalars.prefix(keyChars)))
    }

    /// 文件内容 → 条目（旧的在前）。坏文件、版本不认识：当空（调用方挪边，不覆盖）
    static func parse(_ data: Data?) -> [AgentCannotItem] {
        guard let data, let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let raw = obj["items"] as? [Any] else { return [] }
        return raw.compactMap { any in
            guard let d = any as? [String: Any], let id = d["id"] as? String else { return nil }
            return AgentCannotItem(id: id, at: (d["at"] as? NSNumber)?.doubleValue ?? 0, ask: d["ask"] as? String ?? "",
                                   why: d["why"] as? String ?? "", alt: d["alt"] as? String ?? "",
                                   count: max(1, (d["count"] as? NSNumber)?.intValue ?? 1))
        }
    }

    static func encode(_ items: [AgentCannotItem]) -> Data {
        let rows: [[String: Any]] = items.map { ["id": $0.id, "at": $0.at, "ask": $0.ask, "why": $0.why, "alt": $0.alt, "count": $0.count] }
        return (try? JSONSerialization.data(withJSONObject: ["version": 1, "items": rows], options: [.sortedKeys])) ?? Data("{}".utf8)
    }

    /// 记一条。ask 空的不记。同样的话（去掉空白、前 60 字一样）再记一次：次数加一
    static func record(_ items: [AgentCannotItem], ask rawAsk: String, why rawWhy: String = "", alt rawAlt: String = "",
                       now: Double = Date().timeIntervalSince1970) -> [AgentCannotItem] {
        let ask = clip(rawAsk, askMax)
        guard !ask.isEmpty else { return items }
        let why = clip(rawWhy, whyMax), alt = clip(rawAlt, altMax)
        var out = items
        if let i = out.firstIndex(where: { key($0.ask) == key(ask) }) {
            out[i].count += 1
            out[i].at = now
            if !why.isEmpty { out[i].why = why }
            if !alt.isEmpty { out[i].alt = alt }
        } else {
            let id = String(UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "").prefix(12))
            out.append(AgentCannotItem(id: id, at: now, ask: ask, why: why, alt: alt, count: 1))
        }
        return Array(out.suffix(itemsMax))
    }

    static func remove(_ items: [AgentCannotItem], id: String) -> [AgentCannotItem] { items.filter { $0.id != id } }

    /// 模型自己说做不了：回复第一句是「这个我做不了。」，第二句缺什么，第三句替代办法。不是拒绝返回 nil
    static func refusal(reply: String) -> (why: String, alt: String)? {
        let text = reply.trimmingCharacters(in: .whitespacesAndNewlines)
        guard text.hasPrefix(lead) else { return nil }
        var parts: [String] = [], cur = ""
        for ch in text.replacingOccurrences(of: "\n", with: "") {
            cur.append(ch)
            if "。！？".contains(ch) { parts.append(cur); cur = "" }
        }
        if !cur.trimmingCharacters(in: .whitespaces).isEmpty { parts.append(cur) }
        return (parts.count > 1 ? parts[1] : "", parts.count > 2 ? parts[2] : "")
    }
}

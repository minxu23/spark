import Foundation

/// 保险箱的纯逻辑（不依赖 SwiftUI、AppKit，供单元测试直接验证）。接口和文案见 docs/方案-保险箱.md §11
enum VaultLogic {
    /// 服务端的密码上限（§11.3「密码太长」）
    static let passwordMax = 1024

    /// 建保险箱、改密码时新密码的检查；没问题返回 nil
    static func checkNewPassword(_ password: String, again: String) -> String? {
        if password.isEmpty { return "密码不能为空" }
        // 同服务端：原文和 NFC 后的码点数都不超过 1024（Swift 的 count 是字形数，不能用）
        if password.unicodeScalars.count > passwordMax
            || password.precomposedStringWithCanonicalMapping.unicodeScalars.count > passwordMax { return "密码太长" }
        if password != again { return "两次输入的密码不一样" }
        return nil
    }

    /// 一次接口调用的结果。出错时 error 是给人看的中文（§11.1：直接显示，不显示状态码）
    struct Reply: Equatable {
        var ok: Bool
        var error: String?
        var locked = false
        var retryAfter: Int?
        var needConfirm = false
    }

    /// 回包 → Reply。连不上服务（data 为 nil）、回包不是 JSON 的，给一句说清楚的话
    static func reply(data: Data?, status: Int?) -> (Reply, [String: Any]) {
        guard let data, let status else {
            return (Reply(ok: false, error: "连不上 Spark 服务。窗口底部的状态里可以重新启动。"), [:])
        }
        let body = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        if (200..<300).contains(status), body["error"] == nil {
            return (Reply(ok: true), body)
        }
        var r = Reply(ok: false, error: body["error"] as? String ?? "这一步没做成。再试一次；还不行就重启本机服务。")
        r.locked = body["locked"] as? Bool ?? (status == 423)
        r.retryAfter = (body["retry_after"] as? NSNumber)?.intValue
        r.needConfirm = body["need_confirm"] as? Bool ?? false
        return (r, body)
    }

    /// 保险箱里一篇的类型 → 叫法
    static func kindTitle(_ kind: String?) -> String {
        switch kind {
        case "clip": return "剪藏"
        case "paper": return "论文"
        case "feed": return "信息文章"
        default: return "文章"
        }
    }

    /// 解锁时还剩几秒自动锁 → 顶上那行字；没有就不写
    static func lockHint(_ seconds: Int?) -> String? {
        guard let seconds, seconds > 0 else { return nil }
        if seconds < 60 { return "不到 1 分钟后自动锁" }
        return "约 \((seconds + 59) / 60) 分钟后自动锁"
    }

    /// 解锁失败后给人看的诊断（12-06 排查：终端核对密码对、App 里却回「密码不对」）。
    /// 只说长度和来源，不含密码本身，也不写日志。bulkMax：输入过程中一次多出来的最多字符数（>1 说明不是逐个敲的：自动填充或粘贴）
    static func fieldDiagnosis(_ text: String, bulkMax: Int) -> String {
        var parts = ["这次发出 \(text.unicodeScalars.count) 个字符"]
        if bulkMax > 1 { parts.append("其中有一次一下子多了 \(bulkMax) 个字符（不是逐个敲的，可能是自动填充或粘贴）") }
        if let f = text.unicodeScalars.first, let l = text.unicodeScalars.last,
           CharacterSet.whitespacesAndNewlines.contains(f) || CharacterSet.whitespacesAndNewlines.contains(l) { parts.append("开头或结尾有空格") }
        let nonASCII = text.unicodeScalars.filter { !$0.isASCII }.count
        if nonASCII > 0 { parts.append("有 \(nonASCII) 个不是英文键盘的字符（全角或中文输入法）") }
        return parts.joined(separator: "；") + "。跟你的密码长度对一下。"
    }

    /// 输入时就提醒：框里有不是英文键盘的字符（12-06 用户实测：中文输入法往密码框里混进了一个字符，App 里怎么输都不对）。
    /// 只看有没有、有几个，不含密码本身；没有返回 nil
    static func imeWarning(_ texts: String...) -> String? {
        let n = texts.reduce(0) { $0 + $1.unicodeScalars.filter { !$0.isASCII }.count }
        guard n > 0 else { return nil }
        return "刚输入的内容里有 \(n) 个不是英文键盘的字符，可能开着中文输入法。切到英文输入（ABC）再输一遍。"
    }

    /// 输错太多、退避中：按钮上的倒计时
    static func retryHint(_ seconds: Int) -> String {
        seconds >= 60 ? "\(seconds / 60) 分 \(seconds % 60) 秒后再试" : "\(seconds) 秒后再试"
    }
}

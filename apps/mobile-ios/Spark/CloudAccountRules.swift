import Foundation

/// 「导出我的数据」「注销账号」「取消注销」在手机上的界面规则：文案、按钮可用状态、密码表单、导出状态、日期显示（v0.7 批 7d）。
/// 纯值，不联网、不碰文件、不写日志。接口在 Shared/CloudClient.swift 的 CloudAccountAPI。
/// 跟 Mac 的 CloudAccountLogic 同一套话，但手机自己一份（Shared 里没有，Mac 那份在 Mac 专属文件里）
enum CloudAccountRules {
    // MARK: 文案

    static let exportTitle = "导出我的数据"
    static let closeTitle = "注销账号"
    static let cancelTitle = "取消注销"
    static let closingTitle = "账号注销中"

    /// 注销表单上写明的三点
    static let closeNotice = [
        "申请后，账号 30 天后清除。",
        "这 30 天里，你仍可以登录、导出我的数据，或取消注销。",
        "清除后，你的数据无法恢复。",
    ]
    static let exportAdvice = "建议先导出我的数据。"
    static let confirmTitle = "确定注销账号？"
    static let confirmMessage = "30 天后账号和数据会清除，清除后无法恢复。"
    static let confirmButton = "确认注销"
    static let closeButton = "申请注销"
    static let cancelButton = "取消注销"
    static let passwordPlaceholder = "账号密码"
    static let cancelNotice = "输入密码，账号恢复正常。私人订阅不会自动恢复，请到「我的」里自己打开。"
    static let exportNotice = "导出一个 zip：你的笔记库、阅读列表、关注和推荐。完成后选「存储到文件」或发到别处。"
    static let exportDone = "导出完成"

    /// 清除日的显示：UTC 的 YYYY-MM-DD 写成「2027年1月11日」。格式不对就原样给（不猜）
    static func dayText(_ day: String) -> String {
        let p = day.split(separator: "-", omittingEmptySubsequences: false)
        guard p.count == 3, p[0].count == 4, p[1].count == 2, p[2].count == 2,
              let y = Int(p[0]), let m = Int(p[1]), let d = Int(p[2]), (1...12).contains(m), (1...31).contains(d) else { return day }
        return "\(y)年\(m)月\(d)日"
    }

    /// 注销中页上的话。purgeDay 空（只收到 403、没问过 GET /account）时不写日期
    static func closingLines(_ c: CloudClosing) -> [String] {
        var out: [String] = []
        out.append(c.purgeDay.isEmpty ? "账号已申请注销，到期后清除，清除后无法恢复。"
                                      : "账号将于 \(dayText(c.purgeDay)) 清除，清除后无法恢复。")
        if c.by == .admin { out.append("这次注销由管理员发起。") }
        out.append("在这之前，你可以导出我的数据，也可以取消注销。")
        return out
    }

    // MARK: 设置里的行

    struct Rows: Equatable {
        var export: Bool
        var close: Bool
        var cancel: Bool
        /// 昵称、「计入 N 人划过」这些会发请求的行：注销中不显示
        var others: Bool
    }

    static func rows(loggedIn: Bool, closing: Bool, exporting: Bool) -> Rows {
        Rows(export: loggedIn && !exporting, close: loggedIn && !closing, cancel: loggedIn && closing, others: loggedIn && !closing)
    }

    // MARK: 密码表单（注销、取消注销共用）

    /// 密码不管成败都清空；不存盘、不写日志
    struct PasswordForm: Equatable {
        var password = ""
        var busy = false
        var error: String?

        var canSubmit: Bool { !busy && !password.isEmpty }

        /// 点按钮：能提交就进入忙；返回是否真的发
        mutating func begin() -> Bool {
            guard canSubmit else { return false }
            busy = true
            error = nil
            return true
        }

        mutating func finish(error: String?) {
            busy = false
            self.error = error
            password = ""
        }
    }

    // MARK: 导出

    enum ExportState: Equatable {
        case idle
        case downloading(bytes: Int64)
        case done(name: String)
        case failed(String)

        var running: Bool {
            if case .downloading = self { return true }
            return false
        }
    }

    static func progressText(bytes: Int64) -> String {
        bytes <= 0 ? "正在向服务器要数据…" : "已下载 " + ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)
    }

    /// 导出表单底部的按钮：下载中只有「取消」；完成给「存储或分享」和「完成」；失败给「重试」和「关闭」
    enum ExportButton: Equatable { case cancel, share, done, retry, close }

    static func exportButtons(_ s: ExportState) -> [ExportButton] {
        switch s {
        case .idle: return []
        case .downloading: return [.cancel]
        case .done: return [.share, .done]
        case .failed: return [.retry, .close]
        }
    }
}

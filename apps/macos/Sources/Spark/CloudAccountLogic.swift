import Foundation

/// 「导出我的数据」「注销账号」「取消注销」的界面规则：文案、按钮可用状态、密码表单、导出状态。
/// 纯值，不联网、不碰文件（v0.7 批 7b、7c）
enum CloudAccountLogic {
    // MARK: 文案

    static let closeTitle = "注销账号"
    /// 注销表单上写明的三点，外加建议先导出
    static let closeNotice = [
        "申请后，账号 30 天后清除。",
        "这 30 天里，你仍可以登录、导出我的数据，或取消注销。",
        "清除后，你的数据无法恢复。",
    ]
    static let exportAdvice = "建议先导出我的数据：云端菜单里的「导出我的数据…」。"
    static let confirmTitle = "确定注销账号？"
    static let confirmMessage = "30 天后账号和数据会清除，清除后无法恢复。"
    static let confirmButton = "确认注销"
    static let closeButton = "申请注销"
    static let passwordPlaceholder = "账号密码"

    static let cancelTitle = "取消注销"
    static let cancelNotice = "输入密码，账号恢复正常。私人订阅不会自动恢复，请到「我的」里自己打开。"

    static let closingTitle = "账号注销中"

    /// 注销中页上的话
    static func closingLines(_ c: CloudClosing) -> [String] {
        var out: [String] = []
        out.append(c.purgeDay.isEmpty ? "账号已申请注销，到期后清除，清除后无法恢复。" : "账号将于 \(c.purgeDay) 清除，清除后无法恢复。")
        if c.by == .admin { out.append("这次注销由管理员发起。") }
        out.append("在这之前，你可以导出数据，也可以取消注销。")
        return out
    }

    // MARK: 菜单

    struct Menu: Equatable {
        var export: Bool
        var close: Bool
        var cancel: Bool
        /// 订阅目录、昵称、开关这些会发请求的项：注销中不可用
        var others: Bool
    }

    static func menu(loggedIn: Bool, closing: Bool, exporting: Bool) -> Menu {
        Menu(export: loggedIn && !exporting, close: loggedIn && !closing, cancel: loggedIn && closing, others: loggedIn && !closing)
    }

    // MARK: 密码表单

    /// 注销、取消注销共用。密码不管成败都清空；不存盘、不写日志
    struct PasswordForm: Equatable {
        var password = ""
        var busy = false
        var error: String?

        var canSubmit: Bool { !busy && !password.isEmpty }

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
        case choosing                    // 选保存位置
        case downloading(bytes: Int64)
        case done(name: String)
        case failed(String)

        var running: Bool {
            switch self {
            case .choosing, .downloading: return true
            default: return false
            }
        }

        /// 进度框要不要显示
        var sheetShown: Bool {
            switch self {
            case .idle, .choosing: return false
            default: return true
            }
        }
    }

    static func progressText(bytes: Int64) -> String {
        bytes <= 0 ? "正在向服务器要数据…" : "已下载 " + ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)
    }
}

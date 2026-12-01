import Foundation

/// 添加任务页右上角给哪几个按钮（纯函数，tests/test_task_buttons_ios.py 单独编出来测）。
/// 规则：手机上能做、又配对了电脑服务端，两个都给，用户自己选；没配对，跟配对前一样，能在手机上做就只有「在手机上做」。
enum TaskButtons {
    enum Choice: String { case phone, computer, outbox }

    static func choices(paired: Bool, canRunHere: Bool, hasGitHub: Bool) -> [Choice] {
        if canRunHere { return paired ? [.phone, .computer] : [.phone] }
        return paired || hasGitHub ? [.computer] : [.outbox]
    }

    static func title(_ c: Choice) -> String {
        switch c { case .phone: "在手机上做"; case .computer: "交给电脑"; case .outbox: "放进发件箱" }
    }
}

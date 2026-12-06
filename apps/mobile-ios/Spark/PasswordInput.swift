import Foundation

/// 密码框的英文键盘规则（12-06 用户在 Mac 上实测：中文输入法往密码框里混进了一个字符，怎么输都不对）。
/// 跟 Mac 端同一规则、同一批提示。不偷偷删字，不转半角。
/// 保险箱解锁框和 Spark Cloud 登录/注册框都是拒收：onChange 里 PasswordGuard.change，不合规的整段退回旧值，框下显示 rejectMessage。
enum PasswordInput {
    /// 这段文字能不能进密码框：只收 0x20...0x7E。空串（删除、提交后清空）总是可以
    static func accepts(_ s: String) -> Bool {
        s.unicodeScalars.allSatisfy { (0x20...0x7E).contains($0.value) }
    }

    /// 拒收时的提示（保险箱框）
    static let rejectMessage = "密码只收英文键盘的字符（字母、数字、符号）。刚才那个字符没收进去，请切到英文输入（ABC）再输。"
}

/// 拒收型密码框的状态（每个框一份 @State）。只有两个布尔值，不含密码文字。
struct PasswordGuard: Equatable {
    private(set) var rejected = false
    private var reverting = false

    /// onChange 里调。返回要写回框里的文字（退回旧值）；nil 表示不用改。
    /// 退回本身会再触发一次 onChange（旧值合法），用 reverting 跳过，提示不被它清掉
    mutating func change(old: String, new: String) -> String? {
        if !PasswordInput.accepts(new) { reverting = true; rejected = true; return old }
        if reverting { reverting = false; return nil }
        rejected = false
        return nil
    }
}

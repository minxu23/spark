import Foundation

/// 进度卡片上的进度条和「第几个订阅 · 第几条」。纯函数，tests/test_task_progress_ios.py 单独编出来跑。
///
/// current/total：当前子任务里第几条正在做、一共几条。
/// part/parts：检查好几个订阅时，整个任务做到第几个订阅（从 1 数）、一共几个（见 docs/api-v1.md）；
/// 老版服务端、别的任务没有，是 0，就照原来只按 current/total 算。
enum TaskProgress {
    /// 已经做完的占多少：第 10 条正在做，算做完 9 条。
    /// 有 part/parts：前面 part-1 个订阅算做完，加上当前订阅做完的那一份，再除以 parts。
    /// 都没有：nil（不画进度条）。
    static func fraction(current: Int, total: Int, part: Int = 0, parts: Int = 0) -> Double? {
        let inPart = total > 0 ? Double(max(0, min(current, total) - 1)) / Double(total) : 0
        if parts > 0, part > 0 {
            return (Double(min(part, parts) - 1) + inPart) / Double(parts)
        }
        return total > 0 ? inPart : nil
    }

    /// 卡片下面那行：「第 2/5 个订阅 · 第 1/2 条」。只有一个订阅时不说第几个订阅；什么都没有给空串。
    static func position(current: Int, total: Int, part: Int = 0, parts: Int = 0) -> String {
        var out: [String] = []
        if parts > 1, part > 0 { out.append("第 \(min(part, parts))/\(parts) 个订阅") }
        if total > 0 { out.append("第 \(min(current, total))/\(total) 条") }
        return out.joined(separator: " · ")
    }
}

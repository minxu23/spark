import Foundation

/// GET /api/v1/transcribe-queue?detail=1（第 5a 批）
struct TranscribeQueue: Decodable, Equatable {
    struct Entry: Decodable, Equatable, Identifiable, Hashable {
        let rel: String
        let source: String
        let kind: String
        let entry_id: String
        let title: String
        let seconds: Int
        let speech: Bool
        let summary: Bool
        var id: String { rel.isEmpty ? source + "#" + entry_id : rel + "#" + entry_id }
    }

    struct ASR: Decodable, Equatable {
        let ready: Bool
        let label: String
        let problem: String
    }

    let count: Int
    let seconds: Int
    let unknown: Int
    let text: String
    let job_id: String?
    /// 老服务（5a 之前）没有下面三项
    let items: [Entry]?
    let truncated: Bool?
    let asr: ASR?
}

/// GET /api/v1/tasks/transcribe/<id> 里用到的部分
struct TranscribeTask: Decodable, Equatable {
    struct Progress: Decodable, Equatable {
        let stage: String?
        let current: Int?
        let total: Int?
        let done: Bool?
        let error: String?
        let stop_requested: Bool?
        /// 第 6a 批起有：点了暂停（当前这一条做完后停下）
        let paused: Bool?
    }

    let id: String
    let done: Bool
    let progress: Progress?
}

/// 转写队列页的纯逻辑：时长、产出规格、批次状态的说法。不依赖 SwiftUI。
enum TranscribeLogic {
    /// 「2.0 小时」「45 分钟」「不到 1 分钟」；0 是「时长未知」
    static func duration(_ seconds: Int) -> String {
        guard seconds > 0 else { return "时长未知" }
        if seconds >= 3600 { return String(format: "%.1f 小时", Double(seconds) / 3600) }
        let minutes = seconds / 60
        return minutes >= 1 ? "\(minutes) 分钟" : "不到 1 分钟"
    }

    /// 汇总条上的总时长：有不知道时长的，后面注明
    static func totalDuration(seconds: Int, unknown: Int) -> String {
        let base = seconds > 0 ? duration(seconds) : (unknown > 0 ? "时长未知" : "0 分钟")
        return unknown > 0 && seconds > 0 ? base + "（\(unknown) 条未知）" : base
    }

    /// 产出规格：这一条转写后要出什么
    static func spec(_ e: TranscribeQueue.Entry) -> String {
        switch (e.summary, e.speech) {
        case (true, true): return "小结 + 整理稿"
        case (true, false): return "小结"
        case (false, true): return "整理稿"
        default: return "只转写"
        }
    }

    static func kindTitle(_ kind: String) -> String {
        switch kind {
        case "track": return "信息"
        case "summit": return "会议"
        default: return "播客"
        }
    }

    /// 按钮区：能不能开始；在跑时给「暂停」「停止」，暂停中给「续跑」「停止」
    enum Action: Equatable {
        case start
        case running
        case paused
        case stopping
        case disabled(String)
    }

    static func action(queue: TranscribeQueue?, task: TranscribeTask?, serverRunning: Bool) -> Action {
        guard serverRunning else { return .disabled("本机服务没有启动") }
        if let task, !task.done {
            if task.progress?.stop_requested == true { return .stopping }
            return task.progress?.paused == true ? .paused : .running
        }
        guard let queue else { return .disabled("正在读取") }
        if let asr = queue.asr, !asr.ready { return .disabled("语音识别没有配置好") }
        if queue.count == 0 { return .disabled("没有等转写的条目") }
        return .start
    }

    /// 批次进度的一句话
    static func taskLine(_ task: TranscribeTask?) -> String? {
        guard let task else { return nil }
        let p = task.progress
        if task.done {
            if let e = p?.error, !e.isEmpty { return "这一批没成功：\(e)" }
            return p?.stop_requested == true ? "这一批已停止" : "这一批转写完了"
        }
        if p?.stop_requested == true { return "正在停止：当前这一条做完后停" }
        if p?.paused == true {
            // 暂停在条目之间生效：走到暂停处时 stage 是 paused，之前那一条还在做
            return p?.stage == "paused" ? "已暂停，点「续跑」接着做" : "正在暂停：当前这一条做完后停下"
        }
        if let cur = p?.current, let total = p?.total, total > 0 {
            return "正在转写第 \(min(max(cur, 1), total)) / \(total) 条"
        }
        return "正在准备这一批"
    }

    /// 0…1；不知道总数、或者还没做完任何一条时为 nil（显示不定进度条）。
    /// 服务端的 current 是「正在做第几条」（从 1 数），所以已经做完的是 current-1 条，
    /// 同手机端 TaskProgress.fraction。只有 1 条时一直是不定进度条，做完由任务结束收尾。
    static func fraction(_ task: TranscribeTask?) -> Double? {
        guard let p = task?.progress, let total = p.total, total > 0, let cur = p.current else { return nil }
        if p.done == true || p.stage == "done" { return 1 }
        let finished = min(max(cur, 1), total) - 1
        return finished > 0 ? Double(finished) / Double(total) : nil
    }
}

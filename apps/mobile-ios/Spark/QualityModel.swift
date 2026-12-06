import Foundation

/// 「高质量摘要模型」：只在点「重写摘要」时用。跟电脑 core/clip_capture.py 的 quality_ask 同规则：
/// 高质量模型调用失败就退回逐条用的模型；用户取消不退回。
enum QualityModel {
    /// 每家各存一个，放 UserDefaults，不进钥匙串
    static func key(_ provider: String) -> String { "llm.quality.\(provider)" }

    /// 去掉首尾空白；留空或跟逐条用的模型一样时返回 nil（不另外调一次）
    static func pick(quality: String, base: String) -> String? {
        let q = quality.trimmingCharacters(in: .whitespacesAndNewlines)
        let b = base.trimmingCharacters(in: .whitespacesAndNewlines)
        return q.isEmpty || q == b ? nil : q
    }

    /// quality 为 nil：只用 base 调一次。否则先用 quality；取消原样抛出，其他错误改用 base 再调一次
    static func run<T>(base: String, quality: String?, _ call: (String) async throws -> T) async throws -> T {
        guard let quality else { return try await call(base) }
        do {
            return try await call(quality)
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            if Task.isCancelled { throw error }   // 离开页面后 URLError.cancelled 之类：不再发第二次请求
            return try await call(base)
        }
    }
}

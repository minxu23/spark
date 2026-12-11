import Foundation

/// 「下载视频」弹窗里的文字（纯逻辑，供单元测试直接验证）
enum VideoDownload {
    /// 「约 150 MB」「约 1.2 GB」；0 或负数（没量到）写「大小不明」
    static func sizeText(_ bytes: Int) -> String {
        guard bytes > 0 else { return "大小不明" }
        let mb = Double(bytes) / 1_048_576
        return mb >= 1024 ? String(format: "约 %.1f GB", mb / 1024) : String(format: "约 %.0f MB", mb)
    }

    /// 「17:58」「1:02:03」
    static func durationText(_ seconds: Int) -> String {
        let h = seconds / 3600, m = seconds % 3600 / 60, s = seconds % 60
        return h > 0 ? String(format: "%d:%02d:%02d", h, m, s) : String(format: "%d:%02d", m, s)
    }
}

import Foundation

/// 任务改走电脑服务端（阶段 E3 填）。现在是桩：都给 nil，调用方落回原来的路（GitHub Issue 或发件箱）。
///
/// 放在 Shared：分享扩展以后也要交任务。只能用 Shared 里的类型（分享扩展不编 Spark/ 下的文件）。
/// Mac App 只链接 Shared 里的几个文件（apps/macos/Sources/Spark 下的符号链接），不链接这个。
enum ServerTasks {
    /// 交一个任务（同步类以外的，见 Outbox.syncTypes）。返回服务端任务 id 或离线队列的 id（ServerQueue.Item.id）；
    /// nil：没交（没配对……），调用方走原来的路
    static func send(_ spec: (title: String, task: [String: Any])) async -> String? {
        nil
    }

    /// 交离线队列里 kind 为 task 的一件（drainServerQueue 调）。桩：当连不上，留在队列里
    static func deliver(_ item: ServerQueue.Item) async -> ServerQueue.Attempt {
        .offline
    }
}

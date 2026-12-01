import Foundation

/// 同步改走电脑服务端（阶段 E2 填）。现在是桩：都给 nil，调用方落回原来的路（GitHub Issue 或发件箱）。
/// 待确认修改、论文外发、回收站这些状态机不变，只换传输。
enum ServerSync {
    /// 交一件同步类的改动（Outbox.syncTypes：存、删……）。返回离线队列的 id（ServerQueue.Item.id，兼作幂等键）；
    /// nil：没交（没配对……），调用方走原来的路
    @MainActor
    static func send(_ spec: (title: String, task: [String: Any])) async -> String? {
        nil
    }

    /// 交离线队列里 kind 为 sync 的一件。桩：当连不上，留在队列里
    @MainActor
    static func deliver(_ item: ServerQueue.Item) async -> ServerQueue.Attempt {
        .offline
    }
}

extension Vault {
    /// 同步时先交服务端离线队列（ServerQueue）：按 ServerQueue.ready 的顺序，sync 交给 ServerSync.deliver、
    /// task 交给 ServerTasks.deliver，结果按 ServerQueue.classify 分类、ServerQueue.finish 出队。
    /// 只在已配对（ServerPairing.load() 不为 nil）时才做事。本批（E2.0）还没接，直接返回
    func drainServerQueue() async {
        return
    }
}

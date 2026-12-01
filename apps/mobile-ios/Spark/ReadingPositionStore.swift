import Foundation

/// 阅读位置存在手机上 App 自己的 Application Support/reading-positions.json（不在笔记库文件夹里，同步不碰；
/// 样例库模式走 Fixture.support）。规则见 ReadingPositions。
/// 滚动时只改内存里的；写盘放在离开阅读页、App 退到后台时（flush），不在每次滚动时写
@MainActor
final class ReadingPositionStore {
    static let shared = ReadingPositionStore()
    private var data = ReadingPositions()
    private var dirty = false
    private var loaded = false

    private var url: URL {
        Fixture.support(URL.applicationSupportDirectory).appending(path: "reading-positions.json")
    }

    private func load() {
        guard !loaded else { return }
        loaded = true
        if let d = try? Data(contentsOf: url) { data = ReadingPositions.decoded(d) }
    }

    func position(path: String, tab: ReaderTab) -> Int? {
        load()
        return data.position(path: path, tab: tab.rawValue)
    }

    func set(path: String, tab: ReaderTab, value: Int?) {
        load()
        var next = data
        next.set(path: path, tab: tab.rawValue, value: value)
        guard next != data else { return }
        data = next
        dirty = true
    }

    /// 笔记搬过家（分层，别名表）：每篇读到哪儿的记录换成新路径。resolve：旧路径 → 新路径；没搬过的原样返回
    func retarget(_ resolve: (String) -> String) {
        load()
        var next = data
        next.retarget(resolve)
        guard next != data else { return }
        data = next
        dirty = true
        flush()
    }

    func flush() {
        guard dirty, let bytes = data.encoded() else { return }
        let dir = Fixture.support(URL.applicationSupportDirectory)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        if (try? bytes.write(to: url, options: .atomic)) != nil { dirty = false }
    }
}

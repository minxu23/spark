import Foundation

/// 每篇文章上次读到哪儿：只记在手机上（不进笔记库、不同步、不交给电脑）。
/// 这个文件只放记账规则，不碰界面和磁盘，tests/test_reading_positions.py 用 swiftc 单独编出来核对。
///
/// 一篇文章一条（路径），里面按页签记：文字页签记顶上那一行的块号，PDF 页签记页码。
/// 只留最近写过的 300 篇：再写一篇已有的，它挪到最后；超出的从最前面丢。看顺序，不看时钟。
struct ReadingPositions: Codable, Equatable {
    struct Doc: Codable, Equatable {
        var path: String
        /// 页签的名字 → 块号或页码（都大于 0）
        var spots: [String: Int]
    }

    static let cap = 300
    /// 最早写的在前，最近写的在后
    private(set) var docs: [Doc] = []

    func position(path: String, tab: String) -> Int? {
        docs.first { $0.path == path }?.spots[tab]
    }

    /// 记下读到的位置。nil 或不大于 0（在最顶上）：这一页签的记录去掉
    mutating func set(path: String, tab: String, value: Int?) {
        let old = docs.firstIndex { $0.path == path }
        var spots = old.map { docs[$0].spots } ?? [:]
        if let v = value, v > 0 { spots[tab] = v } else { spots[tab] = nil }
        if let old { docs.remove(at: old) }
        guard !spots.isEmpty else { return }
        docs.append(Doc(path: path, spots: spots))
        if docs.count > Self.cap { docs.removeFirst(docs.count - Self.cap) }
    }

    /// 笔记库搬过家（别名表）：记着的路径换成新路径。新路径下已经有记录的，旧的不动（不合并、不丢）
    mutating func retarget(_ resolve: (String) -> String) {
        var have = Set(docs.map(\.path))
        for i in docs.indices {
            let new = resolve(docs[i].path)
            guard new != docs[i].path, !have.contains(new) else { continue }
            have.insert(new)
            docs[i].path = new
        }
    }

    /// 记着的位置还能不能用：文章现在有 count 块（页），记的号在里面才用；
    /// 超出了（文章变短了）、在最顶上（0）都当没有
    static func clamp(_ stored: Int?, count: Int) -> Int? {
        guard let s = stored, s > 0, s < count else { return nil }
        return s
    }

    // MARK: 读写成 JSON（读不懂的内容当没有）

    func encoded() -> Data? { try? JSONEncoder().encode(self) }

    static func decoded(_ data: Data) -> ReadingPositions {
        guard var r = try? JSONDecoder().decode(ReadingPositions.self, from: data) else { return ReadingPositions() }
        if r.docs.count > cap { r.docs.removeFirst(r.docs.count - cap) }
        return r
    }
}

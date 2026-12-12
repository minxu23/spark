import Foundation

/// 合并标签、相近标签（手机这一份，纯函数，只用 Foundation 和 OrganizeRules.swift；tests/test_agent_merge_ios.py 用 swiftc 单独编）。
/// 对应电脑 core/tag_organize.py 的 merge、similar_tags、_similar_pairs。
///
/// 和电脑的差别：电脑合并是改标签别名表（Spark/.tags.json），文章不动；手机不能写别名表（只读，电脑写、同步过来），
/// 电脑也不收手机交来的 merge（core/organize_remote.PLAN_ACTIONS 只有四种）。
/// 所以手机把一条 merge 拆成已有的两种指令，走和 add_tag、remove_tag 同一条路（交给 Mac）：
/// 每个 src 先给命中的文章加 dst（add_tag），再给这些文章去掉 src（remove_tag）。结果是文章上 src 换成 dst，别名表不变。
enum AgentMerge {
    typealias R = OrganizeRules
    static let srcMax = 20          // 同电脑 MERGE_SRC_MAX
    static let suggestMax = 5       // 同电脑 SUGGEST_MAX
    static let pairsMax = 30        // 同电脑 SIMILAR_PAIRS_MAX
    static let blockedNoPair = "这台手机还没跟电脑配对，合并标签要交给 Mac 改文章"

    // MARK: 校验（同 validate_plan 的 merge 分支）

    /// 规范化的 merge 指令 {action, src, dst, suggest}。不合格抛 Failure（原因同电脑）
    static func validate(_ any: Any?) throws -> [String: Any] {
        guard let raw = any as? [String: Any] else { throw R.Failure(message: "指令要是一个 JSON 对象") }
        let unknown = raw.keys.filter { !OrganizePlan.planKeys.contains($0) }.sorted(by: R.less)
        if !unknown.isEmpty { throw R.Failure(message: "不认识的字段：\(unknown.joined(separator: "、"))") }
        for k in ["name", "rule"] where raw.keys.contains(k) { throw R.Failure(message: "merge 不带 \(k)") }
        for k in ["tag", "where"] {
            if let v = raw[k], !OrganizePlan.empty(v) { throw R.Failure(message: "merge 不带 \(k)") }
        }
        var src: [Any]
        if let s = raw["src"] as? String { src = [s] } else if let l = raw["src"] as? [Any] { src = l } else { src = [] }
        if src.isEmpty { throw R.Failure(message: "merge 要给 src（一个或几个已有标签）") }
        if src.count > srcMax { throw R.Failure(message: "一次最多并 \(srcMax) 个标签") }
        let dst = try R.tagArg(raw["dst"], "dst")
        var srcs: [String] = []
        for s in src {
            let t = try R.tagArg(s, "src")
            if t != dst && !srcs.contains(t) { srcs.append(t) }
        }
        if srcs.isEmpty { throw R.Failure(message: "src 里只有 dst 自己") }
        var sug: [String] = []
        if let l = raw["suggest"] {
            guard let list = l as? [Any] else { throw R.Failure(message: "suggest 要是标签列表") }
            for x in list { if let t = x as? String { let n = R.strip(t); if R.tagNameOK(n), !sug.contains(n) { sug.append(n) } } }
        }
        return ["action": "merge", "src": srcs, "dst": dst, "suggest": Array(sug.prefix(OrganizePlan.modelSuggestMax))]
    }

    // MARK: 相近标签（同电脑 _squash、_lev、_close、similar_tags、_similar_pairs）

    private static let dashes: Set<UInt32> = [0x2D, 0x5F, 0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015]

    static func squash(_ s: String) -> [Unicode.Scalar] {
        R.fold(s).unicodeScalars.filter { !R.pySpace($0) && !dashes.contains($0.value) }
    }

    static func lev(_ a: [Unicode.Scalar], _ b: [Unicode.Scalar]) -> Int {
        if abs(a.count - b.count) > 2 { return 3 }
        var prev = Array(0...b.count)
        for (i, ca) in a.enumerated() {
            var cur = [i + 1]
            for (j, cb) in b.enumerated() { cur.append(min(prev[j + 1] + 1, cur[j] + 1, prev[j] + (ca != cb ? 1 : 0))) }
            prev = cur
        }
        return prev[b.count]
    }

    private static func contains(_ big: [Unicode.Scalar], _ small: [Unicode.Scalar]) -> Bool {
        if small.isEmpty { return true }
        if small.count > big.count { return false }
        for i in 0...(big.count - small.count) where Array(big[i..<(i + small.count)]) == small { return true }
        return false
    }

    /// 两个标签（已经 squash 过）算不算相近：相等；互为包含（短的至少 3 个字符，或至少 2 个且两边都有非 ASCII）；
    /// 编辑距离：短的至少 4 个字符差 1 个，至少 8 个字符差 2 个以内
    static func close(_ a: [Unicode.Scalar], _ b: [Unicode.Scalar], contain: Bool = true) -> Bool {
        if a.isEmpty || b.isEmpty { return false }
        if a == b { return true }
        let short = min(a.count, b.count)
        if contain && (contains(a, b) || contains(b, a)) {
            let ascii: ([Unicode.Scalar]) -> Bool = { $0.allSatisfy { $0.value < 128 } }
            if short >= 3 || (short >= 2 && !ascii(a) && !ascii(b)) { return true }
        }
        return short >= 4 && lev(a, b) <= (short >= 8 ? 2 : 1)
    }

    /// tag 是新标签时，库里相近的已有正式标签 [(标签, 篇数)]。正式标签和别名写法都查；model 是模型在 suggest 里给的（只认库里有的）。
    /// counts：正式标签 → 篇数；aliases：别名 → 指向；resolve：过别名
    static func similarTags(_ tag: String, counts: [String: Int], aliases: [String: String], resolve: (String) -> String,
                            model: [String] = []) -> [(tag: String, count: Int)] {
        let me = resolve(tag), t = squash(tag)
        var local: [String: Int] = [:]
        for name in Array(counts.keys) + Array(aliases.keys) {
            let canon = resolve(name)
            if canon == me || counts[canon] == nil || local[canon] != nil { continue }
            if close(t, squash(name)) { local[canon] = counts[canon] }
        }
        var out = local.sorted { $0.value != $1.value ? $0.value > $1.value : R.less($0.key, $1.key) }.map { ($0.key, $0.value) }
        for s in model {
            let canon = resolve(s)
            if canon != me, let n = counts[canon], local[canon] == nil { local[canon] = n; out.append((canon, n)) }
        }
        return out.prefix(suggestMax).map { (tag: $0.0, count: $0.1) }
    }

    /// 附给模型的：已有标签里写法相近的几对（只按相等和编辑距离，不按包含）
    static func similarPairs(_ vocab: [String]) -> [(String, String)] {
        let sq = vocab.map { ($0, squash($0)) }
        var out: [(String, String)] = []
        for (i, x) in sq.enumerated() {
            for y in sq[(i + 1)...] where close(x.1, y.1, contain: false) {
                out.append((x.0, y.0))
                if out.count >= pairsMax { return out }
            }
        }
        return out
    }

    // MARK: 预览（同 _merge_check、_preview_merge）和拆成的步骤

    struct Step: Equatable {
        /// add_tag 或 remove_tag
        var action: String
        var tag: String
        /// 条件里的 has_tag（被并掉的标签）
        var from: String
        /// 真要改的文章（相对 Spark/）
        var paths: [String]
        var plan: [String: Any] {
            ["action": action, "tag": tag, "where": ["has_tag": from], "suggest": [String]()]
        }
        static func == (a: Step, b: Step) -> Bool { a.action == b.action && a.tag == b.tag && a.from == b.from && a.paths == b.paths }
    }

    struct Src: Equatable { var tag: String; var count: Int; var via: String }

    struct Preview {
        var dst: String
        var newTag: Bool
        var srcs: [Src]
        var dstCount: Int
        /// 并完以后有 dst 的文章数（原来有 dst 或任一 src 的并集）
        var total: Int
        var steps: [Step]
        /// 有 src、但 src 来自来源文件夹或分类、Mac 去不掉的篇数（这些篇加了 dst，src 还在）
        var stuck: Int
        var suggest: [(tag: String, count: Int)]
        /// 不能执行的原因；nil 能执行
        var blocked: String?
        var addCount: Int { steps.filter { $0.action == "add_tag" }.reduce(0) { $0 + $1.paths.count } }
        var removeCount: Int { steps.filter { $0.action == "remove_tag" }.reduce(0) { $0 + $1.paths.count } }
    }

    /// 对一份条目（只含有类型的）算预览。aliases 是别名表，resolve 过别名。
    /// 不合格抛 Failure：库里没有这个标签、已经并在 dst 下面了
    static func preview(_ plan: [String: Any], entries: [R.Entry], aliases: [String: String], resolve: (String) -> String) throws -> Preview {
        var counts: [String: Int] = [:]
        for e in entries { for t in Set(e.tags) { counts[t, default: 0] += 1 } }
        let dstRaw = plan["dst"] as? String ?? ""
        let srcRaw = plan["src"] as? [String] ?? []
        let dst = resolve(dstRaw)
        for s in srcRaw {
            if counts[s] == nil && aliases[s] == nil { throw R.Failure(message: "库里没有「\(s)」这个标签") }
            if resolve(s) == dst { throw R.Failure(message: "「\(s)」已经并在「\(dst)」下面了") }
        }
        let canon = srcRaw.map(resolve)
        var order: [String] = []
        for c in canon where !order.contains(c) { order.append(c) }
        let union = entries.filter { $0.tags.contains(dst) || canon.contains(where: $0.tags.contains) }
        var hasDst = Set(entries.filter { $0.tags.contains(dst) }.map(\.path))
        var steps: [Step] = [], stuck = Set<String>()
        for c in order {
            let have = entries.filter { $0.tags.contains(c) }
            let add = have.filter { !hasDst.contains($0.path) }.map(\.path)
            if !add.isEmpty { steps.append(Step(action: "add_tag", tag: dst, from: c, paths: add)); hasDst.formUnion(add) }
            let fixed = have.filter { $0.fixed.contains(c) }
            fixed.forEach { stuck.insert($0.path) }
            let rem = have.filter { !$0.fixed.contains(c) }.map(\.path)
            if !rem.isEmpty { steps.append(Step(action: "remove_tag", tag: c, from: c, paths: rem)) }
        }
        let new = counts[dst] == nil && aliases[dst] == nil
        var p = Preview(dst: dst, newTag: new,
                        srcs: zip(srcRaw, canon).map { Src(tag: $0, count: counts[$1] ?? 0, via: $1 != $0 ? $1 : "") },
                        dstCount: counts[dst] ?? 0, total: union.count, steps: steps, stuck: stuck.count,
                        suggest: new ? similarTags(dstRaw, counts: counts, aliases: aliases, resolve: resolve,
                                                   model: plan["suggest"] as? [String] ?? []) : [], blocked: nil)
        if steps.isEmpty { p.blocked = "没有要改的文章" }
        return p
    }

    /// 卡片上的一句话
    static func describe(_ p: Preview) -> String {
        let from = p.srcs.map { "「\($0.tag)」\($0.count) 篇" }.joined(separator: "、")
        var s = "把 \(from) 并到「\(p.dst)」\(p.newTag ? "（新标签）" : "（已有 \(p.dstCount) 篇）")，合并后共 \(p.total) 篇。"
        s += "要给 \(p.addCount) 篇加「\(p.dst)」，给 \(p.removeCount) 篇去掉原标签。"
        if p.stuck > 0 { s += "另有 \(p.stuck) 篇的原标签来自来源文件夹或分类，去不掉，只会加上「\(p.dst)」。" }
        return s
    }
}

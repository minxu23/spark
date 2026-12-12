import Foundation

/// 合并标签、相近标签（手机这一份，纯函数，只用 Foundation 和 OrganizeRules.swift；tests/test_agent_merge_ios.py 用 swiftc 单独编）。
/// 对应电脑 core/tag_organize.py 的 merge、similar_tags、_similar_pairs。
///
/// 和电脑一样：合并是改标签别名表（Spark/.tags.json），文章不动。手机不能写别名表（只读，电脑写、同步过来），
/// 所以手机把一次合并交给电脑，只交一步 merge {src, dst}（core/organize_remote.PLAN_ACTIONS 收 merge，428f739 起），
/// 一次合并是一个操作，src 有几个也是一条；撤销只撤这一条（电脑还原别名）。不再拆成 add_tag、remove_tag。
/// 手机读别名表（TagIndex.resolve），同步回来以后 src 的文章自然算在 dst 下面。
/// 电脑端是旧版（打包早于 428f739）时会回 400「只收…」，手机显示 oldMacText，不回退成拆步骤。
enum AgentMerge {
    typealias R = OrganizeRules
    static let srcMax = 20          // 同电脑 MERGE_SRC_MAX
    static let suggestMax = 5       // 同电脑 SUGGEST_MAX
    static let pairsMax = 30        // 同电脑 SIMILAR_PAIRS_MAX
    static let blockedNoPair = "这台手机还没跟电脑配对，合并标签要交给 Mac 改别名表"
    static let oldMacText = "电脑端版本太旧，不支持合并，请更新 Spark"

    /// Mac 没收时的原因。旧版电脑端回「手机交来的整理只收 fold、…」（列表里没有 merge）：换成清楚的一句；别的原因照原样
    static func rejectedText(_ why: String) -> String {
        why.contains("只收") && !why.contains("merge") ? oldMacText : why
    }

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

    // MARK: 预览（同 _merge_check、_preview_merge）和要交的那一步

    /// 要交给电脑的那一步：merge。paths 只给界面数「影响多少篇」，不交给电脑（电脑不看 paths）
    struct Step: Equatable {
        var action = "merge"
        var src: [String]
        var dst: String
        /// 现在有任一 src 的文章（相对 Spark/），只用来显示
        var paths: [String]
        var plan: [String: Any] { ["action": action, "src": src, "dst": dst, "suggest": [String]()] }
        static func == (a: Step, b: Step) -> Bool { a.action == b.action && a.src == b.src && a.dst == b.dst && a.paths == b.paths }
    }

    struct Src: Equatable { var tag: String; var count: Int; var via: String }

    struct Preview {
        var dst: String
        var newTag: Bool
        var srcs: [Src]
        var dstCount: Int
        /// 并完以后有 dst 的文章数（原来有 dst 或任一 src 的并集）
        var total: Int
        /// 要交的步骤：永远只有一条 merge
        var steps: [Step]
        /// 现在有任一 src 的文章数（并完以后它们算在 dst 下面）
        var affected: Int
        var suggest: [(tag: String, count: Int)]
        /// 不能执行的原因；nil 能执行
        var blocked: String?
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
        let union = entries.filter { $0.tags.contains(dst) || canon.contains(where: $0.tags.contains) }
        let have = entries.filter { e in canon.contains(where: e.tags.contains) }
        let new = counts[dst] == nil && aliases[dst] == nil
        return Preview(dst: dst, newTag: new,
                       srcs: zip(srcRaw, canon).map { Src(tag: $0, count: counts[$1] ?? 0, via: $1 != $0 ? $1 : "") },
                       dstCount: counts[dst] ?? 0, total: union.count,
                       steps: [Step(src: srcRaw, dst: dstRaw, paths: have.map(\.path))], affected: have.count,
                       suggest: new ? similarTags(dstRaw, counts: counts, aliases: aliases, resolve: resolve,
                                                  model: plan["suggest"] as? [String] ?? []) : [], blocked: nil)
    }

    /// 卡片上的一句话
    static func describe(_ p: Preview) -> String {
        let from = p.srcs.map { "「\($0.tag)」\($0.count) 篇" }.joined(separator: "、")
        var s = "把 \(from) 并到「\(p.dst)」\(p.newTag ? "（新标签）" : "（已有 \(p.dstCount) 篇）")，合并后共 \(p.total) 篇。"
        s += "只改标签别名表，文章不动；影响 \(p.affected) 篇。"
        return s
    }
}

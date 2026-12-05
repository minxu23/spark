import Foundation

/// 手机上的「讨论」：跟电脑 core/discuss.py 同一套规则，提示词在 DiscussPrompt.swift（两端逐字一致）。
/// 手机没有电脑那份全文索引，检索走本地扫描：扫手机上的 Markdown，按检索词「任一词命中」给每个段落块打分
/// （命中几个不同的词，再看出现几次），每篇留得分最高的 2 块、最多 12 篇。跟电脑的差别：电脑是 FTS5 trigram + bm25，
/// 手机是逐篇读文件数子串；标题、来源、一句话取手机上现成的（处理记录、剪藏文件头），读不到的就空着。
enum DiscussRunner {
    struct Answer: Sendable { let text: String; let sources: [DiscussPrompt.Source] }
    typealias Progress = @Sendable (String) -> Void

    /// 范围限定在标签时：这个标签下的文章（新的在前），取自主题页（TagModel）；用主文件的路径当范围
    static func tagPicks(_ items: [TagItem]) -> [ReviewRunner.TagPick] {
        items.map { ReviewRunner.TagPick(type: $0.type, path: TagIndex.mainFile($0.paths), title: $0.title, source: $0.source, date: $0.date) }
    }

    private static func llm(_ prompt: String, _ c: LLM.Config, maxTokens: Int) async throws -> String {
        try await LLM.complete(prompt, config: c, maxTokens: maxTokens, timeout: 1200)
    }

    // MARK: 一轮问答

    /// 今天（本机时区，yyyy-MM-dd）：交给提检索词的提示词，模型据此换算「今年以来」「最近一个月」
    static func today(_ now: Date = Date()) -> String {
        let f = DateFormatter()
        f.calendar = Calendar(identifier: .gregorian); f.locale = Locale(identifier: "en_US_POSIX"); f.dateFormat = "yyyy-MM-dd"
        return f.string(from: now)
    }

    static func ask(question: String, history: [DiscussPrompt.Turn], tag: String, picks: [ReviewRunner.TagPick],
                    lib: LocalNotes, config c: LLM.Config, progress: @escaping Progress) async throws -> Answer {
        progress("想检索词")
        let raw = try await llm(DiscussPrompt.queryPrompt(question: question, history: history, today: today()), c, maxTokens: 300)
        let reply = DiscussPrompt.parseReply(raw, question: question)
        let terms = reply.terms
        let dates: Span? = reply.start.isEmpty ? nil : Span(start: reply.start, end: reply.end)
        let span = DiscussPrompt.dateSpan(reply.start, reply.end)
        let allowed: Set<String>? = tag.isEmpty ? nil : Set(picks.map { "Spark/\($0.path)" })
        if reply.full {
            // 列全：按标题、来源、一句话、标签在全库列清单；一篇都没列出来就退回普通找法
            progress("在笔记库里列出符合条件的文章\(span)")
            let listed = await Task.detached(priority: .userInitiated) { list(lib, terms, allowed: allowed, dates: dates) }.value
            try Task.checkCancellation()
            if !listed.found.isEmpty {
                progress("用 \(listed.found.count) 篇材料写回答")
                let text = try await llm(DiscussPrompt.listPrompt(question: question, history: history, materials: listed.found.map(\.material),
                                                                   total: listed.total, tag: tag, style: ReviewRunner.style),
                                         c, maxTokens: DiscussPrompt.listMaxTokens)
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                return Answer(text: text, sources: cite(text, listed.found))
            }
        }
        progress("在手机上的笔记里找相关内容\(span)")
        var found = await Task.detached(priority: .userInitiated) { search(lib, terms, allowed: allowed, dates: dates) }.value
        try Task.checkCancellation()
        if !tag.isEmpty && found.count < DiscussPrompt.tagMinDocs {
            let have = Set(found.map(\.source.path))
            var links = Set(found.map(\.key).filter { !$0.isEmpty })
            let idx = lib.buildIndex()
            for (pick, row) in zip(picks.prefix(TagReviewPrompt.maxItems), ReviewRunner.tagRows(Array(picks.prefix(TagReviewPrompt.maxItems)), idx, lib)) where found.count < DiscussPrompt.tagFillDocs {
                let path = "Spark/\(pick.path)"
                if have.contains(path) || row.tldr.isEmpty || !inSpan(pick.date, dates) { continue }
                let head = lib.head(path)
                let key = DiscussPrompt.docLink(front: Clips.frontmatter(head), head: head)
                if !key.isEmpty && !links.insert(key).inserted { continue }   // 同一原文链接已经有一篇
                found.append(Found(material: .init(type: row.type, source: row.source, tldr: row.tldr, snippets: []),
                                   source: .init(n: 0, title: pick.title, path: path, kind: row.type, date: pick.date, source: pick.source),
                                   key: key))
            }
        }
        if found.isEmpty { return Answer(text: DiscussPrompt.notFound, sources: []) }
        progress("用 \(found.count) 篇材料写回答")
        let text = try await llm(DiscussPrompt.answerPrompt(question: question, history: history, materials: found.map(\.material),
                                                             tag: tag, style: ReviewRunner.style), c, maxTokens: 4000)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return Answer(text: text, sources: cite(text, found))
    }

    /// 回答里写到的 [n] → 出处
    private static func cite(_ text: String, _ found: [Found]) -> [DiscussPrompt.Source] {
        DiscussPrompt.cited(text, count: found.count).map { n -> DiscussPrompt.Source in
            let s = found[n - 1].source
            return .init(n: n, title: s.title, path: s.path, kind: s.kind, date: s.date, source: s.source)
        }
    }

    // MARK: 检索

    /// 日期筛选：起止都是 yyyy-MM-dd
    struct Span: Sendable { let start: String; let end: String }

    /// 没有日期筛选都算；有筛选时只认 yyyy-MM-dd 而且落在起止之间的（没有日期的不要；同电脑 discuss._in_span）
    static func inSpan(_ day: String, _ dates: Span?) -> Bool {
        guard let dates else { return true }
        return day.range(of: #"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"#, options: .regularExpression) != nil && dates.start <= day && day <= dates.end
    }

    /// key：原文链接（DiscussPrompt.docLink），没有是空串
    struct Found: Sendable { let material: DiscussPrompt.Material; let source: DiscussPrompt.Source; var key = "" }

    private static let readCap = 200_000   // 一篇最多读多少字（同 TopicSearch.readCap）

    /// 按段落攒块：攒到 300 字以上就收一块，一段超过 800 字照样单独一块（电脑端的块是 300 到 800 字）
    static func chunks(_ body: String) -> [String] {
        var out: [String] = [], cur = ""
        for para in body.components(separatedBy: "\n\n") {
            let p = para.trimmingCharacters(in: .whitespacesAndNewlines)
            if p.isEmpty { continue }
            cur += (cur.isEmpty ? "" : "\n\n") + p
            if cur.count >= 300 { out.append(cur); cur = "" }
        }
        if !cur.isEmpty { out.append(cur) }
        return out
    }

    static func kindLabel(_ path: String) -> String {
        if PathRules.isPaper(path) { return "论文" }
        if PathRules.isClip(path) { return "剪藏" }
        if PathRules.isJotting(path) { return "随手记" }
        let parts = path.split(separator: "/").map(String.init)
        if parts.count >= 3, let k = ["notes": "单集小结", "speech": "整理稿", "transcripts": "文字记录", "topics": "专题"][parts[parts.count - 2]] { return k }
        if PathRules.isBrief(path) { return "简报" }   // Spark/报告/简报/（新）、Spark/信息/简报/（老）
        if PathRules.isTrackPath(path) { return parts.count >= 3 && parts[2] == "简报" ? "简报" : "信息文章" }
        return "会议资料"
    }

    static func origin(_ path: String, clipSource: String) -> String {
        if !clipSource.isEmpty { return clipSource }
        if PathRules.isBrief(path) { return PathRules.briefDirName }   // 新老位置的简报都叫「简报」
        let parts = path.split(separator: "/").map(String.init)
        if PathRules.isOwnReport(path) { return "报告" }
        if parts.first == "Spark", parts.count > 2 {
            // 会议/X、播客/Y、信息/Z（老名字 信息跟进/Z）下一层才是节目、订阅名；老布局的 Spark/<节目>/ 就是第二段
            let layer = PathRules.layerOf(parts.dropFirst().joined(separator: "/"))
            return ["summit", "series", "track"].contains(layer) && parts.count > 3 ? parts[2] : parts[1]
        }
        return parts.first == "output" ? "报告" : "笔记库"
    }

    /// 自己写的报告和复盘（output/、Spark/报告/ 下除了简报）不当材料（同电脑端，免得越滚越自我引用）。
    /// dates：只留这段日期里的；同一原文链接只留得分最高的一篇（去重在取前 maxDocs 篇之前做，重复的不占名额）
    static func search(_ lib: LocalNotes, _ terms: [String], allowed: Set<String>?, dates: Span? = nil) -> [Found] {
        let low = terms.map { $0.lowercased() }
        guard !low.isEmpty else { return [] }
        let idx = lib.buildIndex()
        var ranked: [(score: (Int, Int, Int, Int), found: Found)] = []
        for n in lib.scan() {
            if Task.isCancelled { return [] }
            if PathRules.isOwnReport(n.path) { continue }
            if let allowed, !allowed.contains(n.path) { continue }
            if !inSpan(n.date, dates) { continue }
            guard let text = lib.read(n.path, maxChars: readCap) else { continue }
            let body = text.hasPrefix("---\n") ? String(text[(text.range(of: "\n---\n", range: text.index(text.startIndex, offsetBy: 4)..<text.endIndex)?.upperBound ?? text.startIndex)...]) : text
            // 块的得分：命中几个不同的词，再看一共出现几次
            var best: [(Int, Int, String)] = []
            for ch in chunks(body) {
                let l = ch.lowercased()
                let counts = low.map { l.components(separatedBy: $0).count - 1 }
                let distinct = counts.filter { $0 > 0 }.count
                if distinct > 0 { best.append((distinct, counts.reduce(0, +), ch)) }
            }
            let titleLow = n.title.lowercased()
            let titleHits = low.filter { titleLow.contains($0) }.count
            if best.isEmpty && titleHits == 0 { continue }
            best.sort { ($0.0, $0.1) > ($1.0, $1.1) }
            let top = Array(best.prefix(DiscussPrompt.maxPerDoc))
            let meta: ClipMeta? = PathRules.isClip(n.path) ? Clips.meta(path: n.path, text: text) : nil
            let tldr = meta?.tldr ?? idx.byPath[n.path].flatMap { idx.items[$0] }?.tldr ?? ""
            let from = origin(n.path, clipSource: meta?.source ?? "")
            let kind = kindLabel(n.path)
            let it = LocalNotes.Item(show: from, folder: "", entry: "", title: n.title, date: n.date.replacingOccurrences(of: "-", with: ""),
                                     tldr: "", body: "", note: "", updatedAt: "")
            let found = Found(material: .init(type: kind, source: ReviewRunner.source(it), tldr: tldr,
                                              snippets: top.map { DiscussPrompt.cut($0.2, DiscussPrompt.snippetChars) }),
                              source: .init(n: 0, title: n.title, path: n.path, kind: kind, date: n.date, source: from),
                              key: DiscussPrompt.docLink(front: Clips.frontmatter(text), head: String(text.prefix(DiscussPrompt.headChars))))
            ranked.append(((top.first?.0 ?? 0, titleHits, top.reduce(0) { $0 + $1.1 }, n.date.isEmpty ? 0 : 1), found))
        }
        ranked.sort { $0.score > $1.score }
        var links = Set<String>(), out: [Found] = []
        for r in ranked where out.count < DiscussPrompt.maxDocs {
            if !r.found.key.isEmpty && !links.insert(r.found.key).inserted { continue }
            out.append(r.found)
        }
        return out
    }

    private typealias Pick = (date: String, path: String, rank: Int, found: Found)

    /// 列全：任一检索词出现在标题、来源（订阅名、节目名）、一句话或标签里的文章（不看正文），
    /// 排除同 search，再去掉总览页、索引、摘录（PathRules.annotatable，同电脑的「总览页」）；有标签范围时只留标签内的，
    /// 有日期筛选时只留这段日期里的；同一原文链接只留一篇（keepRank 小的，同级留日期新的）；新的在前。
    /// 只读每篇开头 4 KB（文件头和开头几行），不读全文。返回（最多 listMax 篇，去重后一共几篇）
    static func list(_ lib: LocalNotes, _ terms: [String], allowed: Set<String>?, dates: Span?) -> (found: [Found], total: Int) {
        let low = terms.map { $0.lowercased() }.filter { !$0.isEmpty }
        guard !low.isEmpty else { return ([], 0) }
        let idx = lib.buildIndex()
        var picked: [Pick] = []
        for n in lib.scan() {
            if Task.isCancelled { return ([], 0) }
            if PathRules.isOwnReport(n.path) || !PathRules.annotatable(n.path) { continue }
            if let allowed, !allowed.contains(n.path) { continue }
            if !inSpan(n.date, dates) { continue }
            let head = lib.head(n.path)
            let front = Clips.frontmatter(head)
            let from = origin(n.path, clipSource: PathRules.isClip(n.path) ? front["source"] ?? "" : "")
            let tldr = front["tldr"] ?? idx.byPath[n.path].flatMap { idx.items[$0] }?.tldr ?? ""
            let tagText = ["tags", "话题", "标签", "keywords"].compactMap { front[$0] }.joined(separator: " ")
            let hay = [n.title, from, tldr, tagText].joined(separator: "\n").lowercased()
            guard low.contains(where: { hay.contains($0) }) else { continue }
            let kind = kindLabel(n.path)
            let it = LocalNotes.Item(show: from, folder: "", entry: "", title: n.title, date: n.date.replacingOccurrences(of: "-", with: ""),
                                     tldr: "", body: "", note: "", updatedAt: "")
            let found = Found(material: .init(type: kind, source: ReviewRunner.source(it), tldr: tldr, snippets: []),
                              source: .init(n: 0, title: n.title, path: n.path, kind: kind, date: n.date, source: from),
                              key: DiscussPrompt.docLink(front: front, head: head))
            picked.append((n.date, n.path, DiscussPrompt.keepRank(kind), found))
        }
        // 新的在前，没有日期的排最后，同一天按路径（同电脑 _neg_day）
        let newer = { (a: Pick, b: Pick) -> Bool in
            if a.date.isEmpty != b.date.isEmpty { return !a.date.isEmpty }
            return a.date != b.date ? a.date > b.date : a.path < b.path
        }
        var best: [String: Pick] = [:]
        var kept: [Pick] = []
        for p in picked.sorted(by: newer) {
            if p.found.key.isEmpty { kept.append(p); continue }
            if let b = best[p.found.key], b.rank <= p.rank { continue }
            best[p.found.key] = p
        }
        kept = (kept + Array(best.values)).sorted(by: newer)
        return (kept.prefix(DiscussPrompt.listMax).map(\.found), kept.count)
    }

    // MARK: 存成复盘

    /// 写进手机笔记库的复盘目录（老布局 output/复盘/，新布局 Spark/报告/复盘/），再交给电脑存档。返回给人看的一句话
    @MainActor
    static func save(turns: [DiscussPrompt.SavedTurn], tag: String, config c: LLM.Config, vault: Vault, jobs: LocalJobs) async throws -> String {
        guard let first = turns.first else { throw SparkError("还没有可以存的问答") }
        let now = Date()
        let nameF = DateFormatter(); nameF.dateFormat = "yyyyMMddHHmm"
        let d = DiscussPrompt.document(turns: turns, tag: tag, generated: "\(ReviewLead.zhStamp(now))（在手机上生成，\(c.label)）")
        var path = PathRules.reviewDir(newLayout: vault.newReportsLayout) + "/" + DiscussPrompt.fileName(firstQuestion: first.q, stamp: nameF.string(from: now))
        let base = String(path.dropLast(3))
        var n = 1
        while vault.localText(path) != nil { n += 1; path = "\(base)_\(n).md" }   // 同一分钟存两次：另起一个名字，不盖掉前一份
        let text = DiscussPrompt.render(title: d.title, meta: d.meta, body: d.body)
        return try await jobs.saveGenerated(path: path, title: d.title, content: text, vault: vault)
    }
}

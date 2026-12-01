import Foundation

/// 电脑同步过来的订阅列表（core/cable_sync.py 的 export_subscriptions，存在笔记库根目录）
struct Subscription: Codable, Identifiable, Hashable, Sendable {
    let id: String
    let name: String
    let url: String
    let kind: String          // track 信息跟进 / podcast
    let source_type: String?
    let category: String?
    let folder: String        // 相对笔记库；在笔记库外面的是空串
    let ignored_ids: [String]
    /// 电脑上订阅设了「跳过短视频」：频道里不到 3 分钟的不处理（没设就当简讯）。旧版电脑不带这一项
    var skip_shorts: Bool? = nil
    /// 节目设置里的主持人（逗号、顿号隔开几位）。电脑的订阅列表还不带这一项，手机从节目文件夹的处理记录里取（EpisodeRunner.showSettings）
    var host_name: String? = nil
    /// 对谈节目：每集都当多人对话推测发言人。电脑的订阅列表还不带这一项：订阅的节目按电脑的默认（是对谈）
    var dialogue: Bool? = nil

    /// 手机自己能处理的：RSS 的信息跟进，YouTube、Substack、RSS 的节目（没有字幕或文字稿的那几期会提示用户）。
    /// 节目文件夹要是个节目文件夹（老布局 Spark/<节目>，新布局 Spark/播客/<节目>、Spark/会议/<会议>），电脑收的时候也这么要求
    var onPhone: Bool {
        if kind == "track" { return source_type == "rss" && !folder.isEmpty }
        return ["youtube", "substack", "rss"].contains(source_type ?? "") && PathRules.sparkRel(folder).map(PathRules.isShowFolder) == true
    }
}

/// 手机上检查信息跟进：跟电脑端 apps/summit2md/tracking.py 同一套流程、提示词和笔记格式。
/// 写好的一条存进手机上的笔记库，再交一个 track_item 任务给电脑记进处理记录，电脑以后不会再处理这一条。
enum FeedRunner {
    static let maxChars = 120_000        // pipeline.DEFAULT_MAX_TRANSCRIPT_CHARS
    static let minBody = 120             // core/sources.py 的 _MIN_PLAIN_BODY_LEN：比这短算只有摘要，去抓原文
    static let maxPerRun = 30            // 检查一次最多写几篇，每篇调一次模型

    /// PER_TOPIC_LENGTH_INSTRUCTIONS["medium"]
    static let lengthInstruction = """
    - <要点1：背景/问题>
    - <要点2：核心方法或观点>
    - <要点3：关键数据、案例或产品名（如有，保留英文原名）>
    - <要点4，如有必要>
    - <要点5，如有必要>
    写 3-5 条要点，每条一句话即可，不用展开。
    """

    static func subscriptions(_ lib: LocalNotes) -> [Subscription] {
        // 书架、任务页每画一次都来要：文件没变就用上次解出来的
        let url = lib.url(".spark-subscriptions.json")
        let stamp = (try? url.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate
        subsLock.lock(); defer { subsLock.unlock() }
        if let c = subsCache, c.path == url.path, c.stamp == stamp { return c.subs }
        var subs: [Subscription] = []
        if let text = lib.read(".spark-subscriptions.json"),
           let obj = try? JSONDecoder().decode([String: [Subscription]].self, from: Data(text.utf8)) { subs = obj["subscriptions"] ?? [] }
        subsCache = (url.path, stamp, subs)
        return subs
    }
    private static let subsLock = NSLock()
    private static var subsCache: (path: String, stamp: Date?, subs: [Subscription])?

    /// 已经成功处理过的：id，链接（站点改了 guid 格式时靠它认出来），最新一期的日期；还有处理失败过的 id
    /// newestAt：最新那一期的发表时刻（处理记录里有 publish_at 时）。手机上源里没给日期、记的是处理那天的（publish_guessed）不算
    static func processed(_ lib: LocalNotes, folder: String)
        -> (ids: Set<String>, urls: Set<String>, newest: String, failed: Set<String>, newestAt: Date?) {
        guard let text = lib.read("\(folder)/.manifest.json"),
              let m = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any],
              let rows = m["entries"] as? [String: [String: Any]] else { return ([], [], "", [], nil) }
        let done = rows.filter { $0.value["ok"] as? Bool == true }
        let dated = done.values.compactMap { r -> (String, Date?)? in
            let e = r["entry"] as? [String: Any] ?? [:]
            if e["publish_guessed"] as? Bool == true { return nil }
            let d = e["publish_date"] as? String ?? ""
            guard let day = d.count == 8 ? d : RX.first(#"(?:^|/)(\d{8})_"#, r["relative_path"] as? String ?? "") else { return nil }
            return (day, DocTime.date(DocTime.parse(e["publish_at"] as? String ?? "")))
        }
        let newest = dated.max { ($0.0, $0.1 ?? .distantPast) < ($1.0, $1.1 ?? .distantPast) }
        return (Set(done.keys), Set(done.values.compactMap { ($0["entry"] as? [String: Any])?["url"] as? String }), newest?.0 ?? "",
                Set(rows.keys).subtracting(done.keys), newest?.1)
    }

    /// 比已处理的最新一期还新（或者一样新）：两边都有发表时刻就比时刻；只能比日期时留一天的余量——
    /// 日期从 UTC 那天改成了本机那天、电脑和手机可能在不同时区，差一天不能把新的一期漏掉；多列的按 id、链接去重，不会重复处理
    static func isNewer(_ e: Feed.Entry, newest: String, newestAt: Date?) -> Bool {
        if newest.isEmpty || e.date.isEmpty { return true }
        if let newestAt, case .at(let t)? = DocTime.parse(e.at) { return t >= newestAt }
        return e.date >= dayBefore(newest)
    }

    static func dayBefore(_ yyyymmdd: String) -> String {
        let f = DateFormatter(); f.dateFormat = "yyyyMMdd"; f.timeZone = TimeZone(identifier: "UTC"); f.locale = Locale(identifier: "en_US_POSIX")
        guard let d = f.date(from: yyyymmdd) else { return yyyymmdd }
        return f.string(from: d.addingTimeInterval(-86400))
    }

    /// 还没处理过、也没被忽略的，新的在前
    static func newEntries(_ sub: Subscription, lib: LocalNotes) async throws -> [Feed.Entry] {
        guard let url = URL(string: sub.url) else { throw SparkError("地址不对") }
        let entries = try await Feed.fetch(url)
        let done = processed(lib, folder: sub.folder)
        let ignored = Set(sub.ignored_ids)
        return entries.filter { !done.ids.contains($0.id) && !done.urls.contains($0.url) && !ignored.contains($0.id) }
            .sorted { $0.date > $1.date }
    }

    static func paragraphs(html: String, base: URL) -> [String] {
        var conv = HTMLToMarkdown(base: base)
        return plain(conv.convert(html))
    }

    /// Markdown 正文 → 段落，图片不要
    static func plain(_ md: String) -> [String] {
        RX.sub(#"!\[[^\]]*\]\([^)]*\)"#, "", md).components(separatedBy: "\n\n")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }.filter { !$0.isEmpty }
    }

    /// 源里给了全文就用，只有摘要就去抓文章页
    static func body(_ e: Feed.Entry) async throws -> [String] {
        guard let url = URL(string: e.url) else { throw SparkError("链接不对") }
        let inFeed = paragraphs(html: e.html, base: url)
        if inFeed.reduce(0, { $0 + $1.count }) >= minBody { return inFeed }
        return plain(try await Clipper.fetch(url).markdown)
    }

    static func prompt(source: String, title: String, text: String) -> String {
        """
        你是资讯编辑。下面是一篇资讯/博客文章或一期节目的正文（来自网页抓取或语音转写，可能夹杂少量噪音）。只根据正文归纳，不要补充正文里没有的信息。

        来源：\(source)
        标题：\(title)

        请用中文输出，严格按以下格式（不要输出多余的开场白或解释）：

        TLDR: <一句话核心结论，不超过40字，不要markdown>
        \(lengthInstruction)

        正文：
        \"\"\"
        \(String(text.prefix(maxChars)))
        \"\"\"

        """
    }

    /// pipeline.parse_topic_summary
    static func parseSummary(_ raw: String) -> (tldr: String, body: String) {
        var tldr = "", lines: [String] = []
        for line in raw.trimmingCharacters(in: .whitespacesAndNewlines).components(separatedBy: "\n") {
            if line.trimmingCharacters(in: .whitespaces).uppercased().hasPrefix("TLDR:"), let colon = line.firstIndex(of: ":") {
                tldr = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
            } else {
                lines.append(line)
            }
        }
        let body = lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        if tldr.isEmpty, let first = lines.first {
            // 同 Python 的 lstrip("- ").strip()，按码点取前 60 个
            let lead = String(String.UnicodeScalarView(first.unicodeScalars.drop { $0 == "-" || $0 == " " })).trimmingCharacters(in: .whitespaces)
            tldr = String(String.UnicodeScalarView(lead.unicodeScalars.prefix(60)))
        }
        return (tldr, body.isEmpty ? raw.trimmingCharacters(in: .whitespacesAndNewlines) : body)
    }

    /// pipeline.sanitize_filename
    static func sanitize(_ name: String, maxLength: Int = 100) -> String {
        var s = RX.sub(#"[\\/:*?"<>|]"#, " ", name.isEmpty ? "untitled" : name)
        s = RX.sub(#"\s+"#, " ", s).trimmingCharacters(in: .whitespacesAndNewlines)
        s = String(s.drop { $0 == "." || $0 == " " })
        if s.isEmpty { s = "untitled" }
        // 按码点截断（同 Python 的 name[:maxlen].rstrip()），手机和电脑找的是同一个文件名
        var cut = Array(s.unicodeScalars.prefix(maxLength))
        while cut.last == " " { cut.removeLast() }
        return String(String.UnicodeScalarView(cut))
    }

    /// tracking.render_note。captured：处理这一条的时刻（收录时间）
    static func render(_ e: Feed.Entry, source: String, tldr: String, body: String, paragraphs: [String], captured: Date) -> String {
        var lines = ["# \(e.title)", "", "- 来源：\(source)"]
        lines += DocTime.lines(published: DocTime.entryPublished(at: e.at, date: e.date), captured: .at(captured))
        if !e.url.isEmpty { lines.append("- 原文链接：\(e.url)") }
        lines += ["", "## 小结", ""]
        if !tldr.isEmpty { lines += ["**\(tldr)**", ""] }
        lines += [body, "", "## 原文", ""]
        lines += paragraphs.map { $0 + "\n" }
        return lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines) + "\n"
    }

    struct Item: Sendable {
        let folder: String
        let name: String
        let text: String
        let entry: Feed.Entry
        let tldr: String
        let body: String
        var captured = Date()

        /// 处理记录的条目：发表时刻 publish_at、收录时刻 captured_at（ISO 带时差）跟着记，电脑那边认
        private var entryFields: [String: Any] {
            var e: [String: Any] = ["captured_at": DocTime.iso(captured)]
            if !entry.date.isEmpty { e["publish_date"] = entry.date }
            if !entry.at.isEmpty { e["publish_at"] = entry.at }
            return e
        }

        var row: [String: Any] {
            var e: [String: Any] = ["id": entry.id, "title": entry.title, "url": entry.url, "duration": 0,
                                    "is_raw_session": false, "source_type": "rss"]
            e.merge(entryFields) { _, new in new }
            return ["entry": e, "ok": true, "relative_path": name, "summary": ["tldr": tldr, "body": body], "truncated": false]
        }

        var task: (title: String, task: [String: Any]) {
            var e: [String: Any] = ["id": entry.id, "title": entry.title, "url": entry.url]
            e.merge(entryFields) { _, new in new }
            return ("存进笔记库：\(entry.title)", ["type": "track_item", "folder": folder, "name": name, "content": text,
                                              "entry": e, "summary": ["tldr": tldr, "body": body]])
        }
    }

    /// 处理一条：抓正文 → 写小结 → 排好笔记
    static func process(_ sub: Subscription, _ e: Feed.Entry, config: LLM.Config) async throws -> Item {
        let paras = try await body(e)
        guard !paras.isEmpty else { throw SparkError("没有抓到正文") }
        let raw = try await LLM.complete(prompt(source: sub.name, title: e.title, text: paras.joined(separator: "\n")), config: config)
        let s = parseSummary(raw)
        let title = sanitize(e.title)
        let now = Date()
        return Item(folder: sub.folder, name: e.date.isEmpty ? "\(title).md" : "\(e.date)_\(title).md",
                    text: render(e, source: sub.name, tldr: s.tldr, body: s.body, paragraphs: paras, captured: now), entry: e, tldr: s.tldr,
                    body: s.body, captured: now)
    }
}

/// 手机上写好的一期节目
struct EpisodeItem: Sendable {
    let folder: String
    let id: String
    let title: String
    let url: String
    let duration: Int
    let date: String              // yyyyMMdd
    let sourceType: String?       // substack / rss；YouTube 是空
    let subKind: String?          // manual / auto
    let lang: String
    let paragraphs: [(Double, String)]
    let summary: EpisodeRunner.Summary
    var speech: SpeechScript.Result? = nil
    var speechError: String? = nil
    /// 推测出来的发言人；没推测、推测不出来就是 nil。speakerMissed：试了但没成（出错、格式不对、全是未知），结束时告诉用户
    var speakers: SpeakerLabels.Result? = nil
    var speakerMissed = false
    /// 简讯：频道里的短视频，只有整理稿，没有小结和单集笔记（电脑上 tracking.is_short_video）
    var short = false
    /// 发表的时刻（ISO 带时差，只知道哪天时是空串）；publishGuessed：源里没有发表日期，date 是处理那天，只用来起文件名，不写发表时间
    var publishAt = ""
    var publishGuessed = false
    /// 收录时间：手机处理这一期的时刻
    var captured = Date()

    /// 文档头里的发表时间（不知道就是 nil）
    private var published: DocTime.When? { publishGuessed ? nil : DocTime.entryPublished(at: publishAt, date: date) }
    private var timeLines: [String] { DocTime.lines(published: published, captured: .at(captured)) }

    private var fileTitle: String { FeedRunner.sanitize(title, maxLength: 80) }
    var transcriptPath: String { "transcripts/\(date)_\(fileTitle).md" }
    var notePath: String { "notes/\(date) \(fileTitle).md" }
    var speechPath: String { "speech/\(date)_\(fileTitle).md" }

    private var entryRow: [String: Any] {
        var e: [String: Any] = ["id": id, "title": title, "url": url, "duration": duration, "publish_date": date, "is_raw_session": false]
        if let sourceType { e["source_type"] = sourceType }
        if let subKind { e["sub_kind"] = subKind }
        if short { e["short"] = true }
        if !publishAt.isEmpty, !publishGuessed { e["publish_at"] = publishAt }
        if publishGuessed { e["publish_guessed"] = true }
        e["captured_at"] = DocTime.iso(captured)
        return e
    }

    private var summaryRow: [String: Any] {
        ["tldr": summary.tldr, "body": summary.body, "guests": summary.guests, "topics": summary.topics]
    }

    var row: [String: Any] {
        var r: [String: Any] = ["entry": entryRow, "ok": true, "relative_path": transcriptPath, "truncated": false]
        if short { r["summary"] = NSNull() } else { r["note_relative_path"] = notePath; r["summary"] = summaryRow }
        if let speech {
            r["speech_relative_path"] = speechPath
            r["speech_lang_mode"] = speech.mode
        }
        return r
    }

    /// 交给电脑的是结构化的内容，文字记录和笔记由电脑自己的模板写（tracking.save_episode），同步回来就是电脑那一份
    var task: (title: String, task: [String: Any]) {
        var t: [String: Any] = ["type": "episode_item", "folder": folder, "entry": entryRow, "summary": short ? NSNull() : summaryRow,
                                "paragraphs": paragraphs.map { [$0.0, $0.1] as [Any] }, "lang": lang]
        if let speech { t["speech"] = ["text": speech.text, "mode": speech.mode] }
        // 发言人：旧版电脑不认这两项，照常存不分人的那份
        if let speakers { t["speakers"] = speakers.speakers; t["speaker_mode"] = speakers.mode }
        return ("存进笔记库：\(title)", t)
    }

    /// 要存的文件：文字记录、笔记，有整理稿再加上整理稿
    var files: [(name: String, text: String)] {
        var out = short ? [(transcriptPath, transcriptText)] : [(transcriptPath, transcriptText), (notePath, noteText)]
        if let speechText { out.append((speechPath, speechText)) }
        return out
    }

    /// 手机上先看的整理稿，跟 pipeline.render_speech_md 一样的结构（同步回来就是电脑写的那一份）
    var speechText: String? {
        guard let speech else { return nil }
        let isText = sourceType == "rss"
        let source = sourceType == "substack" ? "官方转写" : isText ? "RSS 文章正文" : subKind == "manual" ? "上传者提供的字幕" : "自动字幕"
        let zhSource = lang.split(separator: "-").first?.lowercased() == "zh"
        let mode = speech.mode == "zh" ? (zhSource ? "中文整理" : "中文翻译") : speech.mode == "original" ? "原文" : "原文/中文对照"
        var note = isText ? "原文为\(source)，中文为 AI 逐段翻译（\(mode)），可能存在翻译误差"
                          : "本文由 AI 基于\(source)整理为流畅演讲稿（\(mode)），已去除口语填充词并合理分段，力求保留原意但可能存在改写/翻译误差"
        note += "，请以视频原声及 [原始文字记录](../\(transcriptPath)) 为准"
        var lines = ["# \(title)", "", "- 所属节目：\((folder as NSString).lastPathComponent)", "- 链接：\(url)",
                     "- 时长：约 \(EpisodeRunner.duration(duration))"] + timeLines + (SpeakerLabels.headerLine(speakers).map { [$0] } ?? [])
            + ["- 说明：\(note)", ""]
        if !short {
            lines += ["## 单集小结", ""]
            if !summary.tldr.isEmpty { lines += ["**\(summary.tldr)**", ""] }
            lines += [EpisodeRunner.linkTimes(summary.body, url: url), ""]
        }
        lines += ["## 演讲稿", "", speech.text.trimmingCharacters(in: .whitespacesAndNewlines), ""]
        return lines.joined(separator: "\n")
    }

    /// 手机上先看的文字记录，跟 pipeline.render_transcript_md 一样的结构
    var transcriptText: String {
        var lines = ["# \(title)", "", "- 所属节目：\((folder as NSString).lastPathComponent)", "- 链接：\(url)",
                     "- 时长：约 \(EpisodeRunner.duration(duration))"] + timeLines
        switch sourceType {
        case "substack": lines.append("- 文字记录来源：节目官方发布的正文内容（非语音识别）")
        case "rss": lines.append("- 文字记录来源：RSS/Atom 订阅源抓取的文章正文（非语音识别）")
        default:
            lines.append(subKind == "manual" ? "- 字幕来源：YouTube 上传者提供的字幕（\(lang)），已去重整理"
                                             : "- 字幕来源：YouTube 自动生成字幕（\(lang)），已去重整理，可能存在识别误差")
        }
        if let line = SpeakerLabels.headerLine(speakers) { lines.append(line) }
        if !short { lines.append("- 单集笔记：[打开笔记](<../\(notePath)>)") }
        lines += ["", "## 文字记录", ""] + SpeakerLabels.transcriptBody(paragraphs: paragraphs, result: speakers, url: url)
        return lines.joined(separator: "\n")
    }

    /// 手机上先看的笔记，跟 pipeline.render_episode_note 一样的结构
    var noteText: String {
        func list(_ v: [String]) -> String { "[" + v.map { "\"\($0.replacingOccurrences(of: "\"", with: "\\\""))\"" }.joined(separator: ", ") + "]" }
        var lines = ["---", "节目: \"[[\((folder as NSString).lastPathComponent)]]\""]
        if let published {
            lines.append("播出: \(DocTime.day(published))")
            if let t = DocTime.date(published) { lines.append("published_at: \"\(DocTime.iso(t))\"") }
        }
        lines.append("captured_at: \"\(DocTime.iso(captured))\"")
        if duration > 0 { lines.append("时长: \"\(EpisodeRunner.duration(duration))\"") }
        if !summary.guests.isEmpty { lines.append("嘉宾: \(list(summary.guests))") }
        if !summary.topics.isEmpty { lines.append("话题: \(list(summary.topics))") }
        lines += ["链接: \"\(url)\"", "---", "", "# \(title)", ""] + timeLines + [""]
        if !summary.tldr.isEmpty { lines += ["> \(summary.tldr)", ""] }
        let script = speech == nil ? "" : "[整理稿](<../\(speechPath)>) · "
        lines += [EpisodeRunner.linkTimes(summary.body, url: url), "", "---",
                  "\(script)[完整文字记录](<../\(transcriptPath)>) · [原链接](\(url))", ""]
        return lines.joined(separator: "\n")
    }
}

/// 手机上处理节目：有字幕或文字稿的跟电脑同样写小结（pipeline.build_series_episode_prompt，提示词一字不差）和
/// 整理稿（SpeechScript），没有的不处理，告诉用户。节目总结手机上不做。
enum EpisodeRunner {
    struct Summary: Sendable {
        var tldr = "", body = ""
        var guests: [String] = [], topics: [String] = []
    }

    enum Outcome: Sendable {
        case written(EpisodeItem)
        case noText(title: String, reason: String)     // 手机上处理不了
        case skippedShort                              // 订阅设了跳过短视频：不写，以后检查也不再列
        case blocked(title: String, reason: String)    // YouTube 要求登录验证，几个客户端都被拦：不算处理过，下次检查再试

        /// 记不记、下次还列不列、给不给「交给电脑处理」按这个查（YouTubeAccess.disposition）
        var settle: YouTubeAccess.Settle {
            switch self {
            case .written: .written
            case .noText: .noText
            case .skippedShort: .skippedShort
            case .blocked: .blocked
            }
        }

        /// 手机上处理不了、要给用户看的一期：标题和原因
        var prompt: (title: String, reason: String)? {
            switch self {
            case .noText(let t, let r), .blocked(let t, let r): (t, r)
            case .written, .skippedShort: nil
            }
        }
    }

    static let handedKey = "feeds.handed"
    static var handed: Set<String> { Set(UserDefaults.standard.stringArray(forKey: handedKey) ?? []) }

    /// 频道里的 Shorts、预告片（不到 3 分钟）当简讯：只写整理稿，不写小结（电脑上 tracking.is_short_video 同一条）。
    /// 单独贴的链接照常写小结
    static let shortSeconds = 180
    /// 跳过了的短视频：以后检查不再列（RSS 里没有时长，要打开视频才知道）
    static let skippedShortKey = "feeds.skippedShort"
    static var skippedShorts: Set<String> { Set(UserDefaults.standard.stringArray(forKey: skippedShortKey) ?? []) }
    static func rememberSkipped(_ ids: [String]) {
        guard !ids.isEmpty else { return }
        UserDefaults.standard.set(Array(skippedShorts.union(ids)).sorted(), forKey: skippedShortKey)
    }

    /// YouTube 要求登录验证、这次没打开的那几期：下次检查照样列出来再试，哪怕同一订阅更新的一期先写好了
    /// （不然它比「已处理的最新一期」旧，就再也不列了）。规则见 YouTubeAccess.nextRetry
    static let retryKey = "feeds.retryBlocked"
    static var retryIDs: [String] { UserDefaults.standard.stringArray(forKey: retryKey) ?? [] }
    static func rememberRetry(blocked: [String], resolved: [String]) {
        guard !blocked.isEmpty || !resolved.isEmpty else { return }
        UserDefaults.standard.set(YouTubeAccess.nextRetry(retryIDs, blocked: blocked, resolved: resolved), forKey: retryKey)
    }

    static let roleContext = "你是播客/视频节目内容编辑。下面是该节目其中一期内容（访谈/对谈/独白等）的自动语音转写文字记录，可能包含少量识别错误，请结合上下文合理理解。"
    static let tiers: [(String, String)] = [
        ("3-5 条，每条一句话", "2-4"),
        ("6-9 条，每条 1-2 句话，写出具体的论据、数据或例子", "3-6"),
        ("10-15 条，每条 2-3 句话展开：具体说了什么、依据是什么（数据/案例/人名/产品名保留原文）、为什么重要；要覆盖全期所有主要话题，不要只写前半段", "4-8"),
    ]

    /// pipeline.strip_title_hashtags
    private static func hasChinese(_ s: String) -> Bool { s.unicodeScalars.contains { (0x4e00...0x9fff).contains($0.value) } }

    static func stripHashtags(_ title: String) -> String {
        let out = RX.sub(#"(?:\s+#[^\s#\d][^\s#]*)+\s*$"#, "", title).trimmingCharacters(in: .whitespacesAndNewlines)
        return out.isEmpty || RX.first(#"^(#\S+)$"#, out) != nil ? title : out
    }

    /// pipeline.format_timestamp
    static func duration(_ seconds: Int) -> String {
        let h = seconds / 3600, m = seconds % 3600 / 60, s = seconds % 60
        return h > 0 ? String(format: "%d:%02d:%02d", h, m, s) : String(format: "%d:%02d", m, s)
    }

    static func cjkShare(_ text: String) -> Double {
        var cjk = 0, all = 0
        for u in text.unicodeScalars {
            if (0x4e00...0x9fff).contains(u.value) { cjk += 1; all += 1 }
            else if (0x41...0x5a).contains(u.value) || (0x61...0x7a).contains(u.value) { all += 1 }
        }
        return all == 0 ? 0 : Double(cjk) / Double(all)
    }

    /// pipeline.series_points_tier
    static func tier(duration seconds: Int, text: String, length: String) -> Int {
        var minutes = Double(seconds) / 60
        if minutes == 0, !text.isEmpty {
            let latin = text.prefix(5000).filter(\.isASCII).count
            minutes = Double(text.count) / (latin > 2500 ? 900 : 250)
        }
        var t = minutes <= 35 ? 0 : minutes <= 75 ? 1 : 2
        if length == "short" { t -= 1 } else if length == "long" { t += 1 }
        return max(0, min(2, t))
    }

    /// pipeline.build_series_episode_prompt
    static func prompt(title: String, duration seconds: Int, paragraphs: [(Double, String)], length: String) -> String {
        let plain = paragraphs.map(\.1).joined(separator: "\n")
        let zh = cjkShare(String(plain.prefix(5000))) > 0.5
        let hasTimes = paragraphs.contains { $0.0 > 0 }
        let text = hasTimes ? paragraphs.map { "[\(duration(Int($0.0)))] \($0.1)" }.joined(separator: "\n") : plain
        let (points, segments) = tiers[tier(duration: seconds, text: plain, length: length)]
        let cap = FeedRunner.maxChars + (hasTimes ? 10 * paragraphs.count : 0)
        var p = "{role_context}\n\n单集标题：{title}\n时长：{duration}\n\n请用中文输出，严格按下面的格式（不要开场白和解释；各节标题照抄）：{zh_rule}\n写法：直接陈述内容和观点本身；需要交代是谁说的，就写说话人的名字（如「Huberman 认为」「索金解释」）。不要用「节目指出」「节目开篇提到」「节目用某研究说明」「本期强调」「演讲提到」「视频介绍」这类以节目、本期、演讲、视频为主语的转述口吻，也不要写「本文未核实」之类的编者按。\n\nTLDR: <一句话核心结论，不超过40字，不要markdown>\n嘉宾: <出场的主持人和嘉宾，逗号分隔，名字保留原文，看得出身份就在括号里注明；看不出来写\"无\">\n话题: <3-6 个关键话题，逗号分隔，每个 2-8 个字，可以直接当标签用>\n\n### 本期要点\n<{points}>\n\n### 分段\n<按内容自然分成 {segments} 段。每段一个四级标题 \"#### {segment_heading}\"，下面 2-4 条要点。>\n\n### 观点与分歧\n<多人对谈：谁持什么立场、分歧在哪里，每人一条；单人独白或访谈没有明显分歧，就写主讲人或嘉宾（写名字）的核心主张 2-3 条>\n\n### 值得记下的话\n<2-4 句原话，{quote_rule}，句末注明说话人{quote_time}；没有值得引用的就省略这一节（连标题一起）>\n\n### 预测与判断\n<对未来的具体预测或可以日后验证的判断，每条注明是谁说的；没有就省略这一节（连标题一起），不要写\"没有明确预测\">\n\n文字记录{transcript_note}：\n\"\"\"\n{transcript}\n\"\"\"\n"
        let values: [(String, String)] = [
            ("{role_context}", roleContext), ("{title}", title), ("{duration}", duration(seconds)), ("{points}", points), ("{segments}", segments),
            ("{segment_heading}", hasTimes ? "[这一段开始的时间，照抄文字记录里的时间戳] 段落标题" : "段落标题"),
            ("{quote_time}", hasTimes ? "和时间 [m:ss]" : ""),
            ("{zh_rule}", zh ? "\n（这是中文节目：除了人名、公司名、产品名和业内通用的术语，不要夹英文词句。）" : ""),
            ("{quote_rule}", zh ? "用中文写，嘉宾说的是英文就只写中文译文" : "保留原文，非中文的在后面括号里给出中文翻译"),
            ("{transcript_note}", hasTimes ? "（每段开头方括号里是时间戳）" : ""),
        ]
        for (k, v) in values { p = p.replacingOccurrences(of: k, with: v) }
        return p.replacingOccurrences(of: "{transcript}", with: String(text.prefix(cap)))
    }

    /// pipeline.parse_series_summary
    static func parse(_ raw: String) -> Summary {
        var head = ["TLDR": "", "嘉宾": "", "话题": ""], body: [String] = [], inHead = true
        for line in raw.trimmingCharacters(in: .whitespacesAndNewlines).components(separatedBy: "\n") {
            let clean = String(line.trimmingCharacters(in: .whitespaces).drop { "-*#> ".contains($0) })
                .replacingOccurrences(of: "**", with: "").trimmingCharacters(in: .whitespaces)
            if inHead, let c = clean.firstIndex(where: { $0 == ":" || $0 == "：" }) {
                let key = clean[..<c].trimmingCharacters(in: .whitespaces).uppercased()
                if head[key] != nil {
                    head[key] = clean[clean.index(after: c)...].trimmingCharacters(in: .whitespaces)
                    continue
                }
            }
            if !line.trimmingCharacters(in: .whitespaces).isEmpty { inHead = false }
            body.append(line)
        }
        func split(_ v: String) -> [String] {
            var out: [String] = [], buf = "", depth = 0
            for ch in v {
                if "(（[【".contains(ch) { depth += 1 }
                if ")）]】".contains(ch), depth > 0 { depth -= 1 }
                if ",，、".contains(ch), depth == 0 { out.append(buf); buf = "" } else { buf.append(ch) }
            }
            out.append(buf)
            return out.map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty && $0 != "无" }
        }
        let text = body.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        let first = body.first { !$0.trimmingCharacters(in: .whitespaces).isEmpty && !$0.trimmingCharacters(in: .whitespaces).hasPrefix("#") }
            .map { String($0.drop { "#-* ".contains($0) }).trimmingCharacters(in: .whitespaces) } ?? ""
        return Summary(tldr: head["TLDR"]!.isEmpty ? String(first.prefix(60)) : head["TLDR"]!,
                       body: text.isEmpty ? raw.trimmingCharacters(in: .whitespacesAndNewlines) : text,
                       guests: split(head["嘉宾"]!), topics: split(head["话题"]!))
    }

    /// pipeline.linkify_timestamps
    static func linkTimes(_ text: String, url: String) -> String {
        guard let id = YouTube.videoID(url) else { return text }
        var out = text
        for m in RX.re(#"\[(\d{1,2}:\d{2}(?::\d{2})?)\](?!\()"#).matches(in: text, range: NSRange(text.startIndex..., in: text)).reversed() {
            guard let whole = Range(m.range, in: out), let g = Range(m.range(at: 1), in: out) else { continue }
            let label = String(out[g])
            let p = label.split(separator: ":").compactMap { Int($0) }
            let sec = p.count == 3 ? p[0] * 3600 + p[1] * 60 + p[2] : p[0] * 60 + p[1]
            out.replaceSubrange(whole, with: "[\(label)](https://www.youtube.com/watch?v=\(id)&t=\(sec)s)")
        }
        return out
    }

    // MARK: 列新内容

    /// Substack 节目的最近几期：id 是文章的 slug，跟电脑的处理记录一样
    static func substackEntries(_ sub: Subscription) async throws -> [Feed.Entry] {
        guard let c = URLComponents(string: sub.url), let host = c.host,
              let api = URL(string: "https://\(host)/api/v1/archive?sort=new&limit=12") else { throw SparkError("地址不对") }
        try NetGate.check()
        let (data, _) = try await URLSession.shared.data(from: api)
        guard let posts = try JSONSerialization.jsonObject(with: data) as? [[String: Any]] else { throw SparkError("列不出文章") }
        let podcastOnly = c.path.contains("podcast")
        return posts.filter { !podcastOnly || $0["type"] as? String == "podcast" }.compactMap { p in
            guard let slug = p["slug"] as? String else { return nil }
            return Feed.Entry(id: slug, title: p["title"] as? String ?? slug, url: p["canonical_url"] as? String ?? "",
                              date: Feed.stamp(p["post_date"] as? String ?? "").date, at: Feed.stamp(p["post_date"] as? String ?? "").at,
                              duration: Int(p["podcast_duration"] as? Double ?? 0))
        }
    }

    /// 频道把同一个视频传了两遍时只留一条（tracking.collapse_reuploads）：列表里挨着、标题和时长都一样。
    /// RSS 里没有时长，碰到挨着的同名视频才去查；查不到就都留着，不藏新内容
    static func collapseReuploads(_ entries: [Feed.Entry], done: Set<String>, skip: Set<String>) async -> [Feed.Entry] {
        func rank(_ e: Feed.Entry) -> Int { done.contains(e.id) ? 0 : skip.contains(e.id) ? 1 : 2 }
        func key(_ e: Feed.Entry) -> String {
            e.title.split(whereSeparator: \.isWhitespace).joined(separator: " ").lowercased()
        }
        func length(_ e: Feed.Entry) async -> Int { (try? await YouTube.video(e.id, needTracks: false))?.duration ?? 0 }
        var out: [Feed.Entry] = []
        var lengths: [String: Int] = [:]
        for e in entries {
            guard let last = out.last, !key(e).isEmpty, key(last) == key(e) else { out.append(e); continue }
            if lengths[last.id] == nil { lengths[last.id] = await length(last) }
            let seconds = await length(e)
            lengths[e.id] = seconds
            guard seconds > 0, lengths[last.id] == seconds else { out.append(e); continue }
            if rank(e) < rank(last) { out[out.count - 1] = e }
        }
        return out
    }

    /// 比已处理的最新一期还新的（tracking.newer_than_processed）：更早的往期不算新内容。
    /// untitled：YouTube 的源里跳过了几个没有标题的条目（YouTubeAccess.isUntitled），不列、不记成已处理、不算失败
    static func newEntries(_ sub: Subscription, lib: LocalNotes) async throws -> (entries: [Feed.Entry], untitled: Int) {
        var entries: [Feed.Entry]
        var untitled = 0
        switch sub.source_type {
        case "youtube":
            do {
                let feed = try await Feed.fetch(try await YouTube.feedURL(sub.url), session: YouTube.session).filter { !$0.videoID.isEmpty }
                let titled = feed.filter { !YouTubeAccess.isUntitled($0.feedTitle) }
                untitled = feed.count - titled.count
                entries = titled.map { e in
                    var e = e
                    e.id = e.videoID
                    e.title = stripHashtags(e.title)
                    e.url = "https://www.youtube.com/watch?v=\(e.videoID)"
                    return e
                }
            } catch let e where !(e is URLError) && (URLComponents(string: sub.url)?.queryItems ?? []).contains(where: { $0.name == "list" }) {
                // 有的播放列表没有订阅地址（订阅地址 404、是空的）：换列表接口。它不给日期，只看没处理过的前 15 条，逐条问日期。
                // 断网、超时（URLError）和频道地址的出错照原样报，不换接口，免得把真正的原因盖掉
                let done = FeedRunner.processed(lib, folder: sub.folder)
                let listed = try await YouTube.playlistEntries(sub.url)
                untitled = listed.untitled
                entries = Array(listed.entries.filter { !done.ids.contains($0.id) }.prefix(15))
                for i in entries.indices {
                    (entries[i].date, entries[i].at) = await YouTube.publishDate(entries[i].id)
                    entries[i].title = stripHashtags(entries[i].title)
                }
            }
        case "substack": entries = try await substackEntries(sub)
        default: entries = try await Feed.fetch(URL(string: sub.url) ?? URL(fileURLWithPath: "/"))
        }
        let done = FeedRunner.processed(lib, folder: sub.folder)
        let skip = Set(sub.ignored_ids).union(handed).union(skippedShorts)
        let retry = Set(retryIDs)
        if sub.source_type == "youtube" { entries = await collapseReuploads(entries, done: done.ids, skip: skip) }
        // 处理失败过的照样列（tracking.find_new）：那是想要、没做成的，日期再早也可以重试；YouTube 要求登录验证没打开的也是
        return (entries.filter {
            YouTubeAccess.listed(processed: done.ids.contains($0.id) || done.urls.contains($0.url), skipped: skip.contains($0.id),
                                 newer: FeedRunner.isNewer($0, newest: done.newest, newestAt: done.newestAt),
                                 failedBefore: done.failed.contains($0.id), retry: retry.contains($0.id))
        }.sorted { $0.date > $1.date }, untitled)
    }

    // MARK: 处理一期

    /// 节目设置：主持人姓名订阅列表里没有就取节目文件夹处理记录里记的那份（电脑上 server._sub_host_name 同一个顺序）；
    /// 贴链接放进已订阅的节目时，跟订阅一样按对谈处理（电脑默认每个节目都是对谈）
    static func showSettings(_ sub: Subscription, lib: LocalNotes, subs: [Subscription]) -> Subscription {
        var s = sub
        if (s.host_name ?? "").isEmpty, !s.folder.isEmpty,
           let text = lib.read("\(s.folder)/.manifest.json"),
           let m = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any] {
            s.host_name = m["host_name"] as? String
        }
        if s.id == "link", s.dialogue == nil, subs.contains(where: { $0.folder == s.folder && $0.kind != "track" }) { s.dialogue = true }
        return s
    }

    static func process(_ sub: Subscription, _ e: Feed.Entry, config: LLM.Config, length: String) async throws -> Outcome {
        var paragraphs: [(Double, String)] = []
        var title = e.title, duration = e.duration, date = e.date, at = e.at
        var subKind: String?, lang = "", sourceType: String?, description = ""
        switch sub.source_type {
        case "youtube":
            let v: YouTube.Video
            do {
                v = try await YouTube.video(e.id, link: sub.id == "link")
            } catch let blocked as YouTubeAccess.LoginRequired {
                // 几个客户端都被要求登录验证：这一期不算处理过（不记进处理记录），提示用户，可以交给电脑
                return .blocked(title: e.title == e.id ? e.url : e.title, reason: blocked.localizedDescription)
            }
            title = stripHashtags(v.title.isEmpty ? e.title : v.title)
            // RSS 里是原标题，视频详情可能是 YouTube 译好的（pipeline.original_title）
            if hasChinese(e.title), !hasChinese(title) { title = e.title }
            if sub.skip_shorts == true, sub.id != "link", v.duration > 0, v.duration <= shortSeconds { return .skippedShort }
            guard let track = v.track else { return .noText(title: title, reason: "没有字幕") }
            paragraphs = try await YouTube.captions(track.url, agent: v.agent)
            guard !paragraphs.isEmpty else { return .noText(title: title, reason: "字幕是空的") }
            duration = v.duration
            (lang, subKind) = (track.lang, track.kind)
            description = v.description
            if date.isEmpty { (date, at) = await YouTube.publishDate(e.id) }
        case "substack":
            guard let u = URLComponents(string: e.url), let host = u.host,
                  let api = URL(string: "https://\(host)/api/v1/posts/\(e.id)") else { return .noText(title: title, reason: "链接不对") }
            try NetGate.check()
            let (data, _) = try await URLSession.shared.data(from: api)
            let post = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            let base = URL(string: e.url) ?? URL(fileURLWithPath: "/")
            paragraphs = FeedRunner.paragraphs(html: post?["body_html"] as? String ?? "", base: base).map { (0, $0) }
            guard paragraphs.reduce(0, { $0 + $1.1.count }) >= FeedRunner.minBody else { return .noText(title: title, reason: "没有公开的文字稿") }
            lang = post?["language"] as? String ?? "en"
            sourceType = "substack"
        default:
            guard let text = try? await FeedRunner.body(e), !text.isEmpty else { return .noText(title: title, reason: "没有文字稿") }
            paragraphs = text.map { (0, $0) }
            sourceType = "rss"
        }
        // 源里没有发表日期：文件名和处理记录要一个日期，用处理那天，但不当发表时间写进文档
        let guessed = date.isEmpty
        if guessed {   // 跟别的日期一样取本机时区的那天；记了 publish_guessed，不会当成「最新一期」
            date = DocTime.day(.at(.now)).replacingOccurrences(of: "-", with: "")
        }
        let script: SpeechScript.Ask = { prompt, maxTokens, timeout in
            try await LLM.complete(prompt, config: config, maxTokens: maxTokens, timeout: timeout)
        }
        // 简讯：频道里的短视频（检查订阅时才算；单独贴的链接照常写小结）。只写整理稿，写不成就算这一期没做成
        if sub.id != "link", sourceType == nil, duration > 0, duration <= shortSeconds {
            var item = EpisodeItem(folder: sub.folder, id: e.id, title: title, url: e.url, duration: duration, date: date,
                                   sourceType: sourceType, subKind: subKind, lang: lang, paragraphs: paragraphs, summary: Summary())
            item.short = true
            (item.publishAt, item.publishGuessed) = (at, guessed)
            guard let speech = try await SpeechScript.generate(title: title, paragraphs: paragraphs, lang: lang, sourceType: sourceType, ask: script)
            else { return .noText(title: title, reason: "整理稿没写成") }
            item.speech = speech
            return .written(item)
        }
        let raw = try await LLM.complete(prompt(title: title, duration: duration, paragraphs: paragraphs, length: length),
                                         config: config, maxTokens: 8000, timeout: 600)
        var item = EpisodeItem(folder: sub.folder, id: e.id, title: title, url: e.url, duration: duration, date: date,
                               sourceType: sourceType, subKind: subKind, lang: lang, paragraphs: paragraphs, summary: parse(raw))
        (item.publishAt, item.publishGuessed) = (at, guessed)
        // 推测发言人（只有 YouTube 的节目；文章没有人在说话）。推测不出来就不分人，这一期照常存
        if sourceType == nil {
            let outcome = try await SpeakerLabels.label(
                title: title, paragraphs: paragraphs, description: description, showTitle: (sub.folder as NSString).lastPathComponent,
                hostName: sub.host_name ?? "", dialogue: sub.dialogue ?? (sub.id != "link"), ask: script)
            if case .labeled(let found) = outcome { item.speakers = found }
            item.speakerMissed = outcome.missed
        }
        do {
            // 整理稿写不成也不丢小结：这一期照样存，结束时告诉用户
            item.speech = try await SpeechScript.generate(title: title, paragraphs: paragraphs, lang: lang, sourceType: sourceType,
                                                          speakers: item.speakers, ask: script)
        } catch {
            if Task.isCancelled || error is CancellationError { throw error }
            item.speechError = error.localizedDescription
        }
        return .written(item)
    }

    /// 处理链接时放哪、新节目叫什么要看书架：新旧布局、已有的节目和订阅（取名规则 PathRules.showName 要它们当 taken）。
    /// 从 Vault 和订阅列表取（place），纯值，不碰界面
    struct LinkPlace: Sendable {
        var layered = false
        var showRels: [String] = []
        var subs: [(name: String, folder: String)] = []

        @MainActor
        static func of(vault: Vault, lib: LocalNotes) -> LinkPlace {
            LinkPlace(layered: PathRules.isLayered(paths: vault.tree.keys),
                      showRels: vault.library.shows.compactMap { PathRules.sparkRel($0.id) }.filter { !$0.isEmpty },
                      subs: FeedRunner.subscriptions(lib).map { (name: $0.name, folder: $0.folder) })
        }

        /// 已有节目文件夹（相对 Spark/）：ref 可以是路径（播客/Y）或老版存的名字。找不到返回 nil
        func existing(_ ref: String) -> String? {
            let r = PathRules.resolveShow(ref, existing: Set(showRels))
            return r.isEmpty ? nil : r
        }

        /// 新节目：按 §2.6 取名（去掉「 - Videos」，重名加「 Podcast」「 2」），新布局放进 播客/，老布局放在 Spark/ 下
        /// （不在老布局里建「播客」「会议」文件夹）。同一个原名上次定过的、文件夹还在，沿用（跟电脑 core/show_names 一样让取名幂等）
        func newShow(_ raw: String) -> (name: String, folder: String) {
            let table = UserDefaults.standard.dictionary(forKey: Self.namesKey) as? [String: String] ?? [:]
            let (layer, bare) = PathRules.splitLayer(raw)
            let raw = bare
            let key = PathRules.nameKey(raw)
            if let rel = table[key], showRels.contains(rel) { return ((rel as NSString).lastPathComponent, "Spark/" + rel) }
            let taken = PathRules.takenNames(showRels: showRels, subscriptions: subs)
            let chosen = PathRules.showName(raw, kind: "podcast", taken: Array(taken)) ?? raw
            let name = PathRules.sanitize(chosen)
            let folder = PathRules.newShowFolder(raw: (layer.flatMap { PathRules.containers.contains($0) ? $0 + "/" : nil } ?? "") + name,
                                                 contentType: "series", layered: layered)
            if name != PathRules.sanitize(raw) {
                var next = table
                next[key] = PathRules.sparkRel(folder)
                if next.count > 300 { next = Dictionary(uniqueKeysWithValues: Array(next).suffix(200)) }
                UserDefaults.standard.set(next, forKey: Self.namesKey)
            }
            return (name, folder)
        }
        private static let namesKey = "link.showNames"
    }

    /// 处理链接：单个视频，或者播放列表、频道。folder 是放到哪个已有节目（路径或名字），为空就用频道名新建一个节目文件夹
    /// （place 给出新旧布局和已有的名字，不给时按老布局、没有已有节目）。
    /// 播放列表、频道里没有标题的条目（YouTubeAccess.isUntitled）不列，untitled 是跳过了几个；单个视频照旧
    static func linkTarget(_ link: String, folder: String, place: LinkPlace = LinkPlace()) async throws -> (sub: Subscription, entries: [Feed.Entry], untitled: Int) {
        let hasList = URLComponents(string: link)?.queryItems?.contains { $0.name == "list" } ?? false
        var entries: [Feed.Entry]
        var untitled = 0
        if let id = YouTube.videoID(link), !hasList {
            entries = [Feed.Entry(id: id, title: id, url: "https://www.youtube.com/watch?v=\(id)", videoID: id)]
        } else {
            let feed = try await Feed.fetch(try await YouTube.feedURL(link), session: YouTube.session).filter { !$0.videoID.isEmpty }
            let titled = feed.filter { !YouTubeAccess.isUntitled($0.feedTitle) }
            untitled = feed.count - titled.count
            entries = titled.map { e in
                var e = e
                e.id = e.videoID
                e.title = stripHashtags(e.title)
                e.url = "https://www.youtube.com/watch?v=\(e.videoID)"
                return e
            }
        }
        guard let first = entries.first else {
            throw SparkError(untitled > 0 ? "这个链接里的视频都没有标题（可能是私享、已删除或还没公开的视频），没有可处理的" : "这个链接里没有找到视频")
        }
        let name: String, path: String
        if let rel = place.existing(folder) {
            (name, path) = ((rel as NSString).lastPathComponent, "Spark/" + rel)
        } else {
            let raw = folder.isEmpty ? try await YouTube.video(first.id, link: true, needTracks: false).author : folder
            (name, path) = place.newShow(raw)
        }
        let sub = Subscription(id: "link", name: name, url: link, kind: "podcast", source_type: "youtube", category: nil,
                               folder: path, ignored_ids: [])
        return (sub, entries, untitled)
    }
}

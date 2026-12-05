import Foundation

/// 笔记库里一个路径是什么、能做什么：只看路径字符串，不碰文件和界面。规则只写在这里，
/// Clips.isClip、Jottings.isJotting、DocEdit.annotatable、DocEdit.editable、Vault.canDelete 都转到这里。
/// tests/test_reader_features.py 用 swiftc 把它和 ReaderPlace、ReaderFeatures 一起单独编出来核对；
/// tests/test_jottings.py 编 Jottings.swift 时也带上它。
enum PathRules {
    // 文件夹。各处原来的常量（Clipper.folder、Clips.indexName、Jottings.folder、Library 的几个目录）
    // 跟这里的必须一样，test_reader_features.py 逐个核对
    static let clipFolder = "Spark/剪藏"
    static let paperFolder = "Spark/论文"
    /// 剪藏式文件夹：剪藏和论文，文件格式一样，各有自己的索引.md、attachments/、.renames.json（电脑 core/clips.CLIP_DIRS）
    static let clipFolders = [clipFolder, paperFolder]
    static let clipIndexName = "索引.md"
    static let jottingFolder = "Spark/笔记"
    static let sparkDir = "Spark/"
    /// 老布局里信息订阅的目录（新布局叫「信息」，见 trackNames、isTrackPath）。常量留着，跟 Library.trackDir 对着
    static let trackDir = "Spark/信息跟进/"
    static let reportsDir = "output/"
    static let reviewsDir = "output/复盘/"

    /// 剪藏式文档所在的文件夹：Spark/剪藏/ 或 Spark/论文/ 下直接的一篇 .md（索引、点开头的除外）；不是返回 nil
    /// （电脑 core/clips.clip_folder 同一条，tests/test_clip_paths.py 两边对一张表）
    static func clipFolderOf(_ path: String) -> String? {
        guard path.hasSuffix(".md") else { return nil }
        for folder in clipFolders where path.hasPrefix(folder + "/") {
            let rest = path.dropFirst(folder.count + 1)
            return !rest.contains("/") && rest != clipIndexName && !rest.hasPrefix(".") ? folder : nil
        }
        return nil
    }

    /// 剪藏式文档：剪藏和论文。只管剪藏式文件夹自己的规则：索引.md、存新的一篇时找不重名的文件名、
    /// 电脑上没有基准时直接覆盖、再交和换名字重交。改名、删除、编辑、图片这些按 isArticle
    static func isClip(_ path: String) -> Bool { clipFolderOf(path) != nil }

    static let trackBriefName = "简报"

    /// 信息文章：Spark/信息/<订阅>/（老名字 Spark/信息跟进/<订阅>/）下直接的一篇 .md，不含简报、<订阅>/<订阅>.md 总览页、点开头的、子文件夹里的
    /// （电脑 core/clips.is_feed_article 同一条，tests/test_article_paths.py 两边对一张表）
    static func isFeedArticle(_ path: String) -> Bool {
        let parts = path.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard parts.count == 4, isFeedFolder(parts[0..<3].joined(separator: "/")), parts[3].hasSuffix(".md"),
              !parts[3].hasPrefix("."), !path.contains("\\") else { return false }
        return parts[3] != parts[2] + ".md"
    }

    /// 一个订阅的文件夹：Spark/信息/<订阅>（老名字 Spark/信息跟进/<订阅>；不是简报、不点开头；电脑 core/clips._is_feed_folder）
    static func isFeedFolder(_ folder: String) -> Bool {
        let parts = folder.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        return parts.count == 3 && parts[0] == "Spark" && trackNames.contains(parts[1]) && !parts[2].isEmpty
            && parts[2] != trackBriefName && !parts[2].hasPrefix(".") && !folder.contains("\\")
    }

    /// 文章所在的文件夹：剪藏式文档（剪藏、论文）或信息文章（Spark/信息跟进/<订阅>）；都不是返回 nil
    /// （电脑 core/clips.article_folder 同一条）
    static func articleFolderOf(_ path: String) -> String? {
        if isFeedArticle(path) { return (path as NSString).deletingLastPathComponent }
        return clipFolderOf(path)
    }

    /// 文章：剪藏式文档或信息文章。改名、删除、图片、翻译、写摘要这些都按它
    static func isArticle(_ path: String) -> Bool { articleFolderOf(path) != nil }

    /// 论文：Spark/论文/ 下直接的一篇 .md。只用在要分开的地方：书架归属、种类名、索引标题、搜索和标签的类型
    static func isPaper(_ path: String) -> Bool { clipFolderOf(path) == paperFolder }

    /// 剪藏式文件夹的种类名（就是文件夹名）：剪藏、论文
    static func kindName(_ folder: String) -> String { (folder as NSString).lastPathComponent }

    /// 一篇文章的种类名（确认语、废纸篓里用）：剪藏、论文、文章（信息文章）；不是文章返回 nil
    static func articleKindName(_ path: String) -> String? {
        if isFeedArticle(path) { return "文章" }
        return clipFolderOf(path).map(kindName)
    }

    /// 文章文件夹 attachments/ 下的一张图：<文件夹>/attachments/<16 位十六进制>.jpg|png|gif|webp，
    /// 文件夹是剪藏式文件夹或一个订阅的文件夹（电脑 core/clips.image_key_ok_for）
    static func isClipImageKey(_ key: String) -> Bool {
        let marker = "/attachments/"
        guard let r = key.range(of: marker, options: .backwards) else { return false }
        let folder = String(key[..<r.lowerBound])
        guard clipFolders.contains(folder) || isFeedFolder(folder) else { return false }
        return isImageName(String(key[r.upperBound...]))
    }

    /// attachments/ 里一张图的文件名：<16 位十六进制>.jpg|png|gif|webp
    static func isImageName(_ name: String) -> Bool {
        let p = name.split(separator: ".", omittingEmptySubsequences: false)
        return p.count == 2 && p[0].count == 16 && p[0].allSatisfy { "0123456789abcdef".contains($0) }
            && ["jpg", "png", "gif", "webp"].contains(String(p[1]))
    }

    // MARK: 分层布局（镜像 core/layout.py；tests/test_layout_ios.py 两边对一张表）
    //
    // 两种布局都认：老布局 Spark/<节目>/、Spark/信息跟进/<订阅>/；新布局 Spark/会议/<会议>/、Spark/播客/<节目>/、Spark/信息/<订阅>/。
    // rel 都相对 Spark/、用「/」分隔、不带开头的「Spark/」（要从笔记库路径转过来用 sparkRel）。只看路径字符串，不读磁盘

    static let summitDir = "会议"
    static let seriesDir = "播客"
    static let containers = [summitDir, seriesDir]
    static let trackName = "信息"
    static let legacyTrackName = "信息跟进"
    static let trackNames = [trackName, legacyTrackName]
    /// Spark/保险箱/：加密文章（同 core/layout.VAULT_DIRNAME；docs/方案-保险箱.md §3.1）
    static let vaultDirName = "保险箱"
    /// 剪藏、论文、随手记、报告（Spark/报告/，docs/output目录整理方案.md §2.2）、保险箱（同 core/layout.OTHER_TOP_DIRS）。都不是节目
    static let otherTopDirs = ["剪藏", "论文", "笔记", "报告", vaultDirName]
    /// 不能当节目、订阅文件夹名的名字（core/layout.RESERVED_NAMES）
    static let reservedNames = containers + trackNames + otherTopDirs + [trackBriefName]
    static let videosSuffix = " - Videos"
    static let podcastSuffix = " Podcast"
    static let nameMax = 120
    static let maxNumber = 1000

    /// 笔记库相对路径「Spark/x/y」→「x/y」；不在 Spark/ 下返回 nil；「Spark」本身返回空串
    static func sparkRel(_ path: String) -> String? {
        let p = path.replacingOccurrences(of: "\\", with: "/").trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        if p == "Spark" { return "" }
        return p.hasPrefix("Spark/") ? String(p.dropFirst(6)) : nil
    }

    private static func segs(_ rel: String) -> [String] {
        rel.replacingOccurrences(of: "\\", with: "/").split(separator: "/").map(String.init)
    }

    /// 一个信息订阅的文件夹：<信息>/<订阅>（不是简报、不点开头），新老名字都认
    static func isTrackFolderRel(_ rel: String) -> Bool {
        let p = segs(rel)
        return p.count == 2 && trackNames.contains(p[0]) && p[1] != trackBriefName && !p[1].hasPrefix(".")
    }

    /// rel 落在哪一层（只看路径）：summit / series / track / other / legacy；Spark 本身、点开头的返回空串
    static func layerOf(_ rel: String) -> String {
        let p = segs(rel)
        guard let top = p.first, !top.hasPrefix(".") else { return "" }
        if top == summitDir { return "summit" }
        if top == seriesDir { return "series" }
        if trackNames.contains(top) { return "track" }
        if otherTopDirs.contains(top) { return "other" }
        return "legacy"
    }

    /// rel 属于哪个节目文件夹或信息订阅文件夹（相对 Spark/）：会议/X、播客/Y、信息/Z（或 信息跟进/Z），老布局是根目录的 X。
    /// 不属于任何一个（剪藏、论文、笔记、容器本身、点开头的）返回空串
    static func showOf(_ rel: String) -> String {
        let p = segs(rel)
        switch layerOf(rel) {
        case "summit", "series", "track": return p.count >= 2 && !p[1].hasPrefix(".") ? p[0] + "/" + p[1] : ""
        case "legacy": return p[0]
        default: return ""
        }
    }

    /// showOf 的最后一段（节目名、会议名、订阅名）；不属于节目返回空串
    static func showLabel(_ rel: String) -> String {
        showOf(rel).split(separator: "/").last.map(String.init) ?? ""
    }

    /// rel 本身就是一个节目文件夹（会议/X、播客/Y，或根目录老位置的 X）
    static func isShowFolder(_ rel: String) -> Bool {
        let p = segs(rel)
        switch layerOf(rel) {
        case "summit", "series": return p.count == 2 && !p[1].hasPrefix(".")
        case "legacy": return p.count == 1
        default: return false
        }
    }

    /// 书架上的一个文件夹（带 Spark/ 的路径）算什么：track（信息订阅，<信息>/<订阅>，含简报）、summit（会议/X）、series（播客/Y）、
    /// legacy（老布局根目录下的节目）；不是节目返回 nil：剪藏、论文、随手记、容器本身（会议、播客）、信息目录本身、点开头的、更深的子文件夹
    static func shelfKind(_ dir: String) -> String? {
        guard let rel = sparkRel(dir), !rel.isEmpty else { return nil }
        let p = segs(rel)
        let layer = layerOf(rel)
        switch layer {
        case "track", "summit", "series": return p.count == 2 && !p[1].hasPrefix(".") ? layer : nil
        case "legacy": return p.count == 1 ? layer : nil
        default: return nil
        }
    }

    /// 笔记库路径（带 Spark/）属于哪个节目文件夹、订阅文件夹：返回带 Spark/ 的路径；不属于返回 nil
    static func showFolderPath(_ path: String) -> String? {
        guard let rel = sparkRel(path) else { return nil }
        let s = showOf(rel)
        return s.isEmpty ? nil : "Spark/" + s
    }

    /// 是不是信息订阅目录下的路径（Spark/信息/…、Spark/信息跟进/…）
    static func isTrackPath(_ path: String) -> Bool {
        let p = segs(path)
        return p.count >= 2 && p[0] == "Spark" && trackNames.contains(p[1])
    }

    /// summit 还是 series：处理记录的 content_type 说了算；没写的，有 event_dates 算会议，别的算节目（core/layout.classify_show）
    static func classifyShow(contentType: String?, hasEventDates: Bool) -> String {
        if let ct = contentType, ct == "summit" || ct == "series" { return ct }
        return hasEventDates ? "summit" : "series"
    }

    /// 新布局下新节目放在哪个容器：summit → 会议，其它 → 播客
    static func defaultParent(_ contentType: String) -> String { contentType == "summit" ? summitDir : seriesDir }

    // MARK: 手机上的「读磁盘」：只看文件树里有哪些路径

    /// 新布局：Spark/会议/ 或 Spark/播客/ 下有文件（core/layout.is_layered 在手机上的写法；空文件夹树里没有）
    static func isLayered<S: Sequence>(paths: S) -> Bool where S.Element == String {
        paths.contains { $0.hasPrefix("Spark/会议/") || $0.hasPrefix("Spark/播客/") }
    }

    /// 这个库里信息订阅放在哪个目录名下（core/layout.track_dirname）：「信息」在用它，否则「信息跟进」在用它；
    /// 都不在时新布局用「信息」、老布局用「信息跟进」
    static func trackDirname<S: Sequence>(paths: S) -> String where S.Element == String {
        var layered = false
        var legacy = false
        for p in paths {
            if p.hasPrefix("Spark/信息/") { return trackName }
            if p.hasPrefix("Spark/信息跟进/") { legacy = true }
            if p.hasPrefix("Spark/会议/") || p.hasPrefix("Spark/播客/") { layered = true }
        }
        return legacy ? legacyTrackName : (layered ? trackName : legacyTrackName)
    }

    /// 新节目文件夹的位置（带 Spark/）：新布局按类型进 会议/ 或 播客/；老布局是 Spark/ 本身。name 是文件夹名
    static func newShowFolder(name: String, contentType: String, layered: Bool) -> String {
        layered ? "Spark/\(defaultParent(contentType))/\(name)" : "Spark/\(name)"
    }

    /// 留最后 keep 个（最新的）：actual_path 已处理记录按记下的先后截断
    static func trimNewest(_ ids: [String], keep: Int) -> [String] { ids.count > keep ? Array(ids.suffix(keep)) : ids }

    /// 书架上找不到的「播客/Y」「会议/X」「信息/Z」：第一段是层名，就取最后一段当节目名、层单独返回；不然整串当名字。
    /// 不让层名和节目名用空格连成一个文件夹（「播客 Y」）
    static func splitLayer(_ raw: String) -> (layer: String?, name: String) {
        let p = segs(raw)
        if p.count >= 2, let first = p.first, let last = p.last, containers.contains(first) || trackNames.contains(first) { return (first, last) }
        return (nil, raw)
    }

    /// 新节目放哪（带 Spark/）：raw 可以带层名（splitLayer）。新布局：层是 会议/播客 就保留，别的层放 播客/；老布局：Spark/<名字>
    static func newShowFolder(raw: String, contentType: String, layered: Bool) -> String {
        let (layer, name) = splitLayer(raw)
        let clean = sanitize(name)
        guard layered else { return "Spark/\(clean)" }
        if let layer, containers.contains(layer) { return "Spark/\(layer)/\(clean)" }
        return newShowFolder(name: clean, contentType: contentType, layered: true)
    }

    /// 找一个已有节目文件夹（相对 Spark/）：ref 可以是「播客/Y」「会议/X」，也可以只是一段名字（老版存的只有名字），
    /// 一段名字依次找 播客/、会议/、根目录老位置。existing：书架上已有的节目文件夹（相对 Spark/）。找不到返回空串
    static func resolveShow(_ ref: String, existing: Set<String>) -> String {
        let p = segs(ref)
        if p.isEmpty || p.contains(where: { $0 == "." || $0 == ".." || $0.hasPrefix(".") }) { return "" }
        if p.count == 2 { let rel = p.joined(separator: "/"); return isShowFolder(rel) && existing.contains(rel) ? rel : "" }
        guard p.count == 1, !reservedNames.contains(p[0]) else { return "" }
        for rel in ["\(seriesDir)/\(p[0])", "\(summitDir)/\(p[0])", p[0]] where existing.contains(rel) { return rel }
        return ""
    }

    // MARK: 取名（§2.6，core/layout.show_name）

    /// Python 的 str.isspace：Unicode 空白加 \x1c-\x1f
    private static func isSpace(_ u: Unicode.Scalar) -> Bool {
        u.properties.isWhitespace || (0x1c...0x1f).contains(u.value)
    }

    private static func stripped(_ s: [Unicode.Scalar], leading: Bool = true) -> [Unicode.Scalar] {
        var a = s[...]
        if leading { while let f = a.first, isSpace(f) { a = a.dropFirst() } }
        while let l = a.last, isSpace(l) { a = a.dropLast() }
        return Array(a)
    }

    private static func string(_ s: [Unicode.Scalar]) -> String {
        var v = String.UnicodeScalarView()
        v.append(contentsOf: s)
        return String(v)
    }

    /// core/filenames.sanitize_filename（maxlen 默认 120，按码点截断）
    static func sanitize(_ name: String, maxLength: Int = nameMax) -> String {
        var u = stripped(Array(name.isEmpty ? "untitled".unicodeScalars : name.unicodeScalars))
        let bad = Set("\\/:*?\"<>|".unicodeScalars)
        u = u.map { bad.contains($0) ? " " : $0 }
        var out: [Unicode.Scalar] = []
        var inSpace = false
        for c in u {
            if isSpace(c) { if !inSpace { out.append(" ") }; inSpace = true } else { out.append(c); inSpace = false }
        }
        out = stripped(out)
        while let f = out.first, f == "." || f == " " { out.removeFirst() }
        if out.isEmpty { out = Array("untitled".unicodeScalars) }
        return string(stripped(Array(out.prefix(maxLength)), leading: false))
    }

    /// 比较名字用：sanitize 清洗，NFC，不分大小写（core/layout.name_key）
    static func nameKey(_ name: String) -> String {
        let nfc = sanitize(name).precomposedStringWithCanonicalMapping
        return nfc.lowercased().replacingOccurrences(of: "ß", with: "ss")
    }

    /// base 接上 suffix：先把 base 截短给 suffix 留出位置（按码点）
    private static func suffixed(_ base: String, _ suffix: String) -> String {
        let room = max(0, nameMax - suffix.unicodeScalars.count)
        return string(stripped(Array(base.unicodeScalars.prefix(room)), leading: false)) + suffix
    }

    private static func numbered(_ base: String, _ suffix: String, _ keys: Set<String>) -> String? {
        for n in 2...maxNumber {
            let cand = suffixed(base, "\(suffix) \(n)")
            if !keys.contains(nameKey(cand)) { return cand }
        }
        return nil
    }

    /// 新订阅、新节目的名字。taken 是已有的名字（takenNames）。接到「 1000」还重名返回 nil（电脑上抛 ValueError）。
    /// kind：podcast / series（重名加「 Podcast」）、summit、track（只接「 2」「 3」）
    static func showName(_ raw: String, kind: String, taken: [String]) -> String? {
        let keys = Set(taken.filter { !$0.isEmpty }.map(nameKey))
        let text = stripped(Array(raw.unicodeScalars))
        let tail = Array(videosSuffix.unicodeScalars)
        let base = text.count > tail.count && Array(text.suffix(tail.count)) == tail
            ? stripped(Array(text.dropLast(tail.count)), leading: false) : []
        if base.isEmpty {
            let reserved = Set(reservedNames.map(nameKey))
            if reserved.contains(nameKey(raw)) { return numbered(sanitize(raw), "", keys.union(reserved)) }
            return raw
        }
        let baseText = string(base)
        if !keys.contains(nameKey(baseText)) { return baseText }
        let suffix = ["podcast", "series"].contains(kind) ? podcastSuffix : ""
        if !suffix.isEmpty, !keys.contains(nameKey(suffixed(baseText, suffix))) { return suffixed(baseText, suffix) }
        return numbered(baseText, suffix, keys)
    }

    /// 「已有的」名字（core/layout.taken_names）：保留名；订阅的 name 和 folder 最后一段；书架上的节目、订阅文件夹名。
    /// showRels：书架上节目、订阅文件夹（相对 Spark/，如「播客/X」「信息/Z」「老位置的 Y」）
    static func takenNames(showRels: [String], subscriptions: [(name: String, folder: String)]) -> Set<String> {
        var out = Set(reservedNames)
        for s in subscriptions {
            if !s.name.isEmpty { out.insert(s.name) }
            if let last = s.folder.split(separator: "/").last { out.insert(String(last)) }
        }
        for rel in showRels {
            let p = segs(rel)
            if p.count == 2, containers.contains(p[0]) || trackNames.contains(p[0]) { out.insert(p[1]) }
            else if p.count == 1, !reservedNames.contains(p[0]) { out.insert(p[0]) }
        }
        return out
    }

    /// 随手记：Spark/笔记/ 下直接的一篇 .md
    static func isJotting(_ path: String) -> Bool {
        guard path.hasPrefix(jottingFolder + "/"), path.hasSuffix(".md"), !path.contains("\\") else { return false }
        let rest = path.dropFirst(jottingFolder.count + 1)
        return !rest.isEmpty && !rest.contains("/") && !rest.hasPrefix(".")
    }

    /// 复盘（output/复盘/ 或 Spark/报告/复盘/ 下的 .md，含更深的）
    static func isReview(_ path: String) -> Bool {
        inReviewsDir(path) && path.hasSuffix(".md")
    }

    /// 能在手机上改名、删的：文章（剪藏、论文、信息文章）和复盘
    static func editable(_ path: String) -> Bool {
        isArticle(path) || isReview(path)
    }

    /// 能做笔记（划线、批注、读后感）的：笔记库 Spark/ 和 output/ 下所有给人读的 Markdown——剪藏、整理稿、
    /// 文字记录、信息跟进的原文、小结、会议资料、报告、复盘。新加的资料类型放在这两个目录下就自动能做笔记，
    /// 不用逐类开。剪藏索引、摘录、节目 / 会议文件夹的总览页这类生成的列表页除外。电脑上 core/annotations.annotatable 同一条规则
    static func annotatable(_ path: String) -> Bool {
        let parts = path.split(separator: "/", omittingEmptySubsequences: false).map(String.init)
        guard path.hasSuffix(".md"), parts.count >= 2, ["Spark", "output"].contains(parts[0]),
              !parts.contains(where: { $0.isEmpty || $0.hasPrefix(".") }) else { return false }
        let name = parts[parts.count - 1]
        if ["索引.md", "摘录.md"].contains(name) { return false }
        return !(parts.count >= 3 && name == parts[parts.count - 2] + ".md")
    }

    /// 手机上能删的：复盘（output/复盘/ 或 Spark/报告/复盘/ 下直接的一篇）、文章（剪藏、论文、信息文章）和随手记
    static func canDelete(_ path: String) -> Bool {
        if isArticle(path) || isJotting(path) { return true }
        return isShelfReview(path)
    }
}

// MARK: 报告（镜像 core/output_layout.py；docs/output目录整理方案.md §2、§4.3、§5.2；tests/test_output_layout_ios.py 两边对一张表）
//
// 两种布局都认（过渡期）：
//     老布局                                  新布局
//     output/<报告>、output/<文件夹>/          Spark/报告/洞察分析/<报告>、Spark/报告/洞察分析/<YYYYMMDD 主题>/
//     output/复盘/                            Spark/报告/复盘/
//     Spark/信息/简报/（或 信息跟进/简报/）     Spark/报告/简报/
// 新老判断：文件树里有 Spark/报告/.layout 才是新布局（空的、误建的 Spark/报告/ 不算；同电脑端第 2 批）。
// 写文件的地方按它选目录；书架上列的东西两种位置都认。路径都相对笔记库根目录、用「/」分隔。只看路径字符串，不读磁盘

extension PathRules {
    static let legacyReportsDirName = "output"
    static let reportsDirName = "报告"
    static let insightDirName = "洞察分析"
    static let briefDirName = trackBriefName      // 简报（同 core/output_layout.BRIEF_DIR）
    static let reviewDirName = "复盘"
    /// 新布局报告根（相对库根）
    static let reportsRel = "Spark/报告"
    /// 新布局的记号：文件树里有这个文件，才按新布局写
    static let reportsLayoutMarker = "Spark/报告/.layout"
    static let insightDirNew = "Spark/报告/洞察分析/"
    static let briefsDirNew = "Spark/报告/简报/"
    static let reviewsDirNew = "Spark/报告/复盘/"
    /// 两种布局的复盘目录（老的在前）
    static let reviewDirs = [reviewsDir, reviewsDirNew]
    /// 报告文件夹名的上限（字节）、重名接数字最多到几（同 core/output_layout.FOLDER_MAX_BYTES、MAX_NUMBER）
    static let reportFolderMaxBytes = 150
    static let reportFolderMaxNumber = 1000

    // MARK: 新老判断、目录

    /// 新布局：exists(Spark/报告/.layout) 为真。手机上按文件树查：{ tree[$0] != nil }
    static func isNewReportsLayout(_ exists: (String) -> Bool) -> Bool { exists(reportsLayoutMarker) }

    /// 报告根：新布局「Spark/报告」，老布局「output」
    static func reportsRoot(newLayout: Bool) -> String { newLayout ? reportsRel : legacyReportsDirName }

    /// 笔记洞察报告的上一级：新布局 Spark/报告/洞察分析，老布局 output 本身
    static func insightRoot(newLayout: Bool) -> String { newLayout ? "\(reportsRel)/\(insightDirName)" : legacyReportsDirName }

    /// 复盘目录：output/复盘 或 Spark/报告/复盘
    static func reviewDir(newLayout: Bool) -> String { "\(reportsRoot(newLayout: newLayout))/\(reviewDirName)" }

    /// 信息简报目录：新布局 Spark/报告/简报；老布局 Spark/<信息 或 信息跟进>/简报（trackDirname）
    static func briefDir(newLayout: Bool, trackDirname: String) -> String {
        newLayout ? "\(reportsRel)/\(briefDirName)" : "Spark/\(trackDirname)/\(briefDirName)"
    }

    /// path 在两种布局的复盘目录下（不看后缀）
    static func inReviewsDir(_ path: String) -> Bool { reviewDirs.contains { path.hasPrefix($0) } }

    // MARK: 只看路径的判断（两种布局都认；同 core/output_layout 的同名函数）

    private static func reportParts(_ rel: String) -> [String] {
        rel.precomposedStringWithCanonicalMapping.replacingOccurrences(of: "\\", with: "/").split(separator: "/").map(String.init)
    }

    /// rel 在报告根下：返回报告根下面的各段（可能为空，即报告根本身）；不在返回 nil。点开头的段不算
    private static func reportTail(_ rel: String) -> [String]? {
        let p = reportParts(rel)
        let tail: [String]
        if p.count >= 2, p[0] == "Spark", p[1] == reportsDirName { tail = Array(p.dropFirst(2)) }
        else if p.first == legacyReportsDirName { tail = Array(p.dropFirst()) }
        else { return nil }
        return tail.contains { $0.hasPrefix(".") } ? nil : tail
    }

    /// 信息简报（文件或子路径）：Spark/报告/简报/x，或老位置 Spark/信息/简报/x、Spark/信息跟进/简报/x。简报目录本身、点开头的不算
    static func isBrief(_ rel: String) -> Bool {
        let p = reportParts(rel)
        guard p.count >= 4, p[0] == "Spark", !p[3...].contains(where: { $0.hasPrefix(".") }) else { return false }
        return (p[1] == reportsDirName && p[2] == briefDirName) || (trackNames.contains(p[1]) && p[2] == trackBriefName)
    }

    /// 报告根下的东西是哪一类：brief、review、insight；不是报告返回空串。老布局 output/ 下除了 复盘/ 都算 insight；
    /// 新布局只认三个子目录里面的。根目录本身、子目录本身给空串
    static func reportKind(_ rel: String) -> String {
        if isBrief(rel) { return "brief" }
        guard let tail = reportTail(rel), let head = tail.first else { return "" }
        let new = reportParts(rel).first == "Spark"
        if head == reviewDirName { return tail.count >= 2 ? "review" : "" }
        if new { return head == insightDirName && tail.count >= 2 ? "insight" : "" }
        return "insight"
    }

    /// 洞察分析报告或复盘（简报不算）
    static func isReport(_ rel: String) -> Bool { ["insight", "review"].contains(reportKind(rel)) }

    /// rel 在报告根下（含根本身、含简报）：output/…、Spark/报告/…。点开头的不算
    static func isReportsPath(_ rel: String) -> Bool { reportTail(rel) != nil }

    /// 自己写的报告、复盘：不当讨论和出报告的材料（免得越滚越自我引用）。简报照旧当材料。
    /// 老布局 output/ 下的一律不当（含点开头的，同原来按文件夹排除）；新布局 Spark/报告/ 下除了简报都不当
    static func isOwnReport(_ path: String) -> Bool {
        let p = path.split(separator: "/").map(String.init)
        if p.first == legacyReportsDirName { return true }
        return p.count >= 2 && p[0] == "Spark" && p[1] == reportsDirName && !isBrief(path)
    }

    // MARK: 书架上列哪些

    /// 书架「报告」栏里的一篇报告（.md）。老布局：output/ 下直接的一篇、output/<文件夹>/技术洞察报告_*.md（同原来）；
    /// 新布局：Spark/报告/洞察分析/ 下两层（单篇、「YYYYMMDD 主题」文件夹里的）。文件夹里再往下的（来源材料副本）不列
    static func isShelfReport(_ path: String) -> Bool {
        guard path.hasSuffix(".md") else { return false }
        if path.hasPrefix(insightDirNew) {
            let rest = path.dropFirst(insightDirNew.count).split(separator: "/", omittingEmptySubsequences: false)
            return rest.count <= 2 && !rest.contains { $0.isEmpty || $0.hasPrefix(".") }
        }
        guard path.hasPrefix(reportsDir), !path.hasPrefix(reviewsDir) else { return false }
        let rest = path.dropFirst(reportsDir.count).split(separator: "/")
        return rest.count == 1 || (rest.count == 2 && rest[1].hasPrefix("技术洞察报告_") && !rest[0].hasPrefix("."))
    }

    /// 复盘页、书架上列的一篇复盘：两种布局复盘目录下直接的一篇 .md
    static func isShelfReview(_ path: String) -> Bool {
        guard path.hasSuffix(".md") else { return false }
        return reviewDirs.contains { path.hasPrefix($0) && !path.dropFirst($0.count).contains("/") }
    }

    /// 已有的报告文件夹名（Spark/报告/洞察分析/ 下一层的文件夹），给 reportFolderName 当 taken
    static func reportFolders<S: Sequence>(paths: S) -> [String] where S.Element == String {
        var out = Set<String>()
        for p in paths where p.hasPrefix(insightDirNew) {
            let rest = p.dropFirst(insightDirNew.count).split(separator: "/", omittingEmptySubsequences: false)
            if rest.count >= 2, !rest[0].isEmpty { out.insert(String(rest[0])) }
        }
        return out.sorted()
    }

    // MARK: 报告文件夹名「YYYYMMDD 主题」（core/output_layout.folder_name）

    /// 主题的清洗：NFC，去掉首尾空白，控制字符和 <>:"/\|?* 换成 _，再去掉首尾空格和点；清洗完是空串返回 nil
    static func cleanReportTopic(_ topic: String) -> String? {
        let u = stripped(Array(topic.precomposedStringWithCanonicalMapping.unicodeScalars))
        let bad = Set("<>:\"/\\|?*".unicodeScalars)
        let under: Unicode.Scalar = "_"
        var a = u.map { $0.value < 0x20 || bad.contains($0) ? under : $0 }[...]
        while let f = a.first, f == " " || f == "." { a = a.dropFirst() }
        while let l = a.last, l == " " || l == "." { a = a.dropLast() }
        return a.isEmpty ? nil : string(Array(a))
    }

    /// 8 位 YYYYMMDD，而且是存在的日期
    static func isDate8(_ s: String) -> Bool {
        guard s.utf8.count == 8, s.utf8.allSatisfy({ (48...57).contains($0) }),
              let y = Int(s.prefix(4)), let m = Int(s.dropFirst(4).prefix(2)), let d = Int(s.suffix(2)) else { return false }
        guard y >= 1, (1...12).contains(m), d >= 1 else { return false }
        let leap = (y % 4 == 0 && y % 100 != 0) || y % 400 == 0
        let days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
        return d <= days
    }

    /// 按字节截到 maxBytes 以内（一个码点一个码点去掉末尾），再去掉末尾的空格和点
    private static func cutBytes(_ name: String, _ maxBytes: Int) -> String {
        var u = Array(name.unicodeScalars), bytes = name.utf8.count
        while bytes > maxBytes, let last = u.popLast() { bytes -= String(last).utf8.count }
        while let l = u.last, l == " " || l == "." { u.removeLast() }
        return string(u)
    }

    /// 比较文件夹名：NFC、不分大小写
    private static func folderKey(_ name: String) -> String {
        name.precomposedStringWithCanonicalMapping.lowercased().replacingOccurrences(of: "ß", with: "ss")
    }

    /// 报告文件夹名「YYYYMMDD 主题」（日期后空一格）：主题按 cleanReportTopic 清洗，整个名字不超过 150 字节（超了截主题）；
    /// 跟 taken 重名（NFC、不分大小写）时接「 2」「 3」…。日期不对、主题清洗完是空、接到 1000 还重名：返回 nil（电脑上抛 ValueError）
    static func reportFolderName(date: String, topic: String, taken: [String] = []) -> String? {
        let day = date.trimmingCharacters(in: .whitespacesAndNewlines)
        guard isDate8(day), let clean = cleanReportTopic(topic) else { return nil }
        let base = cutBytes("\(day) \(clean)", reportFolderMaxBytes)
        let keys = Set(taken.map(folderKey))
        if !keys.contains(folderKey(base)) { return base }
        for n in 2...reportFolderMaxNumber {
            let suffix = " \(n)"
            let name = cutBytes(base, reportFolderMaxBytes - suffix.utf8.count) + suffix
            if !keys.contains(folderKey(name)) { return name }
        }
        return nil
    }
}

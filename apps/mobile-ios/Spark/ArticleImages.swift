import Foundation

/// 文章图片的延迟下载（剪藏、论文、信息文章同一套）：正文里的图一开始就写成 ![](attachments/<16 位十六进制>.ext)，
/// 远程地址不在文章里，在这篇所在文件夹的 .image-sources.json（{"version":1,"images":{"<名>":"https://…"}}）里。
/// 来源表只有电脑写（拿着锁合并各任务带来的地址），手机只读同步过来的那份，从不写、不改：同步会整份换掉手机上的这份。
/// 手机下到的图放进手机上的笔记库（Vault.addGenerated，电脑有了之前同步不清掉），再交一个 images 任务让电脑也下一份。
/// 这里只放纯规则（只依赖 PathRules 和 Foundation），tests/test_article_paths.py 用 swiftc 单独编出来核对
enum ArticleImages {
    static let sourcesName = ".image-sources.json"
    static let maxURLLength = 2000
    /// 一个 images 任务最多带几张（电脑 core/clips.MAX_IMAGES，多了整个任务被拒）
    static let maxPerTask = 80

    /// 文章文件夹的来源表在库里的路径；不是文章返回 nil
    static func sourcesPath(articlePath: String) -> String? {
        PathRules.articleFolderOf(articlePath).map { "\($0)/\(sourcesName)" }
    }

    /// 正文里引用的 attachments/ 图（相对文章文件夹，如 attachments/0123456789abcdef.png），按出现的先后，不重复。
    /// 只认合规的文件名（PathRules.isImageName）；地址可以写在尖括号里
    static func refs(_ text: String) -> [String] {
        let re = try! NSRegularExpression(pattern: #"!\[[^\]\n]*\]\(<?(attachments/[^)>\s]+)>?(?:\s+"[^"\n]*")?\)"#)
        let ns = text as NSString
        var out: [String] = []
        for m in re.matches(in: text, range: NSRange(location: 0, length: ns.length)) {
            let ref = ns.substring(with: m.range(at: 1))
            if PathRules.isImageName(String(ref.dropFirst("attachments/".count))), !out.contains(ref) { out.append(ref) }
        }
        return out
    }

    /// 读来源表：{文件名: 网址}。读不懂、version 不是 1 的当空表；键不合规、网址不是 http(s) 或太长的那一项丢掉
    static func sources(_ text: String?) -> [String: String] {
        guard let text, let obj = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any],
              (obj["version"] as? Int) == 1, let images = obj["images"] as? [String: Any] else { return [:] }
        var out: [String: String] = [:]
        for (k, v) in images {
            guard let url = v as? String, PathRules.isImageName(k), url.count <= maxURLLength,
                  url.hasPrefix("https://") || url.hasPrefix("http://"), !url.contains(where: { $0.isWhitespace }) else { continue }
            out[k] = url
        }
        return out
    }

    /// 要下的：引用了、exists 说库里（手机上、电脑的文件树里）都没有、来源表里有地址的图。键是相对文章文件夹的 attachments/<名>
    static func wanted(text: String, folder: String, table: [String: String], exists: (String) -> Bool) -> [String: String] {
        var out: [String: String] = [:]
        for ref in refs(text) where !exists("\(folder)/\(ref)") {
            if let url = table[String(ref.dropFirst("attachments/".count))] { out[ref] = url }
        }
        return out
    }
}

extension ArticleImages {
    /// 交给电脑的 images 任务做完以后，手机上这几张图要不要一直留着等电脑的文件树里出现（generatedPending）。
    /// tasks：{任务 id: (文章, 图片键)}；state：任务在电脑上怎么样了（done / failed / waiting，查不到是 nil）；
    /// onComputer：电脑的文件树里有没有这个路径（手机上删了、还没删完的算没有）。
    /// 任务结束了（不是 waiting）：电脑那边没有这篇文章了（删了），这几张图电脑不会再有，放手（之后同步按「电脑上没有」清掉，
    /// 不留永久的剩余）；文章还在的不放手（图被引用着，电脑那边可能没下成，手机这份留着）。返回（要放手的图, 结束了的任务）
    static func settled(tasks: [String: (article: String, keys: [String])], state: (String) -> String?,
                        onComputer: (String) -> Bool) -> (release: Set<String>, finished: Set<String>) {
        var release: Set<String> = [], finished: Set<String> = []
        for (id, t) in tasks where state(id) != "waiting" {
            finished.insert(id)
            if !onComputer(t.article) { release.formUnion(t.keys.filter { !onComputer($0) }) }
        }
        return (release, finished)
    }
}

extension Notification.Name {
    /// 手机上刚下好了文章里缺的图：页面上没显示出来的图再读一次
    static let articleImagesArrived = Notification.Name("spark.articleImagesArrived")
}

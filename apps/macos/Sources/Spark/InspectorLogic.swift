import Foundation

/// 检视栏的三页（设计文档 4.4）
enum InspectorTab: String, CaseIterable, Identifiable {
    case toc, marks, related
    var id: String { rawValue }

    var title: String {
        switch self {
        case .toc: return "目录"
        case .marks: return "批注"
        case .related: return "相关"
        }
    }
}

/// 阅读页上的一处划线，和它后面的批注（没有批注时 note 为空）
struct MarkEntry: Decodable, Identifiable, Hashable {
    /// 第几处（从 0 起，按文档顺序），也是页面里 data-spark-mark 的值，点了按它滚过去
    let index: Int
    let quote: String
    let note: String
    var id: Int { index }
}

/// /api/v1/related?path= 返回的一条
struct RelatedEntry: Decodable, Identifiable, Hashable {
    let path: String
    let reason: String
    var id: String { path }

    /// 列表里显示的名字：文件名去掉日期前缀和 .md
    var title: String { InspectorLogic.displayName(path) }
}

struct RelatedList: Decodable {
    let path: String
    let items: [RelatedEntry]
}

/// 检视栏的纯逻辑：从阅读页地址推出文件路径、解析页面交来的划线、相关文章的显示名。不依赖 SwiftUI。
enum InspectorLogic {
    /// 阅读页地址 /read/f/<相对 Spark/ 的路径> → 相对笔记库的路径 Spark/…；别的页面（节目总结、工具页）返回 nil
    static func docPath(fromReaderURL url: URL?) -> String? {
        guard let url else { return nil }
        let path = url.path   // 已经解码
        let prefix = "/read/f/"
        guard path.hasPrefix(prefix) else { return nil }
        let rel = String(path.dropFirst(prefix.count))
        guard !rel.isEmpty, rel.hasSuffix(".md"), !rel.split(separator: "/").contains("..") else { return nil }
        return "Spark/" + rel
    }

    /// Spark/… → 阅读页地址里的那一段（/read/f/…），给「相关」点开用
    static func readerPath(forDocPath path: String) -> String? {
        guard path.hasPrefix("Spark/"), path.hasSuffix(".md") else { return nil }
        return "read/f/" + path.dropFirst("Spark/".count)
    }

    /// 页面交来的 JSON 字符串 → 划线列表；坏的、空的给空列表
    static func parseMarks(_ json: String?) -> [MarkEntry] {
        guard let json, let data = json.data(using: .utf8),
              let list = try? JSONDecoder().decode([MarkEntry].self, from: data) else { return [] }
        return list.filter { !$0.quote.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    }

    /// 有批注的条数（检视栏顶上「批注」后面的数）
    static func noteCount(_ marks: [MarkEntry]) -> Int {
        marks.filter { !$0.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }.count
    }

    /// 「剪藏/20261201_AI 2027.md」→「AI 2027」：去掉文件夹、.md 和开头的 8 位日期加分隔符
    static func displayName(_ path: String) -> String {
        var name = (path as NSString).lastPathComponent
        if name.hasSuffix(".md") { name = String(name.dropLast(3)) }
        if let r = name.range(of: #"^\d{8}[ _-]+"#, options: .regularExpression) { name.removeSubrange(r) }
        return name.isEmpty ? path : name
    }

    /// 页面里收集划线和批注的脚本：相邻、中间没有字的几个 <mark> 算一处；批注号跟在哪处后面就算哪处的。
    /// 每处第一个 <mark> 记上 data-spark-mark，点检视栏里的条目按它滚过去。只读页面，不改内容
    static let collectScript = """
        (() => {
          const doc = document.querySelector('article.doc');
          if (!doc) return '[]';
          const out = [];
          let last = null;
          const between = (a, b) => { const r = document.createRange(); r.setStartAfter(a); r.setEndBefore(b); return r.toString(); };
          for (const el of doc.querySelectorAll('mark, .note-ref')) {
            if (el.matches('.note-ref')) {
              if (out.length) out[out.length - 1].note = el.dataset.text || '';
              continue;
            }
            if (last && between(last, el).trim() === '' && !out[out.length - 1].note) {
              out[out.length - 1].quote += el.textContent;
            } else {
              el.dataset.sparkMark = String(out.length);
              out.push({ index: out.length, quote: el.textContent, note: '' });
            }
            last = el;
          }
          return JSON.stringify(out);
        })()
        """

    static func scrollToMarkScript(_ index: Int) -> String {
        "document.querySelector('[data-spark-mark=\"\(index)\"]')?.scrollIntoView({block: 'center'})"
    }
}

/// ⌘= / ⌘- / ⌘0 改阅读设置里的字号：和「Aa」面板一样，读写阅读页的 window.SparkRead（static/common/read-prefs.js）
enum ReaderFontSize {
    /// step 为 0 时恢复默认（size 为 null，跟着阅读页的默认字号）
    static func script(step: Int) -> String {
        """
        (() => { const r = window.SparkRead; if (!r) return;
          const p = r.load();
          if (\(step) === 0) { p.size = null; }
          else { const cur = Number.isInteger(p.size) ? p.size : 2; p.size = Math.min(Math.max(cur + (\(step)), 0), r.SIZES.length - 1); }
          r.save(p); r.apply(p);
          if (p.size === null) document.documentElement.style.removeProperty('--fs'); })()
        """
    }
}

import Foundation

/// 云端阅读页里的划线标记脚本（M6）。只有字符串和拼接，不依赖 WebKit，单元测试用 JavaScriptCore 直接跑。
/// 规则：
/// - 用选中文字（quote）在渲染后的正文文字里搜，不依赖骨架下标对应 DOM。搜之前两边都做同一种折叠：
///   NFKC、转小写、只留字母和数字（跟服务端骨架一样）。
/// - 标记用 CSS Custom Highlight API。不支持就不标记，列表照常。
/// - 笔记里的文字一律当纯文本：只进 JSON 参数，不进 innerHTML；提示条用 textContent。
/// - 样式用构造的样式表（adoptedStyleSheets），不写内联样式，不放宽页面的 CSP。
enum CloudNotesScript {
    static let handlerName = "sparkNotesSel"

    /// 页面加载完（atDocumentEnd）注入一次。只定义 window.__sparkNotes，不动页面内容
    static let library = #"""
    (function () {
      if (window.__sparkNotes) return;
      var PAINT = { highlight: "spark-hl", note: "spark-note", people: "spark-people" };
      var state = { spans: {}, people: [], root: null, supported: false };

      // ---- 折叠：同服务端骨架（NFKC、小写、只留 L* 和 N*）。返回折叠后的字，和每个字在原文里的起止 ----
      function fold(s) {
        var t = "", a = [], b = [];
        var re = /\P{M}\p{M}*|\p{M}+/gu, m;
        while ((m = re.exec(s)) !== null) {
          var cl = m[0], from = m.index, to = from + cl.length;
          if (cl.length === 1) {
            var c = cl.charCodeAt(0);
            if (c < 128) {
              if (c >= 65 && c <= 90) c += 32;
              if ((c >= 48 && c <= 57) || (c >= 97 && c <= 122)) { t += String.fromCharCode(c); a.push(from); b.push(to); }
              continue;
            }
          }
          var cps = Array.from(cl.normalize("NFC"));
          for (var k = 0; k < cps.length; k++) {
            var f = cps[k].normalize("NFKC").toLowerCase();
            var chars = Array.from(f);
            for (var j = 0; j < chars.length; j++) {
              if (/[\p{L}\p{N}]/u.test(chars[j])) {
                for (var u = 0; u < chars[j].length; u++) { t += chars[j][u]; a.push(from); b.push(to); }
              }
            }
          }
        }
        return { t: t, a: a, b: b };
      }

      // ---- 在折叠后的整页文字里找：多处时取离 hint 最近的一处；len 是要标的折叠字数（默认等于搜的字数） ----
      function locate(hay, quote, hint, len) {
        var q = fold(String(quote == null ? "" : quote)).t;
        if (!q) return null;
        var best = -1, bestD = Infinity, at = hay.indexOf(q);
        while (at >= 0) {
          var d = (typeof hint === "number") ? Math.abs(at - hint) : at;
          if (d < bestD) { best = at; bestD = d; }
          if (typeof hint !== "number") break;
          at = hay.indexOf(q, at + 1);
        }
        if (best < 0) return null;
        var n = (typeof len === "number" && len > 0) ? len : q.length;
        return [best, Math.min(hay.length, best + n)];
      }

      // ---- 页面正文：article.doc 下的文字节点，折叠后连成一串 ----
      function collect(root) {
        var T = [], N = [], A = [], B = [];
        var w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
        var node;
        while ((node = w.nextNode())) {
          var p = node.parentElement;
          if (p && /^(SCRIPT|STYLE|NOSCRIPT)$/.test(p.tagName)) continue;
          var f = fold(node.data);
          for (var i = 0; i < f.t.length; i++) { N.push(node); A.push(f.a[i]); B.push(f.b[i]); }
          T.push(f.t);
        }
        return { t: T.join(""), n: N, a: A, b: B };
      }

      function toRange(doc, span) {
        var r = document.createRange();
        r.setStart(doc.n[span[0]], doc.a[span[0]]);
        r.setEnd(doc.n[span[1] - 1], doc.b[span[1] - 1]);
        return r;
      }

      // ---- 样式和提示条 ----
      var tip = null, styled = false;
      function style() {
        if (styled) return;
        styled = true;
        try {
          var css =
            "::highlight(spark-people){background-color:rgba(128,128,128,0.16);}" +
            "::highlight(spark-hl){background-color:rgba(255,200,0,0.42);}" +
            "::highlight(spark-note){background-color:rgba(10,132,255,0.24);text-decoration:underline;text-decoration-color:rgba(10,132,255,0.7);}" +
            "::highlight(spark-flash){background-color:rgba(255,120,0,0.45);}" +
            "#spark-notes-tip{position:fixed;z-index:2147483647;pointer-events:none;display:none;padding:2px 8px;border-radius:6px;font:12px -apple-system,sans-serif;background:rgba(40,40,40,0.9);color:#fff;}";
          var sh = new CSSStyleSheet();
          sh.replaceSync(css);
          document.adoptedStyleSheets = document.adoptedStyleSheets.concat([sh]);
        } catch (e) {}
      }
      function showTip(x, y, text) {
        if (!tip) { tip = document.createElement("div"); tip.id = "spark-notes-tip"; document.body.appendChild(tip); }
        tip.textContent = text;
        tip.style.display = "block";
        tip.style.left = Math.min(x + 12, window.innerWidth - 120) + "px";
        tip.style.top = (y + 16) + "px";
      }
      function hideTip() { if (tip) tip.style.display = "none"; }

      var pending = false, lastX = 0, lastY = 0;
      function onMove(e) {
        lastX = e.clientX; lastY = e.clientY;
        if (pending) return;
        pending = true;
        requestAnimationFrame(function () {
          pending = false;
          var hit = 0;
          for (var i = 0; i < state.people.length && !hit; i++) {
            var rects = state.people[i].range.getClientRects();
            for (var k = 0; k < rects.length; k++) {
              var r = rects[k];
              if (lastX >= r.left - 1 && lastX <= r.right + 1 && lastY >= r.top - 1 && lastY <= r.bottom + 1) { hit = state.people[i].n; break; }
            }
          }
          if (hit) showTip(lastX, lastY, hit + " 人划过"); else hideTip();
        });
      }

      function inRoot(node) {
        state.root = state.root || document.querySelector("article.doc");
        return !!(state.root && node && state.root.contains(node));
      }

      // ---- 对外接口 ----
      var S = {};
      S.fold = function (s) { return fold(s).t; };
      S.locate = locate;

      /// spec: {spans:[{id, paint:"highlight"|"note"|"people"|"none", quote, n, hint, len}]}
      S.apply = function (spec) {
        var found = [];
        state.spans = {}; state.people = [];
        state.root = document.querySelector("article.doc");
        state.supported = !!(window.CSS && CSS.highlights && window.Highlight);
        if (state.supported) { for (var k in PAINT) CSS.highlights.delete(PAINT[k]); }
        if (!state.root) return JSON.stringify({ supported: false, found: found });
        var doc = collect(state.root);
        var groups = { highlight: [], note: [], people: [] };
        var list = (spec && spec.spans) || [];
        for (var i = 0; i < list.length; i++) {
          var s = list[i];
          var span = locate(doc.t, s.quote, s.hint, s.len);
          if (!span || span[1] <= span[0]) continue;
          var range = toRange(doc, span);
          state.spans[s.id] = range;
          found.push(s.id);
          if (s.paint === "people") state.people.push({ range: range, n: s.n || 0 });
          if (groups[s.paint]) groups[s.paint].push(range);
        }
        if (state.supported) {
          style();
          var prio = { people: 0, highlight: 1, note: 2 };
          for (var g in groups) {
            if (!groups[g].length) continue;
            var h = new Highlight();
            for (var j = 0; j < groups[g].length; j++) h.add(groups[g][j]);
            h.priority = prio[g];
            CSS.highlights.set(PAINT[g], h);
          }
        }
        return JSON.stringify({ supported: state.supported, found: found });
      };

      /// 选中的文字和它前面的最多 400 个字（Swift 再取最后 40 个骨架字）。没选、选在正文外：null
      S.selection = function () {
        var sel = window.getSelection();
        if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return JSON.stringify(null);
        state.root = state.root || document.querySelector("article.doc");
        var r = sel.getRangeAt(0);
        if (!inRoot(r.startContainer) || !inRoot(r.endContainer)) return JSON.stringify(null);
        var text = sel.toString();
        var pre = document.createRange();
        pre.setStart(state.root, 0);
        pre.setEnd(r.startContainer, r.startOffset);
        return JSON.stringify({ text: text, before: pre.toString().slice(-400) });
      };

      S.clearSelection = function () { var s = window.getSelection(); if (s) s.removeAllRanges(); return true; };

      /// 滚到笔记在文中的位置。找得到返回 true，找不到什么都不做
      S.scrollTo = function (id) {
        var r = state.spans[id];
        if (!r) return false;
        var el = r.startContainer.nodeType === 1 ? r.startContainer : r.startContainer.parentElement;
        if (el && el.scrollIntoView) el.scrollIntoView({ block: "center", behavior: "smooth" });
        if (state.supported) {
          CSS.highlights.set("spark-flash", new Highlight(r));
          setTimeout(function () { CSS.highlights.delete("spark-flash"); }, 1200);
        }
        return true;
      };

      var timer = null, lastHas = null;
      function post() {
        var sel = window.getSelection();
        var has = !!(sel && sel.rangeCount > 0 && !sel.isCollapsed && inRoot(sel.getRangeAt(0).startContainer) && inRoot(sel.getRangeAt(0).endContainer));
        if (has === lastHas) return;
        lastHas = has;
        try { window.webkit.messageHandlers.sparkNotesSel.postMessage(has); } catch (e) {}
      }
      document.addEventListener("selectionchange", function () { clearTimeout(timer); timer = setTimeout(post, 80); });
      document.addEventListener("mousemove", onMove, { passive: true });
      document.addEventListener("mouseleave", hideTip);

      window.__sparkNotes = S;
    })();
    """#

    /// 调 window.__sparkNotes.<fn>(<json>)。参数走 JSON，字符串里的引号、反斜杠、换行、U+2028/2029 都转义，
    /// 笔记里的文字不会变成脚本。fn 只认固定的几个名字
    static func call(_ fn: String, _ arg: Any? = nil) -> String? {
        guard ["apply", "selection", "scrollTo", "clearSelection"].contains(fn) else { return nil }
        guard let arg else { return "window.__sparkNotes ? window.__sparkNotes.\(fn)() : null" }
        guard let json = jsonLiteral(arg) else { return nil }
        return "window.__sparkNotes ? window.__sparkNotes.\(fn)(\(json)) : null"
    }

    /// JSON 文本，可以直接放进 JS 源码当字面量
    static func jsonLiteral(_ value: Any) -> String? {
        guard JSONSerialization.isValidJSONObject(["v": value]),
              let d = try? JSONSerialization.data(withJSONObject: ["v": value], options: [.fragmentsAllowed]),
              let s = String(data: d, encoding: .utf8),
              s.hasPrefix("{\"v\":"), s.hasSuffix("}") else { return nil }
        let inner = String(s.dropFirst(5).dropLast())
        // JSON 里 U+2028/2029 不转义；旧的 JS 引擎把它们当换行，字符串里会断开。一律写成 \u 转义；"<" 也转义，免得以后有人把结果放进 HTML
        return inner
            .replacingOccurrences(of: "\u{2028}", with: "\\u2028")
            .replacingOccurrences(of: "\u{2029}", with: "\\u2029")
            .replacingOccurrences(of: "<", with: "\\u003c")
    }
}

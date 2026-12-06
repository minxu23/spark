"""手机端「云端」是底栏的独立页签（书架后面），不再是书架里的页签。

静态检查：MainTab.cloud = 4、旧数值不变；底栏顺序、云端页签只在设了服务器地址时有、存着云端但没地址时显示最新；
书架里没有云端；云端页的栏和「推荐功能还在做」；没有新的 http:// 字面量。
swiftc 编 CloudCore.swift（里面有 CloudKinds，iOS 和 Mac 共用）加 CloudViews.swift 里的 CloudTreeNode：种类 → 栏名、挑种类、存着的栏没了回到最新。
"""

import json
import re

from swift_probe import build, decl, needs_swiftc, swift_src

APP = swift_src("Spark/SparkApp.swift")
VIEWS = swift_src("Spark/CloudViews.swift")
LIB = swift_src("Spark/LibraryView.swift")
CORE = swift_src("Shared/CloudCore.swift")


def _block(src, header):
    return decl(src, header)


def test_main_tab_values():
    t = _block(APP, "enum MainTab")
    assert "static let latest = 0, library = 1, review = 2, settings = 3, cloud = 4" in t


def test_tab_bar_order_and_condition():
    body = _block(APP[APP.index("struct MainTabs"):], "var body: some View")
    order = [body.index(x) for x in ('Label("最新"', 'Label("书架"', 'Label("云端"', 'Label("复盘"', 'Label("设置"')]
    assert order == sorted(order)
    assert 'systemImage: "cloud"' in body and ".tag(MainTab.cloud)" in body
    # 云端页签包在 if cloudOn 里；cloudOn 看服务器地址
    i = body.index("if cloudOn {")
    assert i < body.index('Label("云端"') < body.index('Label("复盘"')
    assert "var cloudOn: Bool { cloud.endpoint != nil }" in APP
    assert "NavigationStack { CloudView() }" in body
    # 存的是云端但没有这个页签：显示最新
    assert "storedTab == MainTab.cloud && !cloudOn ? MainTab.latest : storedTab" in APP


def test_library_has_no_cloud():
    code = re.sub(r"//[^\n]*", "", LIB)
    for bad in ("CloudShelf", "cloudShown", "cloudTab", "CloudStore", "CloudSession", "CloudArticleRef", "CloudArticleView", "云端页签"):
        assert bad not in code, bad
    assert '(Self.vaultTab, "保险箱")' in LIB
    assert 'tabRaw == "cloud"' in LIB and "Category.clip.rawValue" in LIB     # 存着 cloud 的退回剪藏


def test_cloud_view_tabs_and_text():
    v = _block(VIEWS, "struct CloudView")
    for text in ("星标还在做", "稍后再读还在做", "广场还在做", "这里还没有内容"):
        assert text in v or text in VIEWS, text
    assert "推荐功能还在做" not in VIEWS and "用户推荐" not in VIEWS
    k = _block(CORE, "enum CloudKinds")
    assert '[(starred, "星标"), (later, "稍后再读"), (square, "广场")]' in k and '[(mine, "我的")]' in k
    assert '("papers", "论文"), ("meetings", "会议"), ("podcast", "播客"), ("track", "信息"), ("reports", "报告")' in k
    assert 'static var defaultTab: String { tab("papers") }' in k
    assert '@AppStorage("cloud.tab") private var tabRaw = CloudKinds.defaultTab' in v
    assert 'navigationTitle("云端")' in v and ".pageStyle()" in v and ".readableColumn()" in v and ".listStyle(.plain)" in v
    assert ".navigationDestination(for: CloudArticleRef.self) { CloudArticleView(ref: $0) }" in v
    assert ".sheet(item: $sheet) { CloudAuthSheet(mode: $0) }" in v and "sheet = .login" in v and "sheet = .register" in v
    assert "登录 Spark Cloud 后看公共内容" in v and "session.notice" in v
    assert len(re.findall(r"\.refreshable\s*\{", v)) == 1 and "store.reloadCatalog()" in v
    # 没登录没有栏；没有「最新」「关注」栏
    assert v.index("if !session.loggedIn") < v.index("SectionTabs(")
    assert '"最新"' not in k and '"关注"' not in k and '"推荐"' not in k


def test_manage_follows_sheet():
    v = _block(VIEWS, "struct CloudView")
    assert 'Button("管理关注")' in v and "placement: .topBarTrailing" in v and "if session.loggedIn" in v
    assert ".sheet(isPresented: $manageFollows) { CloudFollowSheet() }" in v
    f = _block(VIEWS, "struct CloudFollowSheet")
    assert "store.setFollow" in f and "服务器上还没有订阅" in f and "管理关注" in f


def test_mine_read_only():
    m = _block(VIEWS, "struct CloudMinePart")
    assert '"/private/tree"' in m and 'method: "GET"' in m
    art = VIEWS[VIEWS.index("struct CloudArticleView"):]
    assert '"/private/file"' in art and 'method: "GET"' in art
    code = re.sub(r"//[^\n]*", "", VIEWS)
    for bad in ('method: "PUT", path: "/private', 'method: "DELETE", path: "/private', 'method: "POST", path: "/private'):
        assert bad not in code
    assert len(re.findall(r"/private/", code)) == 2
    assert "if !loaded && error == nil { ProgressView()" in m                  # 取之前也要有一行，.task 才挂得上
    assert "enum CloudKinds" not in VIEWS and "import SwiftUI" not in CORE and "UIKit" not in decl(CORE, "enum CloudKinds")   # 栏的逻辑在 Shared（Mac 也用），Foundation only
    assert "priv: true" in VIEWS and "!priv" in art                          # 私有文件不取图


def test_tab_strip_scrolls():
    header = swift_src("Spark/PageHeader.swift")
    s = decl(header, "struct SectionTabs")
    assert "ScrollView(.horizontal" in s and "proxy.scrollTo(label, anchor: .center)" in s


def test_no_new_http_literals():
    for src in (APP, VIEWS, LIB):
        assert "http://" not in re.sub(r"//[^\n]*", "", src)


PROBE = r'''
import Foundation
let data = FileHandle.standardInput.readDataToEndOfFile()
let c = try! JSONSerialization.jsonObject(with: data) as! [String: Any]
let cat = (c["catalog"] as! [[String: Any]]).map { CloudCatalogItem(id: $0["id"] as! String, name: "", kind: $0["kind"] as! String, description: "", following: true, removed: false) }
let lat = (c["latest"] as! [[String: Any]]).map { CloudLatestItem(subID: $0["sub"] as! String, subName: "", kind: ($0["kind"] as? String) ?? "", title: $0["title"] as! String, date: "", path: $0["title"] as! String) }
var out: [String: Any] = [:]
out["labels"] = (c["labels"] as! [String]).map { CloudKinds.label($0) }
out["tabs"] = CloudKinds.tabs(cat).map { [$0.value, $0.label] }
for k in ["papers", "meetings", "podcast", "track", "reports", "other"] { out["items_" + k] = CloudKinds.items(lat, kind: k, catalog: cat).map(\.title) }
out["shown"] = (c["stored"] as! [String]).map { CloudKinds.shown($0, catalog: cat) }
out["default"] = CloudKinds.defaultTab
let paths = (c["paths"] as! [String])
func dump(_ n: [CloudTreeNode]) -> [Any] { n.map { [$0.name, $0.path, $0.children.map { dump($0) } as Any] as [Any] } }
out["tree"] = dump(CloudTreeNode.build(paths))
out["body_paths"] = CloudTreeNode.paths(Data((c["body"] as! String).utf8))
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


def _probe():
    src = "import Foundation\n\n" + decl(VIEWS, "struct CloudTreeNode") + "\n"
    import os, tempfile
    d = os.path.join(tempfile.gettempdir(), "spark_cloudkinds_src")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "CloudKinds.swift"), "w", encoding="utf-8") as f:
        f.write(src)
    from swift_probe import IOS
    return build("cloudkinds2", ["Shared/CloudCore.swift", os.path.relpath(os.path.join(d, "CloudKinds.swift"), IOS)], PROBE)


CAT = [{"id": "p1", "kind": "podcast"}, {"id": "t1", "kind": "track"}, {"id": "m1", "kind": "meetings"}, {"id": "r1", "kind": "papers"},
       {"id": "w1", "kind": "reports"}, {"id": "x1", "kind": "videos"}, {"id": "e", "kind": ""}]
LAT = [{"sub": "p1", "title": "a", "kind": "episode"}, {"sub": "t1", "title": "b", "kind": "article"}, {"sub": "zz", "title": "c"},
       {"sub": "m1", "title": "d", "kind": "meeting"}, {"sub": "r1", "title": "e", "kind": "paper"}, {"sub": "w1", "title": "f", "kind": "report"},
       {"sub": "x1", "title": "g", "kind": "weird"}, {"sub": "e", "title": "h"}]
TREE = ["Spark/笔记/读书/b.md", "Spark/笔记/a.md", "Spark/论文/p.md", "top.md"]


def _run(catalog, stored=(), labels=()):
    return _probe().run({"labels": list(labels), "catalog": catalog, "latest": LAT, "stored": list(stored), "paths": TREE,
                         "body": json.dumps({"files": [{"path": "A/b.md"}, {"path": "../x"}, {"path": ".h/y"}, {"nope": 1}]})})


@needs_swiftc
def test_kinds_logic():
    out = _run(CAT, stored=["kind:podcast", "kind:meetings", "kind:videos", "kind:other", "latest", "recommend", "follow", "kind:zzz", "mine", "square"],
               labels=["podcast", "episode", "track", "article", "papers", "paper", "meetings", "meeting", "reports", "report", "video", "weird"])
    assert out["labels"] == ["播客", "播客", "信息", "信息", "论文", "论文", "会议", "会议", "报告", "报告", "其他", "其他"]
    assert [t[1] for t in out["tabs"]] == ["星标", "稍后再读", "广场", "论文", "会议", "播客", "信息", "报告", "其他", "我的"]
    assert [t[0] for t in out["tabs"]][3:9] == ["kind:papers", "kind:meetings", "kind:podcast", "kind:track", "kind:reports", "kind:other"]
    assert not {"meetings", "papers", "reports", "videos", "最新", "关注", "推荐"} & {t[1] for t in out["tabs"]}
    assert out["items_podcast"] == ["a"] and out["items_track"] == ["b"] and out["items_meetings"] == ["d"]
    assert out["items_papers"] == ["e"] and out["items_reports"] == ["f"]
    assert out["items_other"] == ["g", "h"]                                  # 种类认不得的订阅（和没写种类的订阅）：一条不丢；找不到订阅的 c 只在公共最新里（没有最新栏了）
    assert out["default"] == "kind:papers"
    assert out["shown"] == ["kind:podcast", "kind:meetings", "kind:other", "kind:other", "kind:papers", "kind:papers", "kind:papers",
                            "kind:other", "mine", "square"]


@needs_swiftc
def test_no_other_tab_without_unknown_kind():
    out = _run([{"id": "p1", "kind": "podcast"}, {"id": "e", "kind": ""}], stored=["kind:videos", "kind:other", "kind:podcast", "latest"])
    assert [t[1] for t in out["tabs"]] == ["星标", "稍后再读", "广场", "论文", "会议", "播客", "信息", "报告", "我的"]
    assert out["shown"] == ["kind:papers", "kind:papers", "kind:podcast", "kind:papers"]      # 没有「其他」时退回论文
    assert out["items_papers"] == [] and out["items_meetings"] == []             # 认得的栏没内容也在，显示「这里还没有内容」


@needs_swiftc
def test_tree_build():
    out = _run(CAT)
    assert out["tree"] == [["Spark", "Spark", [["笔记", "Spark/笔记", [["读书", "Spark/笔记/读书", [["b.md", "Spark/笔记/读书/b.md", None]]],
                                                                       ["a.md", "Spark/笔记/a.md", None]]],
                                                ["论文", "Spark/论文", [["p.md", "Spark/论文/p.md", None]]]]],
                           ["top.md", "top.md", None]]
    assert out["body_paths"] == ["A/b.md"]                                    # 点开头、带 .. 的路径不要

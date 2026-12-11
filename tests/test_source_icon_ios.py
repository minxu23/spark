"""手机端来源图标（docs/规格-备注与智能助手.md §6.4、§10 I2；验收标准 C 章图标部分）。

- SourceIcon.swift 只用 Foundation、CryptoKit，用 swiftc 单独编出来跑：解析 /api/v1/sources、取图地址、
  缓存文件名、取舍（换图标重取、没有就删）；
- 文本检查：只给有 icon_v 的来源取图、书架三处行和节目页头用图标、没有图标不留空位、装饰性隐藏、出门不报错。
不联网。
"""

import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from swift_probe import build, needs_swiftc, swift_src  # noqa: E402

MAIN = r'''
import Foundation

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]

if let bodies = input["parse"] as? [String] {
    out["parse"] = bodies.map { b -> Any in
        guard let m = SourceIconCore.parse(Data(b.utf8)) else { return NSNull() }
        return m.mapValues { NSNumber(value: $0) }
    }
}
if let rels = input["query"] as? [[Any]] {
    out["query"] = rels.map { SourceIconCore.coverQuery(rel: $0[0] as! String, v: ($0[1] as! NSNumber).int64Value) }
}
if let rels = input["file"] as? [[Any]] {
    out["file"] = rels.map { SourceIconCore.fileName(rel: $0[0] as! String, v: ($0[1] as! NSNumber).int64Value) }
}
if let names = input["parseName"] as? [String] {
    out["parseName"] = names.map { n -> Any in
        guard let r = SourceIconCore.parseFileName(n) else { return NSNull() }
        return [r.prefix, NSNumber(value: r.v)]
    }
}
if let hex = input["png"] as? [String] {
    out["png"] = hex.map { h -> Bool in
        var d = Data(); var i = h.startIndex
        while i < h.endIndex { let j = h.index(i, offsetBy: 2); d.append(UInt8(h[i..<j], radix: 16)!); i = j }
        return SourceIconCore.isPNG(d)
    }
    out["big"] = SourceIconCore.isPNG(Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) + Data(count: SourceIconCore.maxBytes))
}
if let p = input["plan"] as? [String: Any] {
    let have = (p["have"] as! [String: NSNumber]).mapValues { $0.int64Value }
    let fresh = (p["fresh"] as! [String: NSNumber]).mapValues { $0.int64Value }
    let r = SourceIconCore.plan(have: have, fresh: fresh)
    out["plan"] = ["fetch": r.fetch, "drop": r.drop]
}
let data = try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
print(String(decoding: data, as: UTF8.self))
'''


def probe():
    return build("sourceicon", ["Spark/SourceIcon.swift"], MAIN)


PNG_HEAD = "89504e470d0a1a0a"


@needs_swiftc
def test_解析来源表只收带icon_v的行():
    rows = {"sources": [
        {"rel": "播客/A", "kind": "series", "cover": True, "icon_v": 1760000000123},
        {"rel": "播客/B", "kind": "series", "cover": True},                       # 抓来的封面，不是自选图标
        {"rel": "会议/C", "kind": "summit", "cover": True, "icon_v": 5},
        {"rel": "播客/D", "icon_v": True},                                         # 布尔不算
        {"rel": "播客/E", "icon_v": 1.5},                                          # 小数不算
        {"rel": "播客/F", "icon_v": -3},
        {"rel": "播客/G", "icon_v": "12"},
        {"rel": "", "icon_v": 9},
        {"icon_v": 9},
    ]}
    nfd = "播客/Café"            # NFD 写法的 é
    rows["sources"].append({"rel": nfd.replace("é", "é"), "icon_v": 7})
    bodies = [json.dumps(rows, ensure_ascii=False), json.dumps({"sources": []}), "{}", "not json", "[]",
              json.dumps({"sources": "x"})]
    got = probe().run({"parse": bodies})["parse"]
    assert got[0] == {"播客/A": 1760000000123, "会议/C": 5, "播客/Café": 7}
    assert got[1] == {}                    # 形状对、没有自选图标：空表（要清掉旧的）
    assert got[2] is None and got[3] is None and got[4] is None and got[5] is None   # 看不懂：保留旧缓存


@needs_swiftc
def test_取图地址带rel和v():
    got = probe().run({"query": [["播客/Lex Fridman", 1760000000123], ["会议/A&B=1", 5]]})["query"]
    assert got[0] == "rel=%E6%92%AD%E5%AE%A2/Lex%20Fridman&v=1760000000123"
    assert got[1] == "rel=%E4%BC%9A%E8%AE%AE/A%26B%3D1&v=5"


@needs_swiftc
def test_缓存文件名含icon_v且NFC和NFD同名():
    rel = "播客/Café"
    p = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:20]
    a, b, c = probe().run({"file": [[rel, 3], [rel.replace("é", "é"), 3], [rel, 4]]})["file"]
    assert a == f"{p}-3.png" and b == a and c == f"{p}-4.png"
    names = [a, "x.png", f"{p}-0.png", f"{p}-3.jpg", "short-3.png", f"{p}-abc.png"]
    got = probe().run({"parseName": names})["parseName"]
    assert got[0] == [p, 3]
    assert all(g is None for g in got[1:])


@needs_swiftc
def test_只收PNG且不超256KB():
    r = probe().run({"png": [PNG_HEAD + "00", PNG_HEAD, "ffd8ffe000", ""]})
    assert r["png"] == [True, False, False, False]
    assert r["big"] is False


@needs_swiftc
def test_换了icon_v重取_服务端没有了就删_没变不动():
    r = probe().run({"plan": {"have": {"a": 1, "b": 2, "c": 3}, "fresh": {"a": 1, "b": 5, "d": 9}}})["plan"]
    assert r == {"fetch": ["b", "d"], "drop": ["c"]}
    r = probe().run({"plan": {"have": {}, "fresh": {}}})["plan"]
    assert r == {"fetch": [], "drop": []}


# ---- 文本检查 ----

def _store():
    return swift_src("Spark/SourceIconView.swift")


def test_只取有自选图标的来源_走现有设备入口():
    s = _store()
    assert 'ServerPairing.load()' in s and 'ServerClient(link, preferred: ServerPairing.lastHost)' in s
    assert '"/api/v1/sources"' in s and '"/api/v1/sources/cover"' in s
    assert "SourceIconCore.coverQuery(rel: rel, v: v)" in s          # 取图带 v
    assert "SourceIconCore.plan(have: versions, fresh: fresh)" in s  # 只取 fresh 里有 icon_v 的
    # 没有别处自己拼 /api/v1/sources：不给所有来源补封面
    for f in ("Spark/LibraryView.swift", "Spark/LatestView.swift", "Spark/Library.swift"):
        assert "sources/cover" not in swift_src(f)


def test_连不上用缓存不报错():
    s = _store()
    body = s[s.index("func refresh("):]
    body = body[:body.index("\n    }\n}")]
    # 请求失败、状态码不对、响应看不懂都直接 return / continue，不写任何错误提示
    assert "try? await client.send(\"GET\", \"/api/v1/sources\"" in body
    assert "lastError" not in body and "throw" not in body and "alert" not in body.lower()
    assert "versions[rel] = nil" in body       # 只有拿到有效响应才删
    assert body.index("SourceIconCore.parse(resp.body)") < body.index("versions[rel] = nil")
    assert "minGap" in s                       # 两次联网之间有间隔


def test_视图装饰性隐藏_随字号放大_没图不画():
    s = _store()
    view = s[s.index("struct SourceIconView"):]
    assert ".accessibilityHidden(true)" in view
    assert "@ScaledMetric" in view
    assert "if let ui = store.image(rel)" in view


def test_书架三处行和节目页头用图标_没有图标不留空位():
    lib = swift_src("Spark/LibraryView.swift")
    assert lib.count("if icons.has(s.rel) { SourceIconView(rel: s.rel) }") == 3     # 播客、会议、信息
    assert "if !isBriefs, icons.has(show.rel) { SourceIconView(rel: show.rel, size: 56)" in lib
    assert "SourceIconView(" not in lib.replace("if icons.has(s.rel) { SourceIconView(rel: s.rel) }", "") \
        .replace("SourceIconView(rel: show.rel, size: 56)", "")
    assert "await icons.refresh()" in lib


def test_缓存在Application_Support_且文件名含icon_v():
    s = _store()
    assert 'appending(path: "source-icons"' in s and "applicationSupportDirectory" in s
    assert "SourceIconCore.fileName(rel: rel, v: v)" in s
    assert "removeFiles(prefix: SourceIconCore.prefix(rel), keep: name)" in s     # 换图后删旧文件
    assert re.search(r"isExcludedFromBackup\s*=\s*true", s)

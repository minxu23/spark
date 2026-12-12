"""手机、Mac 共用的公共文章笔记客户端（apps/mobile-ios/Shared/PublicSkeleton.swift、CloudCore.swift、CloudClient.swift）。

规格：docs/云端规格/v0.7-社交与数据主权.md 第三节；服务端 cloud/api/public_notes.py、cloud/accounts/public_notes.py。
- 静态：Swift 拼的路径、方法、字段名，跟服务端路由、返回字典的键逐个对上；服务端会返回的错误码都有中文文字；
  不碰 PUT /public-notes/highlights（批 8）。服务端改名后这里先红，两端不会静默失配。
- 对照：起真实服务端（夹具同 tests/test_cloud_public_notes.py），录下返回体交给 swiftc 编出来的探针解析；
  Swift 算出的骨架长度、sha 跟服务端 view 里报的一样；Swift 拼的请求原样打给真实服务端，状态码对。
行为细节（骨架 11 组用例、定位、分页）在 apps/macos/Tests/SparkTests/PublicSkeletonTests.swift、CloudNotesTests.swift（swift test）。
不联网。
"""

import json
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from swift_probe import build, decl, needs_swiftc, swift_src  # noqa: E402
from tests.test_cloud_public_notes import A, B, BODY, DOC, QUOTE, C, _fast_hash, env  # noqa: E402,F401

CORE = swift_src("Shared/CloudCore.swift")
CLIENT = swift_src("Shared/CloudClient.swift")
SKEL = swift_src("Shared/PublicSkeleton.swift")
API_PY = (ROOT / "cloud" / "api" / "public_notes.py").read_text(encoding="utf-8")
NOTES_PY = (ROOT / "cloud" / "accounts" / "public_notes.py").read_text(encoding="utf-8")


def pyfn(src: str, start: str) -> str:
    """Python 源里从 start（如 "def view("）到下一个顶层 def 之前。"""
    i = src.index(start)
    j = src.find("\ndef ", i + 1)
    return src[i:j if j != -1 else len(src)]


# ---------------------------------------------------------------- 静态

def test_静态_路径和方法跟服务端路由一致():
    routes = set(re.findall(r'@bp\.route\("([^"]+)", methods=\["([A-Z]+)"\]', API_PY))
    assert ("/public-notes", "GET") in routes and ("/public-notes", "POST") in routes
    assert ("/public-notes/<note_id>", "PUT") in routes and ("/public-notes/<note_id>", "DELETE") in routes
    assert ("/public-notes/mine", "GET") in routes
    assert ("/account/social", "GET") in routes and ("/account/social", "PUT") in routes
    for fn, method, path in [("static func publicNotes(", "GET", '"/public-notes"'),
                             ("static func publicNoteCreate(", "POST", '"/public-notes"'),
                             ("static func publicNotesMine(", "GET", '"/public-notes/mine"'),
                             ("static func socialGet(", "GET", '"/account/social"'),
                             ("static func socialSet(", "PUT", '"/account/social"')]:
        body = decl(CORE, fn)
        assert f'method: "{method}", path: {path}' in body, fn
    assert 'method: "PUT", path: "/public-notes/" + id' in decl(CORE, "static func publicNoteUpdate(")
    assert 'method: "DELETE", path: "/public-notes/" + id' in decl(CORE, "static func publicNoteDelete(")
    # 查询参数、请求体字段名：服务端用 request.args / data.get 取的那几个
    assert 'query: [("path", path)]' in decl(CORE, "static func publicNotes(")
    assert '[("before", $0)]' in decl(CORE, "static func publicNotesMine(")
    assert 'request.args.get("before")' in API_PY and 'request.args.getlist("path")' in API_PY
    create = decl(CORE, "static func publicNoteCreate(")
    for key in ("path", "kind", "quote", "before", "text"):
        assert f'data.get("{key}")' in API_PY
        assert f'body["{key}"]' in create or f'"{key}": ' in create
    upd = decl(CORE, "static func publicNoteUpdate(")
    assert 'data.get("text")' in API_PY and 'data.get("visibility")' in API_PY
    assert 'body["text"]' in upd and 'body["visibility"]' in upd
    assert 'data.get("count_highlights")' in API_PY and '["count_highlights": countHighlights]' in decl(CORE, "static func socialSet(")


def test_静态_返回体字段名跟服务端字典的键一致():
    mine_keys = set(re.findall(r'"(\w+)": r\["', pyfn(NOTES_PY, "def _mine_dict(")))
    mine_keys |= {"stale"}
    parse = decl(CORE, "private static func myNote(")
    for k in mine_keys:
        assert f'"{k}"' in parse or k == "updated_at" and 'x["updated_at"]' in parse, k
    view = pyfn(NOTES_PY, "def view(")
    for k in ("sha", "skeleton", "people", "mine", "others", "length", "start", "end", "people", "text", "nickname", "published_at"):
        assert f'"{k}"' in view, k
    swift_view = decl(CORE, "static func notesView(")
    for k in ("sha", "skeleton", "length", "people", "mine", "others", "start", "end", "text", "nickname", "published_at", "id", "kind", "quote"):
        assert f'"{k}"' in swift_view, k
    page = pyfn(NOTES_PY, "def mine_page(")
    swift_page = decl(CORE, "static func notesMine(")
    for k in ("entries", "next", "id", "path", "kind", "quote", "text", "visibility", "updated_at"):
        assert f'"{k}"' in page and f'"{k}"' in swift_page, k
    assert '"count_highlights"' in decl(CORE, "static func social(")


def test_静态_服务端会回的错误码都有中文文字():
    codes = set(re.findall(r'(?:_bad|NoteError)\((?:\d+, )?"(\w+)"', NOTES_PY))
    codes |= set(re.findall(r'ApiError\(\d+, "(\w+)"', API_PY))
    codes |= {"rate_limited"}
    assert {"quote_not_found", "ambiguous_quote", "quote_too_short", "highlight_stays_private", "nickname_required",
            "reflection_exists", "too_many_notes", "text_too_long", "quote_too_long"} <= codes
    # 这些走通用文案、不在 byCode 里加专门文字
    generic = {"bad_request", "not_found", "rate_limited", "text_too_long"}
    table = decl(CORE, "static let byCode")
    for code in sorted(codes - generic):
        assert f'"{code}":' in table, code
    assert 'code == "text_too_long"' in CORE and 'status == 429' in CORE


def test_静态_骨架代码的要点跟服务端一致():
    py = (ROOT / "cloud" / "public" / "skeleton.py").read_text(encoding="utf-8")
    assert re.search(r"MIN_LEN = 2\b", py) and "static let minLength = 2" in SKEL
    assert re.search(r"MAX_SNIPPET = 200\b", py) and "static let maxSnippet = 200" in SKEL
    assert re.search(r"QUOTE_MAX = 500\b", NOTES_PY) and "static let quoteMax = 500" in SKEL
    assert re.search(r"BEFORE_KEEP = 40\b", NOTES_PY) and "static let beforeKeep = 40" in SKEL
    assert "NOTE_MAX = 2000" in NOTES_PY and "REFLECTION_MAX = 10000" in NOTES_PY and "noteMax = 2000" in SKEL
    assert "hashlib.sha256(s.text.encode(\"utf-8\")).hexdigest()" in NOTES_PY
    assert "SHA256.hash(data: Data(text.utf8))" in SKEL                  # 同样是骨架文本的 UTF-8
    assert "precomposedStringWithCompatibilityMapping" in SKEL and "precomposedStringWithCanonicalMapping" in SKEL
    # 11 个正则加文件头的正则，一个不少：Python 里的模式串逐个出现在 Swift 里
    assert r'---[ \t]*\n.*?\n---[ \t]*(?:\n|$)' in py and r'---[ \t]*\n.*?\n---[ \t]*(?:\n|$)' in SKEL
    for name in ("_FENCE", "_IMAGE", "_REF_DEF", "_FOOT_MARK", "_WIKI", "_LINK", "_REF_LINK", "_CALLOUT", "_TAG", "_ENTITY", "_LIST_NUM"):
        m = re.search(rf'^{name} = re\.compile\(r"(.*?)"(?:, re\.[A-Z]+)*\)(?:\s+#.*)?$', py, re.M)
        assert m, name
        assert m.group(1) in SKEL, name
    # 字母数字用通用类别，不用 CharacterSet.alphanumerics
    assert "generalCategory" in SKEL and "alphanumerics" not in SKEL


def test_静态_不做个人版上行():
    # PUT /public-notes/highlights 是 v0.8 批 8
    assert 'path: "/public-notes/highlights"' not in CORE + CLIENT
    assert "/highlights" not in CORE.split("// MARK: 公共文章上的批注和")[1]


def test_静态_笔记原文和令牌不进日志_不落盘():
    seg = CLIENT.split("// MARK: 公共文章上的批注和")[1]
    for bad in ("print(", "NSLog", "os_log", "Logger(", "UserDefaults", ".write(to", "FileManager", "CloudCache"):
        assert bad not in seg, bad
        assert bad not in SKEL, bad
    core_seg = CORE.split("// MARK: 公共文章上的批注和")[1]
    for bad in ("print(", "NSLog", "UserDefaults"):
        assert bad not in core_seg
    # 令牌只在请求头：新增的请求拼装都经 make(…, token:)
    for fn in ("publicNotes(", "publicNoteCreate(", "publicNoteUpdate(", "publicNoteDelete(", "publicNotesMine(", "socialGet(", "socialSet("):
        assert "token: token" in decl(CORE, f"static func {fn}"), fn


def test_静态_PublicSkeleton不依赖别的Cloud文件():
    # SparkShare 目标和 swiftc 单独编译都要能带上它
    assert re.findall(r"^import (\w+)", SKEL, re.M) == ["CryptoKit", "Foundation"]
    for name in ("CloudSession", "CloudError", "CloudRequest", "CloudParse", "Fixture."):
        assert name not in SKEL, name


def test_静态_Mac的符号链接():
    link = ROOT / "apps" / "macos" / "Sources" / "Spark" / "PublicSkeleton.swift"
    assert link.is_symlink()
    assert (link.parent / link.readlink()).resolve() == (ROOT / "apps/mobile-ios/Shared/PublicSkeleton.swift").resolve()


# ---------------------------------------------------------------- 对照真实服务端

MAIN = r'''
import Foundation

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
func kind(_ e: Error) -> String {
    if let e = e as? CloudError, case .badResponse = e { return "badResponse" }
    return "other"
}

if let v = input["view"] as? String {
    do {
        let x = try CloudParse.notesView(Data(v.utf8))
        out["view"] = [
            "sha": x.sha, "length": x.skeleton.length, "skSha": x.skeleton.sha,
            "people": x.people.map { ["start": $0.start, "end": $0.end, "people": $0.people, "text": $0.text] as [String: Any] },
            "mine": x.mine.map { ["id": $0.id, "kind": $0.kind, "quote": $0.quote, "start": $0.start ?? -1, "end": $0.end ?? -1, "text": $0.text,
                                  "visibility": $0.visibility, "stale": $0.stale, "updated": $0.updatedAt] as [String: Any] },
            "others": x.others.map { ["id": $0.id, "nickname": $0.nickname, "kind": $0.kind, "quote": $0.quote, "start": $0.start ?? -1,
                                      "end": $0.end ?? -1, "text": $0.text, "published": $0.publishedAt] as [String: Any] },
        ] as [String: Any]
    } catch { out["view"] = ["error": kind(error)] }
}
if let v = input["note"] as? String {
    do { let n = try CloudParse.myNote(Data(v.utf8)); out["note"] = ["id": n.id, "kind": n.kind, "start": n.start ?? -1, "text": n.text, "visibility": n.visibility] as [String: Any] }
    catch { out["note"] = ["error": kind(error)] }
}
if let v = input["mine"] as? String {
    do {
        let p = try CloudParse.notesMine(Data(v.utf8))
        out["mine"] = ["next": p.next ?? "", "entries": p.entries.map { ["id": $0.id, "path": $0.path, "kind": $0.kind, "quote": $0.quote, "text": $0.text,
                                                                        "visibility": $0.visibility, "updated": $0.updatedAt] as [String: Any] }] as [String: Any]
    } catch { out["mine"] = ["error": kind(error)] }
}
if let v = input["social"] as? String {
    do { out["social"] = try CloudParse.social(Data(v.utf8)) } catch { out["social"] = "error" }
}
if let md = input["md"] as? String {
    let sk = PublicSkeleton.build(md)
    out["skeleton"] = ["length": sk.count, "sha": sk.sha, "text": sk.text]
    var hits: [[String: Any]] = []
    for q in input["quotes"] as? [[String: String]] ?? [] {
        let r = PublicSkeleton.locate(quote: q["quote"] ?? "", before: q["before"] ?? "", in: sk)
        switch r {
        case .found(let s, let e): hits.append(["start": s, "end": e, "snippet": sk.snippet(s, e)])
        default: hits.append(["code": r.errorCode ?? ""])
        }
    }
    out["locate"] = hits
}
if input["requests"] as? Bool == true {
    let ep = CloudEndpoint(host: "cloud.example.com", port: nil)
    let path = input["path"] as! String
    let id = input["id"] as? String ?? ""
    func spec(_ s: CloudRequestSpec) -> [String: Any] {
        let comps = URLComponents(url: s.url, resolvingAgainstBaseURL: false)!
        return ["method": s.method, "path": comps.path, "query": comps.queryItems?.map { [$0.name, $0.value ?? ""] } ?? [],
                "body": s.body.map { String(decoding: $0, as: UTF8.self) } ?? ""]
    }
    out["requests"] = [
        spec(try! CloudRequest.publicNotes(ep, path: path, token: "T")),
        spec(try! CloudRequest.publicNoteCreate(ep, path: path, kind: .note, quote: input["quote"] as? String, before: nil, text: "探针批注", token: "T")),
        spec(try! CloudRequest.publicNoteUpdate(ep, id: id, text: nil, visibility: "public", token: "T")),
        spec(try! CloudRequest.publicNotesMine(ep, before: nil, token: "T")),
        spec(try! CloudRequest.socialGet(ep, token: "T")),
        spec(try! CloudRequest.socialSet(ep, countHighlights: true, token: "T")),
        spec(try! CloudRequest.publicNoteDelete(ep, id: id, token: "T")),
    ] as [Any]
}
let data = try! JSONSerialization.data(withJSONObject: out)
print(String(decoding: data, as: UTF8.self))
'''


@pytest.fixture(scope="module")
def probe():
    return build("cloud_notes", ["Shared/CloudCore.swift", "Shared/PublicSkeleton.swift"], MAIN)


def _call(env, who, method, path, **kw):
    return env["c"].call(method, "/api/v1" + path, token=env["t"][who], **kw)


@needs_swiftc
def test_真实返回体_Swift解析的字段逐个对上_骨架长度和sha一致(env, probe):
    for who in (B, C):
        assert _call(env, who, "PUT", "/account/social", body={"count_highlights": True}).status_code == 200
        assert _call(env, who, "POST", "/public-notes", body={"path": DOC, "kind": "highlight", "quote": QUOTE}).status_code == 201
    pub = _call(env, B, "POST", "/public-notes", body={"path": DOC, "kind": "note", "quote": "第二段说的是别的事情", "text": "乙的批注"}).get_json()
    assert _call(env, B, "PUT", f"/public-notes/{pub['id']}", body={"visibility": "public"}).status_code == 200
    _call(env, B, "POST", "/public-notes", body={"path": DOC, "kind": "reflection", "text": "乙的读后感"})
    rid = _call(env, B, "GET", "/public-notes", query={"path": DOC}).get_json()["mine"]
    for m in rid:
        if m["kind"] == "reflection":
            _call(env, B, "PUT", f"/public-notes/{m['id']}", body={"visibility": "public"})
    first = _call(env, A, "POST", "/public-notes", body={"path": DOC, "kind": "note", "quote": QUOTE, "text": "甲的批注"})
    assert first.status_code == 201
    _call(env, A, "POST", "/public-notes", body={"path": DOC, "kind": "reflection", "text": "甲的读后感"})
    view = _call(env, A, "GET", "/public-notes", query={"path": DOC})
    page = _call(env, A, "GET", "/public-notes/mine")
    social = _call(env, A, "GET", "/account/social")
    out = probe.run({"view": view.get_data(as_text=True), "note": first.get_data(as_text=True), "mine": page.get_data(as_text=True),
                     "social": social.get_data(as_text=True), "md": BODY,
                     "quotes": [{"quote": QUOTE, "before": ""}, {"quote": "重复的一句", "before": ""}, {"quote": "重复的一句", "before": "中间隔着别的话"},
                                {"quote": "没有这句", "before": ""}, {"quote": "字", "before": ""}]})
    want = view.get_json()
    got = out["view"]
    assert got["sha"] == want["sha"]
    assert (got["length"], got["skSha"]) == (want["skeleton"]["length"], want["skeleton"]["sha"])
    assert (out["skeleton"]["length"], out["skeleton"]["sha"]) == (want["skeleton"]["length"], want["skeleton"]["sha"])   # Swift 自己算的骨架
    assert got["people"] == want["people"] and want["people"], "两个别的账号划过同一段，应该有人数区间"
    assert got["people"][0]["people"] == 2
    assert [m["id"] for m in got["mine"]] == [m["id"] for m in want["mine"]] and len(want["mine"]) == 2
    for g, w in zip(got["mine"], want["mine"]):
        assert g["kind"] == w["kind"] and g["quote"] == (w["quote"] or "") and g["text"] == w["text"]
        assert g["start"] == (-1 if w["start"] is None else w["start"]) and g["stale"] is w["stale"] and g["updated"] == w["updated_at"]
    assert [o["nickname"] for o in got["others"]] == [o["nickname"] for o in want["others"]] and len(want["others"]) == 2
    for g, w in zip(got["others"], want["others"]):
        assert g["id"] == w["id"] and g["text"] == w["text"] and g["published"] == w["published_at"]
        assert g["start"] == (-1 if w["start"] is None else w["start"])
    assert out["note"]["id"] == first.get_json()["id"] and out["note"]["visibility"] == "private"
    want_page = page.get_json()
    assert [e["id"] for e in out["mine"]["entries"]] == [e["id"] for e in want_page["entries"]]
    assert out["mine"]["next"] == (want_page["next"] or "")
    assert out["social"] is True or out["social"] == 1
    # 定位：Swift 的结果跟服务端的 locate 一致（服务端新建时就是这个结果）
    s = _skeleton(BODY)
    loc = out["locate"]
    a, b = s.locate(QUOTE)
    assert loc[0] == {"start": a, "end": b, "snippet": s.snippet(a, b)}
    assert loc[1] == {"code": "ambiguous_quote"}
    a, b = s.locate("重复的一句", "中间隔着别的话")
    assert loc[2]["start"] == a and loc[2]["end"] == b
    assert loc[3] == {"code": "quote_not_found"} and loc[4] == {"code": "quote_too_short"}


def _skeleton(md):
    from cloud.public import skeleton as sk
    built = sk.build(md)

    class S:
        text = built.text

        @staticmethod
        def locate(q, before=""):
            return sk.locate(built.text, q, before)

        @staticmethod
        def snippet(a, b):
            return built.snippet(a, b)
    return S


@needs_swiftc
def test_Swift拼的请求_真实服务端都认(env, probe):
    made = _call(env, A, "POST", "/public-notes", body={"path": DOC, "kind": "highlight", "quote": QUOTE}).get_json()
    reqs = probe.run({"requests": True, "path": DOC, "quote": QUOTE, "id": made["id"]})["requests"]
    expected = [200, 201, 200, 200, 200, 200, 204]
    c = env["c"]
    for r, want in zip(reqs, expected):
        assert r["path"].startswith("/api/v1/")
        kw = {"token": env["t"][A]}
        if r["query"]:
            kw["query"] = {k: v for k, v in r["query"]}
        if r["body"]:
            kw["body"] = json.loads(r["body"])
        resp = c.call(r["method"], r["path"], **kw)
        # 更新可见范围：划线不能公开 → 409。它证明路径、字段名都被服务端认了，只是业务上拒
        if r["method"] == "PUT" and r["path"].startswith("/api/v1/public-notes/"):
            assert resp.status_code == 409 and resp.get_json()["error"]["code"] == "highlight_stays_private"
            continue
        assert resp.status_code == want, (r["method"], r["path"], resp.status_code, resp.get_data(as_text=True)[:200])

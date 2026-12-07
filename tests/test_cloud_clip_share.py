"""手机、Mac 共用的剪藏「推荐到广场」准备（apps/mobile-ios/Shared/CloudShare.swift）跟 Python 对表。
- 去笔记：tests/fixtures/strip_notes_cases.json 逐条对 expected；另有用例表里没有的写法（CRLF、U+2028、表情组合、
  组合符号、文件头在文件末尾、读后感在末尾……），Swift 的结果直接跟 core.annotations.strip_notes 比（在 Python 里比，
  不用 Swift 的 ==：它按字形等价比，é 和 e+◌́ 会算一样）。
- notes_left、is_stub、原链接（cloud/public/square_clips.link_of）、正文引用的图片（IMAGE_REF_RE）同样逐个比。
- 挑图：先后、张数、单张、总大小上限，文件头跟扩展名（filetypes.magic_ok）。
不联网、不碰 ~/.spark 和真实笔记库。
"""
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from swift_probe import build, needs_swiftc  # noqa: E402
from core import annotations  # noqa: E402
from cloud.api import filetypes  # noqa: E402
from cloud.public import square_clips as store  # noqa: E402
from tests.test_cloud_recommend import world  # noqa: E402,F401  三人都设了昵称的云端接口夹具

pytestmark = [needs_swiftc]

CASES = json.loads((ROOT / "tests/fixtures/strip_notes_cases.json").read_text(encoding="utf-8"))["cases"]

MAIN = r'''
import Foundation
struct CloudFormError: Error { let text: String; init(_ t: String) { text = t } }
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
out["texts"] = (input["texts"] as? [String] ?? []).map { t -> [String: Any] in
    var r: [String: Any] = ["strip": CloudShare.stripNotes(t), "left": CloudShare.notesLeft(t), "stub": CloudShare.isStub(t),
                            "link": CloudShare.link(t) ?? "", "images": CloudShare.imageNames(t), "front": CloudShare.shareFront(t)]
    do { let p = try CloudShare.prepare(t); r["prepare"] = ["markdown": p.markdown, "images": p.imageNames] }
    catch let e as CloudFormError { r["prepare"] = ["error": e.text] } catch { r["prepare"] = ["error": "?"] }
    return r
}
if let pk = input["pick"] as? [String: Any] {
    let names = pk["names"] as! [String]
    let files = pk["files"] as! [String: [String: Any]]      // 名字 → {head: 十六进制文件头, size}
    let sem = DispatchSemaphore(value: 0)
    Task {
        let p = await CloudShare.pick(names) { n in
            guard let f = files[n] else { return nil }
            var d = Data(stride(from: 0, to: (f["head"] as! String).count, by: 2).map { i -> UInt8 in
                let s = f["head"] as! String; let a = s.index(s.startIndex, offsetBy: i)
                return UInt8(s[a..<s.index(a, offsetBy: 2)], radix: 16)! })
            let size = f["size"] as! Int
            if d.count < size { d.append(Data(count: size - d.count)) }
            return d
        }
        out["pick"] = ["images": p.images.map { ["name": $0.name, "sha256": $0.sha256, "size": $0.size] },
                       "tooBig": p.tooBig, "tooMany": p.tooMany, "missing": p.missing, "leftOut": p.leftOut ?? ""]
        sem.signal()
    }
    sem.wait()
}
FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]))
'''


@pytest.fixture(scope="module")
def probe():
    return build("cloud_clip_share", ["Shared/CloudShare.swift"], MAIN)


def _swift(probe, texts):
    return probe.run({"texts": texts})["texts"]


def _py_images(md):
    out = []
    for n in store.IMAGE_REF_RE.findall(md):
        if n not in out:
            out.append(n)
    return out


def test_用例表_Swift逐条等于expected(probe):
    got = _swift(probe, [c["input"] for c in CASES])
    for c, g in zip(CASES, got):
        assert g["strip"] == c["expected"], c["name"]
        left = g["left"]
        want_left = annotations.notes_left(c["input"])
        assert left == want_left, c["name"]
    # expected 本身：服务端检查通过（server_rejects 的除外，那几条只剩 raw_line）
    exp = _swift(probe, [c["expected"] for c in CASES])
    for c, g in zip(CASES, exp):
        assert g["left"] == annotations.notes_left(c["expected"]), c["name"]
        assert g["left"] == (["raw_line"] if c.get("server_rejects") else []), c["name"]


EXTRA = [
    "---\r\ntitle: a\r\nurl: https://a.example/x\r\n---\r\n正文 ==划==[^note-1]\r\n\r\n[^note-1]: x\r\n",
    "正文 ==划线==\n## 读后感\n\n感想\n",
    "前 ==👨‍👩‍👧 家庭== 和 `👩‍💻==x==` 后[^note-1]\n\n[^note-1]: 批\n",
    "- 备注：é\n正文 ==é==\n",
    "---\ntitle: x\nurl: https://a.example/x\n---",
    "正文\n\n## 读后感",
    "---\ntitle: x\nstub: true\nsource: https://a.example/\n---\n正文\n",
    '---\ntitle: "a\\u0301"\nurl: "https://a.example/p?q=1"\ntags: [x]\n- y\n---\n正文 ![](attachments/0123456789abcdef.png) '
    "![](attachments/0123456789abcdef.png)\n```\n![](attachments/fedcba9876543210.webp)\n```\n",
    "---\ntitle: t\n- ́x\nfoo: 1\n  cont\nsource: http://b.example/\n---\nbody\n",
    "~~~~\n```\n==a==\n~~~\n~~~~~\n==b==\n",
    "一\n- 备注：x\n二\n## 节\n- 备注：留\n",
    "==　==\n",
    "---\nurl: https://a.example/x\x1ctitle: y\n---\nb\n",
    "---\nsource: HTTPS://A.example/x\n---\nb ![](attachments/00000000000000aa.gif x)\n",
    "## 以前的划线\n\n- ==旧==\n\n# 大标题\n\n正文 ==留下==\n\n## 读后感\n想法\n## 下一节\n内容\n",
    "```\n𝒳==\n```\n==y==\n\n[^note-2]: 定义\n\n\n后面\n",
    "---\ntitle: 只有标题\n---\n\n\n",
    "---\nsource: https://\nurl: ftp://a.example/\n---\n正文\n",
    "---\nurl: https://a.example/ x\nsource: https://b.example/y\n---\n正文 `[^note-1]`\n```\n[^note-3]: 代码里的\n```\n",
    "\r",
    "",
]


def test_用例表以外的写法_Swift跟Python逐个一样(probe):
    got = _swift(probe, EXTRA)
    for t, g in zip(EXTRA, got):
        assert g["strip"] == annotations.strip_notes(t), repr(t)
        assert g["left"] == annotations.notes_left(t), repr(t)
        assert g["stub"] == annotations.is_stub(t), repr(t)
        assert g["front"] == annotations.share_front(t), repr(t)
        assert g["link"] == store.link_of(t), repr(t)
        assert g["images"] == _py_images(t), repr(t)


def test_推荐前检查_跟服务端clean_markdown的判断一致(probe):
    texts = EXTRA + [c["input"] for c in CASES]
    got = _swift(probe, texts)
    for t, g in zip(texts, got):
        norm = t.replace("\r\n", "\n").replace("\r", "\n")
        prep = g["prepare"]
        if annotations.is_stub(norm):
            assert prep == {"error": "这篇还没抓到正文，不能推荐"}, repr(t)
            continue
        md = annotations.strip_notes(norm)
        try:
            server = store.clean_markdown(md)
        except store.ClipError as e:
            assert "error" in prep, (repr(t), e.code)
            continue
        assert "error" not in prep, (repr(t), prep)
        assert prep["markdown"] == md == server, repr(t)
        assert prep["images"] == _py_images(md), repr(t)


def test_代码块里有读后感标题_本地就说服务器不收(probe):
    c = next(c for c in CASES if c.get("server_rejects"))
    t = "---\nurl: https://a.example/x\n---\n" + c["input"]
    g = _swift(probe, [t])[0]
    assert "代码块里" in g["prepare"]["error"]
    with pytest.raises(store.ClipError) as e:
        store.clean_markdown(annotations.strip_notes(t))
    assert e.value.code == "has_notes"


PNG = "89504e470d0a1a0a"
JPG = "ffd8ffe0"
GIF = "474946383961"
WEBP = "52494646000000005745425000"
MB = 1024 * 1024


def _name(i, ext):
    return f"{i:016x}.{ext}"


def test_挑图_先后_上限_跳过大的接着看后面的(probe):
    names = [_name(1, "png"), _name(2, "jpg"), _name(3, "gif"), _name(4, "webp"), _name(5, "png"), _name(6, "jpg"), _name(7, "png")]
    files = {
        names[0]: {"head": PNG, "size": 100},
        names[1]: {"head": JPG, "size": 20 * MB + 1},          # 单张超了：跳过
        names[2]: {"head": GIF, "size": 30},
        names[3]: {"head": WEBP, "size": 40},
        names[4]: {"head": JPG, "size": 50},                   # 扩展名 png、内容是 jpg：不带
        # names[5] 本机没有
        names[6]: {"head": PNG, "size": 60},
    }
    out = probe.run({"pick": {"names": names, "files": files}})["pick"]
    assert [i["name"] for i in out["images"]] == [names[0], names[2], names[3], names[6]]
    assert [i["size"] for i in out["images"]] == [100, 30, 40, 60]
    assert all(len(i["sha256"]) == 64 and i["sha256"] == i["sha256"].lower() for i in out["images"])
    assert out["tooBig"] == 1 and out["missing"] == 2
    assert out["leftOut"] == "1 张图太大没带上，2 张图本机没有，没带上"
    # 服务端认这份清单（引用了、不重复、sha 格式对）
    md = "---\nurl: https://a.example/x\n---\n" + "".join(f"![](attachments/{n})\n" for n in names)
    assert store.clean_images(out["images"], md) == out["images"]


def test_挑图_总大小和张数上限(probe):
    names = [_name(i, "png") for i in range(1, 5)]
    files = {n: {"head": PNG, "size": 19 * MB} for n in names}
    files[names[3]] = {"head": PNG, "size": 5 * MB}
    out = probe.run({"pick": {"names": names, "files": files}})["pick"]
    assert [i["name"] for i in out["images"]] == [names[0], names[1], names[3]]      # 第三张让总数过 50 MB，跳过；第四张小，带上
    assert out["tooBig"] == 1 and out["leftOut"] == "1 张图太大没带上"
    names = [_name(i, "gif") for i in range(1, 33)]
    out = probe.run({"pick": {"names": names, "files": {n: {"head": GIF, "size": 10} for n in names}}})["pick"]
    assert len(out["images"]) == 30 and out["tooBig"] == 0 and out["leftOut"] == "2 张图超出 30 张的上限，没带上"


def test_文件头判断跟服务端magic_ok一样(probe):
    heads = {"png": PNG, "jpg": JPG, "gif": GIF, "webp": WEBP}
    names, files, want = [], {}, []
    k = 1
    for ext in heads:
        for kind, head in heads.items():
            n = _name(k, ext)
            k += 1
            names.append(n)
            files[n] = {"head": head, "size": 16}
            data = bytes.fromhex(head) + b"\0" * (16 - len(bytes.fromhex(head)))
            if filetypes.magic_ok(n, data):
                want.append(n)
    out = probe.run({"pick": {"names": names, "files": files}})["pick"]
    assert [i["name"] for i in out["images"]] == want and len(want) == 4


# ---------------------------------------------------------------- Mac 读原文：本机阅读服务 /f/<路径>?raw=1

@pytest.fixture
def read_client(tmp_path, monkeypatch):
    import shutil
    v = tmp_path / "vault"
    shutil.copytree(ROOT / "apps/mobile-ios/dev/fixture-vault", v)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    from apps.read import server
    server.app.config["TESTING"] = True
    return server.app.test_client(), v


def test_阅读服务_raw等于1给原文_路径检查照旧(read_client):
    from urllib.parse import quote
    c, v = read_client
    clip = next((v / "Spark/剪藏").glob("2026*.md"))
    rel = "剪藏/" + clip.name
    r = c.get("/f/" + quote(rel) + "?raw=1")
    assert r.status_code == 200 and r.mimetype == "text/markdown"
    assert r.get_data() == clip.read_bytes()
    assert "<html" in c.get("/f/" + quote(rel)).get_data(as_text=True).lower()        # 不带 raw 照旧是阅读页
    img = next((v / "Spark/剪藏/attachments").iterdir())
    assert c.get("/f/" + quote("剪藏/attachments/" + img.name)).get_data() == img.read_bytes()
    assert c.get("/f/" + quote("../outside.md") + "?raw=1").status_code == 404
    vault_md = next((v / "Spark/保险箱").rglob("*.md"), None)
    if vault_md is not None:
        assert c.get("/f/" + quote(str(vault_md.relative_to(v / "Spark"))) + "?raw=1").status_code == 404
    assert c.get("/f/" + quote("剪藏/.hidden.md") + "?raw=1").status_code == 404


# ---------------------------------------------------------------- 对照：Swift 拼的三步请求打给真实接口

CLIP_MAIN = r'''
import Foundation
struct CloudFormError: Error { let text: String; init(_ t: String) { text = t } }
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
var out: [String: Any] = [:]
let ep: CloudEndpoint = { if case .success(let e) = CloudAddress.normalize(input["address"] as! String) { return e }; fatalError() }()
let tok = input["token"] as? String ?? ""
func dump(_ s: CloudRequestSpec) -> [String: Any] {
    ["url": s.url.absoluteString, "method": s.method, "headers": s.headers, "timeout": s.timeout ?? 0,
     "body": s.body?.base64EncodedString() ?? ""]
}
let files = (input["files"] as? [String: String] ?? [:]).mapValues { Data(base64Encoded: $0)! }
if let text = input["text"] as? String {
    let p = try! CloudShare.prepare(text)
    let sem = DispatchSemaphore(value: 0)
    Task {
        let picked = await CloudShare.pick(p.imageNames) { files[$0] }
        out["leftOut"] = picked.leftOut ?? ""
        out["create"] = dump(try! CloudRequest.createClip(ep, markdown: p.markdown, note: "值得一读",
                                                          images: picked.images.map { ($0.name, $0.sha256, $0.size) }, token: tok))
        sem.signal()
    }
    sem.wait()
}
if let b = input["draft"] as? String {
    let d = try! CloudParse.clipDraft(Data(b.utf8))
    out["draft"] = ["id": d.id, "path": d.path, "need": d.need, "existing": d.existing]
    out["puts"] = d.need.map { dump(try! CloudRequest.putClipImage(ep, id: d.id, name: $0, data: files[$0]!, contentType: CloudShare.contentType($0), token: tok)) }
    out["publish"] = dump(try! CloudRequest.publishClip(ep, id: d.id, token: tok))
}
if let b = input["published"] as? String {
    let r = try! CloudParse.clipPublished(Data(b.utf8))
    out["published"] = ["path": r.path, "rec_count": r.recCount]
}
if let bad = input["badNames"] as? [[String]] {
    out["badNames"] = bad.map { (try? CloudRequest.putClipImage(ep, id: $0[0], name: $0[1], data: Data(), contentType: "image/png", token: tok)) == nil }
}
out["errors"] = (input["errors"] as? [[Any]] ?? []).map { e -> String in
    CloudText.parseError(status: e[0] as! Int, body: Data((e[1] as! String).utf8), retryAfter: nil).text
}
FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]))
'''


@pytest.fixture(scope="module")
def clip_probe():
    return build("cloud_clip_requests", ["Shared/CloudCore.swift", "Shared/CloudShare.swift"], CLIP_MAIN)


def _send_spec(c, spec):
    import base64
    from urllib.parse import urlsplit
    from tests.test_cloud_api_catalog import DOMAIN
    u = urlsplit(spec["url"])
    assert u.hostname == DOMAIN and u.scheme == "https" and not u.query
    h = {"Host": DOMAIN, **{k: v for k, v in spec["headers"].items() if k in ("Authorization", "Accept", "User-Agent")}}
    kw = {"headers": h, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}}
    if spec["body"]:
        kw["data"], kw["content_type"] = base64.b64decode(spec["body"]), spec["headers"]["Content-Type"]
    r = c.c.open(u.path, method=spec["method"], **kw)
    return r.status_code, r.get_data(as_text=True)


def test_推荐剪藏三步_Swift拼的请求真实服务端都认_返回体对上(clip_probe, world):
    import base64
    from tests.test_cloud_api_catalog import DOMAIN
    w = world
    tok = w["tok"]["A"]
    png = b"\x89PNG\r\n\x1a\n" + b"p" * 40
    jpg = b"\xff\xd8\xff\xe0" + b"j" * 30
    big = b"GIF89a" + b"g" * (21 * MB)                       # 单张超 20 MB：不带，正文引用照留
    a, b, g = "0123456789abcdef.png", "fedcba9876543210.jpg", "00000000000000aa.gif"
    text = ("---\ntitle: \"剪藏一\"\nsource: \"例子网\"\nurl: \"https://example.com/post/9\"\ntags: [\"私人标签\"]\nstarred: true\n---\n\n"
            "# 剪藏一\n\n- 备注：只给自己看\n\n## 正文\n\n正文 ==划过的==[^note-1] 一句。\n\n"
            f"![图](attachments/{a})\n![图](attachments/{g})\n![图](attachments/{b})\n![又一次](attachments/{a})\n\n"
            "[阅读原文](https://example.com/post/9)\n\n## 读后感\n\n很好\n\n[^note-1]: 我的批注\n")
    files = {n: base64.b64encode(d).decode() for n, d in ((a, png), (b, jpg), (g, big))}
    out = clip_probe.run({"address": DOMAIN, "token": tok, "text": text, "files": files})
    assert out["leftOut"] == "1 张图太大没带上"
    create = out["create"]
    assert create["timeout"] == 300 and create["headers"]["User-Agent"] == "Spark/1.0"
    body = json.loads(base64.b64decode(create["body"]))
    assert body["markdown"] == annotations.strip_notes(text)
    assert "==" not in body["markdown"] and "批注" not in body["markdown"] and "读后感" not in body["markdown"]
    assert "starred" not in body["markdown"] and "私人标签" not in body["markdown"] and "只给自己看" not in body["markdown"]
    assert [i["name"] for i in body["images"]] == [a, b]
    st, draft_body = _send_spec(w["c"], create)
    assert st == 200, draft_body

    out = clip_probe.run({"address": DOMAIN, "token": tok, "draft": draft_body, "files": files})
    want = json.loads(draft_body)
    assert out["draft"] == want and want["existing"] is False and sorted(want["need"]) == [a, b]
    for spec in out["puts"]:
        assert spec["timeout"] == 300 and spec["headers"]["Content-Type"] in ("image/png", "image/jpeg")
        st, r = _send_spec(w["c"], spec)
        assert st == 200, r
    st, pub = _send_spec(w["c"], out["publish"])
    assert st == 200, pub
    out = clip_probe.run({"address": DOMAIN, "token": tok, "published": pub})
    assert out["published"] == json.loads(pub) and out["published"]["rec_count"] == 1

    # 同一篇再推荐（换个人）：existing 为真、need 空，直接发布算他的推荐
    tok_b = w["tok"]["B"]
    out = clip_probe.run({"address": DOMAIN, "token": tok_b, "text": text, "files": files})
    st, d2 = _send_spec(w["c"], out["create"])
    assert st == 200, d2
    out = clip_probe.run({"address": DOMAIN, "token": tok_b, "draft": d2, "files": files})
    assert out["draft"]["existing"] is True and out["draft"]["need"] == [] and out["puts"] == []
    st, pub2 = _send_spec(w["c"], out["publish"])
    assert st == 200 and json.loads(pub2)["rec_count"] == 2


def test_推荐剪藏_错误码文字_网址里的名字先查(clip_probe):
    from tests.test_cloud_api_catalog import DOMAIN
    errs = [[429, json.dumps({"error": {"code": "too_many_drafts", "message": "没发布的草稿最多 3 个，先发布或等它过期"}})],
            [400, json.dumps({"error": {"code": "has_notes", "message": "先去掉划线和批注再推荐"}})],
            [400, json.dumps({"error": {"code": "no_source", "message": "这篇没有原链接，不能推荐"}})],
            [429, json.dumps({"error": {"code": "rate_limited", "message": "x"}})]]
    out = clip_probe.run({"address": DOMAIN, "token": "t", "errors": errs,
                          "badNames": [["abcdef", "0123456789abcdef.png"], ["../x", "0123456789abcdef.png"],
                                       ["abcdef", "0123456789abcdef.svg"], ["abcdef", "../../a.png"],
                                       ["ABCDEF", "0123456789abcdef.png"], ["abcdef", "0123456789abcde.png"]]})
    assert out["errors"] == ["没发布的草稿最多 3 个，先发布或等它过期", "先去掉划线和批注再推荐", "这篇没有原链接，不能推荐",
                             "试得太频繁了，请稍后再试"]
    assert out["badNames"] == [False, True, True, True, True, True]


# ---------------------------------------------------------------- 三步流程：重试、接着做（CloudClipFlow，假的三步）

FLOW_MAIN = r'''
import Foundation
struct CloudFormError: Error { let text: String; init(_ t: String) { text = t } }
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
let text = input["text"] as! String
let files = (input["files"] as! [String: String]).mapValues { Data(base64Encoded: $0)! }
var log: [String] = []
var script: [[Any]] = []          // 每次调用按顺序取一个结果：["ok", 附带] 或 [状态码, 错误码]
func next(_ what: String) throws -> [Any] {
    log.append(what)
    let r = script.isEmpty ? ["ok"] : script.removeFirst()
    if let st = r[0] as? Int { throw CloudError.api(status: st, code: r[1] as! String, message: "", retryAfter: nil) }
    return r
}
let steps = CloudClipFlow.Steps(
    create: { p, note, imgs in
        let r = try next("create:" + imgs.map(\.name).joined(separator: ","))
        let o = r.count > 1 ? r[1] as! [String: Any] : [:]
        return CloudClipDraft(id: "abcdef12", path: "Spark/广场/x.md", need: o["need"] as? [String] ?? imgs.map(\.name),
                              existing: o["existing"] as? Bool ?? false)
    },
    put: { id, name, _ in _ = try next("put:" + name) },
    publish: { id in _ = try next("publish:" + id); return "Spark/广场/x.md" })
Task { @MainActor in
    var out: [[String: Any]] = []
    for sc in input["scenarios"] as! [[String: Any]] {
        let flow = CloudClipFlow(prepared: try! CloudShare.prepare(text)) { files[$0] }
        var runs: [[String: Any]] = []
        for r in sc["runs"] as! [[[Any]]] {
            log = []; script = r
            var one: [String: Any] = [:]
            do { one["path"] = try await flow.run(note: "附言", steps: steps) { _ in } }
            catch let e as CloudFormError { one["error"] = e.text }
            catch let e as CloudError { one["error"] = e.text }
            one["calls"] = log; one["hasDraft"] = flow.draft != nil; one["left"] = script.count
            runs.append(one)
        }
        out.append(["runs": runs])
    }
    FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]))
    exit(0)
}
dispatchMain()
'''


@pytest.fixture(scope="module")
def flow_probe():
    return build("cloud_clip_flow", ["Shared/CloudCore.swift", "Shared/CloudShare.swift", "Shared/CloudClipFlow.swift"], FLOW_MAIN)


def _flow(flow_probe, *scenarios):
    import base64
    a, b = "0123456789abcdef.png", "fedcba9876543210.jpg"
    text = ("---\nurl: https://example.com/p\n---\n正文\n"
            f"![](attachments/{a})\n![](attachments/{b})\n")
    files = {a: base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"p" * 8).decode(),
             b: base64.b64encode(b"\xff\xd8\xff\xe0" + b"j" * 8).decode()}
    return flow_probe.run({"text": text, "files": files, "scenarios": [{"runs": s} for s in scenarios]})


A, B = "0123456789abcdef.png", "fedcba9876543210.jpg"
CREATE = f"create:{A},{B}"
PUTS = [f"put:{A}", f"put:{B}"]
PUB = "publish:abcdef12"


def test_三步_一次做完(flow_probe):
    r = _flow(flow_probe, [[]])[0]["runs"][0]
    assert r == {"path": "Spark/广场/x.md", "calls": [CREATE, *PUTS, PUB], "hasDraft": False, "left": 0}


def test_发布回409conflict_再发布一次_只再一次(flow_probe):
    ok, twice = _flow(flow_probe, [[["ok"], ["ok"], ["ok"], [409, "conflict"]]],
                      [[["ok"], ["ok"], ["ok"], [409, "conflict"], [409, "conflict"]]])
    assert ok["runs"][0]["calls"] == [CREATE, *PUTS, PUB, PUB] and ok["runs"][0]["path"]
    r = twice["runs"][0]
    assert r["calls"] == [CREATE, *PUTS, PUB, PUB] and "error" in r and r["hasDraft"] is True


def test_发布回409images_missing_重传全部图再发布(flow_probe):
    r = _flow(flow_probe, [[["ok"], ["ok"], ["ok"], [409, "images_missing"]]])[0]["runs"][0]
    assert r["calls"] == [CREATE, *PUTS, PUB, *PUTS, PUB] and r["path"] and r["hasDraft"] is False


def test_existing_不传图直接发布_发布前被撤下也重传(flow_probe):
    ex = ["ok", {"existing": True, "need": []}]
    odd = ["ok", {"existing": True, "need": [A]}]               # 服务端不会这样回；existing 就不传图，不看 need
    plain, odd_r, missing = _flow(flow_probe, [[ex]], [[odd]], [[ex, [409, "images_missing"]]])
    assert plain["runs"][0]["calls"] == [CREATE, PUB]
    assert odd_r["runs"][0]["calls"] == [CREATE, PUB]
    assert missing["runs"][0]["calls"] == [CREATE, PUB, *PUTS, PUB] and missing["runs"][0]["path"]


def test_失败后再试_不重建草稿_从传图接着做(flow_probe):
    runs = _flow(flow_probe, [[["ok"], ["ok"], [503, "busy"]], []])[0]["runs"]
    assert runs[0]["calls"] == [CREATE, f"put:{A}", f"put:{B}"] and runs[0]["hasDraft"] is True and "error" in runs[0]
    assert runs[1]["calls"] == [*PUTS, PUB] and runs[1]["path"]
    runs = _flow(flow_probe, [[["ok"], ["ok"], ["ok"], [500, "internal_error"]], []])[0]["runs"]
    assert runs[1]["calls"] == [*PUTS, PUB]                       # 发布失败后再试：need 里的图再传一遍（服务端照样 200），再发布


def test_传图或发布回404_草稿忘掉_下次重建(flow_probe):
    put404, pub404 = _flow(flow_probe, [[["ok"], [404, "not_found"]], []],
                           [[["ok"], ["ok"], ["ok"], [404, "not_found"]], []])
    for sc in (put404, pub404):
        first, again = sc["runs"]
        assert first["error"] == "草稿过期了，请再推荐一次" and first["hasDraft"] is False
        assert again["calls"][0] == CREATE and again["path"]


def test_建草稿失败_不留草稿_再试重建(flow_probe):
    first, again = _flow(flow_probe, [[[429, "too_many_drafts"]], []])[0]["runs"]
    assert first["calls"] == [CREATE] and first["hasDraft"] is False
    assert first["error"] == "没发布的草稿最多 3 个，先发布或等它过期"
    assert again["calls"] == [CREATE, *PUTS, PUB]

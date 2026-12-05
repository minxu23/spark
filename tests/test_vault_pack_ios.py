"""手机端保险箱的「包」解包和打包（apps/mobile-ios/Spark/VaultPack.swift、VaultPackGather.swift）。

swiftc 单独编 VaultPack.swift（只用 Foundation、CryptoKit），stdin 给一串操作、stdout 读结果。
- B1：每种坏格式给明确的错误；base64 严格；sha256 有值就核对；附件按最后一段名字找。
- B3：电脑端 core/vault_safe.py 打的包（tests/fixtures/vault_pack_cases/<样例>/python_pack.json，已提交进仓库）
  交给 Swift 解：每个文件逐字节等于样例笔记库（vault/）里的原文件；title、date、source、kind 跟包里一致。
  这部分不依赖电脑端代码，一直跑。重新生成包用 tests/fixtures/vault_pack_cases/make.py。
- 文章里的图片地址 → 包里附件名（VaultBoxView.swift 的 VaultPackImages.name）跟电脑端 _ATTACH_RE 一致。
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata

import pytest

from swift_probe import IOS, ROOT, decl, needs_swiftc

CASES = os.path.join(ROOT, "tests", "fixtures", "vault_pack_cases")
_CACHE = os.path.join(tempfile.gettempdir(), "spark_swift_probe_cache")

MAIN = r'''
import Foundation

func b64(_ d: Data) -> String { d.base64EncodedString() }
func errName(_ e: Error) -> String {
    switch e as? VaultPackError {
    case .unrecognized?: return "unrecognized"
    case .newerVersion(let v)?: return "newerVersion:\(v)"
    case .badData(let p)?: return "badData:\(p)"
    case .checksum(let p)?: return "checksum:\(p)"
    case .tooLarge(let mb)?: return "tooLarge:\(mb)"
    case .feedRecordUnreadable?: return "feedRecordUnreadable"
    case .recordsUnavailable(let n)?: return "recordsUnavailable:\(n)"
    case nil: return "other"
    }
}

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[String: Any]]
var out: [[String: Any]] = []
for op in input {
    var r: [String: Any] = [:]
    do {
        let raw = Data(base64Encoded: op["pack"] as! String)!
        let item = try VaultPack.parse(raw)
        r["kind"] = item.kind; r["title"] = item.title; r["date"] = item.date; r["source"] = item.source
        r["url"] = item.url; r["path"] = item.path; r["added_at"] = item.addedAt
        var files: [[String: Any]] = []
        for f in item.files {
            var e: [String: Any] = ["path": f.path, "role": f.role]
            do { e["bytes"] = b64(try VaultPack.fileBytes(f)) } catch { e["error"] = errName(error) }
            files.append(e)
        }
        r["files"] = files
        if let name = op["attachment"] as? String {
            do {
                if let a = try VaultPack.attachment(item, name: name) { r["attachment"] = ["path": a.path, "bytes": b64(a.data)] } else { r["attachment"] = NSNull() }
            } catch { r["attachment_error"] = errName(error) }
        }
        if op["text"] as? Bool == true {
            do { r["text"] = try VaultPack.displayText(item) } catch { r["text_error"] = errName(error) }
        }
    } catch {
        r["error"] = errName(error)
    }
    out.append(r)
}
print(String(decoding: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), as: UTF8.self))
'''

NAME_MAIN = '''
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String]
let out: [Any] = input.map { VaultPackImages.name(in: $0) ?? NSNull() }
print(String(decoding: try! JSONSerialization.data(withJSONObject: out), as: UTF8.self))
'''

_EXE = {}


def _compile(tag, sources, main):
    texts = [open(s, "rb").read() for s in sources]
    h = hashlib.sha1(b"\0".join(texts) + main.encode()).hexdigest()[:16]
    os.makedirs(_CACHE, exist_ok=True)
    exe = os.path.join(_CACHE, f"{tag}-{h}")
    if not os.path.exists(exe):
        work = tempfile.mkdtemp(prefix="probe_", dir=_CACHE)
        mp = os.path.join(work, "main.swift")
        with open(mp, "w", encoding="utf-8") as f:
            f.write(main)
        tmp = os.path.join(work, "probe")
        r = subprocess.run(["swiftc", "-O", "-o", tmp, *sources, mp], capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        os.replace(tmp, exe)
        shutil.rmtree(work, ignore_errors=True)
    return exe


def run(ops):
    if "pack" not in _EXE:
        _EXE["pack"] = _compile("vault_pack", [os.path.join(IOS, "Spark", "VaultPack.swift")], MAIN)
    payload = [{**o, "pack": base64.b64encode(o["pack"]).decode()} for o in ops]
    r = subprocess.run([_EXE["pack"]], input=json.dumps(payload), capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def b64(b):
    return base64.b64encode(b).decode()


def sha(b):
    return hashlib.sha256(b).hexdigest()


def entry(path, data, role="image", with_sha=True):
    e = {"path": path, "role": role, "data": b64(data)}
    if with_sha:
        e["sha256"] = sha(data)
    return e


def pack(**over):
    item = {"format": "spark-vault-item", "version": 1, "kind": "clip", "path": "Spark/剪藏/a.md", "title": "标题", "date": "2026-11-05",
            "source": "来源", "url": "https://e.com", "added_at": "2026-12-01T09:00:00+0000",
            "files": [entry("Spark/剪藏/a.md", b"# hi\n", "article"), entry("Spark/剪藏/attachments/p.png", b"\x89PNG\x00\xff")],
            "records": {"feed_row": None, "tags": None, "excerpts": []}}
    for k, v in over.items():
        if v is ...:
            item.pop(k, None)
        else:
            item[k] = v
    return json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode()


# ---------- B1：好的包 ----------

@needs_swiftc
def test_good_pack_fields_and_bytes():
    raw = pack(extra={"未来": [1, 2]})   # 认不得的字段忽略
    r = run([{"pack": raw}])[0]
    assert {k: r[k] for k in ("kind", "title", "date", "source", "url", "path", "added_at")} == {
        "kind": "clip", "title": "标题", "date": "2026-11-05", "source": "来源", "url": "https://e.com",
        "path": "Spark/剪藏/a.md", "added_at": "2026-12-01T09:00:00+0000"}
    assert [(f["path"], f["role"], base64.b64decode(f["bytes"])) for f in r["files"]] == [
        ("Spark/剪藏/a.md", "article", b"# hi\n"), ("Spark/剪藏/attachments/p.png", "image", b"\x89PNG\x00\xff")]


@needs_swiftc
def test_missing_text_fields_are_empty():
    r = run([{"pack": pack(title=..., date=..., source=..., url=..., kind=..., added_at=...)},
             {"pack": pack(title=None, date=5, kind=["x"])}])
    for g in r:
        assert all(g[k] == "" for k in ("kind", "title", "date", "source", "url", "added_at")) or g["title"] == ""
    assert r[0]["added_at"] == "" and r[0]["kind"] == "" and r[1]["title"] == "" and r[1]["date"] == ""


# ---------- B1：坏格式 ----------

def _bad_cases():
    ok = entry("Spark/剪藏/a.md", b"x", "article")
    return {
        "empty": (b"", "unrecognized"),
        "not_json": (b"{not json", "unrecognized"),
        "bad_utf8": (b'{"format":"spark-vault-item","version":1,"files":[],"x":"\xff"}', "unrecognized"),
        "bom": (b"\xef\xbb\xbf" + pack(), "unrecognized"),
        "array": (b"[]", "unrecognized"),
        "string": (b'"spark-vault-item"', "unrecognized"),
        "no_format": (pack(format=...), "unrecognized"),
        "wrong_format": (pack(format="other"), "unrecognized"),
        "format_not_string": (pack(format=1), "unrecognized"),
        "no_version": (pack(version=...), "unrecognized"),
        "version_string": (pack(version="1"), "unrecognized"),
        "version_float": (pack(version=1.5), "unrecognized"),
        "version_float_one": (pack(version=1.0), "unrecognized"),
        "version_bool": (pack(version=True), "unrecognized"),
        "version_null": (pack(version=None), "unrecognized"),
        "version_2": (pack(version=2), "newerVersion:2"),
        "version_99": (pack(version=99), "newerVersion:99"),
        "version_huge": (pack(version=10**30), "unrecognized"),   # 不是 Int64 能放下的整数：当作格式不对，不崩溃
        "version_int64_max_plus_1": (pack(version=9223372036854775808), "unrecognized"),   # 不能绕成负数放行
        "version_negative": (pack(version=-1), "unrecognized"),
        "version_int64_min": (pack(version=-9223372036854775808), "unrecognized"),
        "no_files": (pack(files=...), "unrecognized"),
        "files_empty": (pack(files=[]), "unrecognized"),
        "files_not_list": (pack(files={"a": 1}), "unrecognized"),
        "files_str": (pack(files="abc"), "unrecognized"),
        "file_not_dict": (pack(files=[ok, "x"]), "unrecognized"),
        "file_no_path": (pack(files=[{"data": "eA=="}]), "unrecognized"),
        "file_no_data": (pack(files=[{"path": "a"}]), "unrecognized"),
        "file_path_int": (pack(files=[{"path": 1, "data": "eA=="}]), "unrecognized"),
        "file_data_int": (pack(files=[{"path": "a", "data": 1}]), "unrecognized"),
        "file_data_null": (pack(files=[{"path": "a", "data": None}]), "unrecognized"),
        "second_file_bad": (pack(files=[ok, {"path": "b"}]), "unrecognized"),
    }


@needs_swiftc
def test_bad_formats_each_give_clear_error():
    cases = _bad_cases()
    got = run([{"pack": raw} for raw, _ in cases.values()])
    for (name, (_, want)), g in zip(cases.items(), got):
        assert g == {"error": want}, name


@needs_swiftc
def test_error_messages_do_not_leak_content():
    for name, imports in (("VaultPack.swift", ["CryptoKit", "Foundation"]), ("VaultPackGather.swift", ["Foundation"])):
        src = open(os.path.join(IOS, "Spark", name), encoding="utf-8").read()
        for bad in ("print(", "NSLog(", ".write(", "URLSession", "UserDefaults", "FileHandle", "createFile", "removeItem", "moveItem",
                    "copyItem", "createDirectory", "CrashLog", "Logger("):
            assert bad not in src, (name, bad)
        assert re.findall(r"^import (\w+)", src, re.M) == imports
    # 纯函数文件不碰文件系统；读文件只在 VaultPackGather.swift
    assert "FileManager" not in open(os.path.join(IOS, "Spark", "VaultPack.swift"), encoding="utf-8").read()
    assert not os.path.exists(os.path.join(IOS, "Spark", "VaultQueue.swift"))


@needs_swiftc
def test_file_data_errors_are_per_file():
    good = entry("g.png", b"abc")
    bad_sha = {**entry("sha.png", b"abc"), "sha256": sha(b"abd")}
    upper = {**entry("upper.png", b"abc"), "sha256": sha(b"abc").upper()}   # 大小写要一致（同 Python 的字符串比较）
    cases = {
        "ws": {"path": "ws", "data": "YWJj\n"},
        "space": {"path": "space", "data": "YW Jj"},
        "unpadded": {"path": "unpadded", "data": "YWI"},
        "bad_pad": {"path": "bad_pad", "data": "YWI=="},
        "pad_mid": {"path": "pad_mid", "data": "YW==Yw=="},
        "alphabet": {"path": "alphabet", "data": "YW-_"},
        "utf8": {"path": "utf8", "data": "中文中"},
        "url_safe": {"path": "url_safe", "data": "-_-_"},
    }
    files = [entry("a.md", b"x", "article"), good, bad_sha, upper, *cases.values(),
             {"path": "empty.bin", "role": "image", "data": ""},
             {"path": "nosha", "role": "image", "data": b64(b"zz")},
             {"path": "emptysha", "role": "image", "data": b64(b"zz"), "sha256": ""},
             {"path": "nullsha", "role": "image", "data": b64(b"zz"), "sha256": None},
             {"path": "intsha", "role": "image", "data": b64(b"zz"), "sha256": 7}]
    r = run([{"pack": pack(files=files)}])[0]
    by = {f["path"]: f for f in r["files"]}
    assert base64.b64decode(by["g.png"]["bytes"]) == b"abc"
    assert by["sha.png"]["error"] == "checksum:sha.png"
    assert by["upper.png"]["error"] == "checksum:upper.png"
    for name in cases:
        assert by[name]["error"] == f"badData:{name}", name
    assert base64.b64decode(by["empty.bin"]["bytes"]) == b""
    for name in ("nosha", "emptysha", "nullsha"):
        assert base64.b64decode(by[name]["bytes"]) == b"zz", name
    assert by["intsha"]["error"] == "checksum:intsha"   # 不是字符串的 sha256 当作对不上，不跳过核对
    assert "bytes" not in by["sha.png"] and "bytes" not in by["ws"]


@needs_swiftc
def test_attachment_lookup():
    files = [entry("Spark/剪藏/p.png", b"ARTICLE-NAMED-LIKE-ATTACHMENT", "article"),
             entry("Spark/剪藏/attachments/a b.png", b"AB"), entry("Spark/剪藏/attachments/c.png", b"C"),
             {"path": "Spark/剪藏/attachments/broken.png", "role": "image", "data": "!!"},
             entry("x/y/c.png", b"SECOND-C")]
    ops = [{"pack": pack(files=files), "attachment": n} for n in ("a b.png", "c.png", "p.png", "nope.png", "broken.png", "a%20b.png", "attachments/c.png", "")]
    got = run(ops)
    assert got[0]["attachment"] == {"path": "Spark/剪藏/attachments/a b.png", "bytes": b64(b"AB")}
    assert got[1]["attachment"]["bytes"] == b64(b"C")                    # 第一个同名的
    assert got[2]["attachment"] is None                                  # files[0] 不算附件
    assert got[3]["attachment"] is None
    assert got[4]["attachment_error"] == "badData:Spark/剪藏/attachments/broken.png"
    assert got[5]["attachment"] is None and got[6]["attachment"] is None  # 只比最后一段，不解码、不比路径
    assert got[7]["attachment"] is None


@needs_swiftc
def test_attachment_lookup_literal_percent_names():
    files = [entry("Spark/剪藏/a.md", b"x", "article"),
             entry("Spark/剪藏/attachments/100%.png", b"P100"), entry("Spark/剪藏/attachments/%FF.png", b"PFF")]
    got = run([{"pack": pack(files=files), "attachment": n} for n in ("100%.png", "%FF.png")])
    assert got[0]["attachment"]["bytes"] == b64(b"P100")
    assert got[1]["attachment"]["bytes"] == b64(b"PFF")


@needs_swiftc
def test_display_text_is_lossy_and_normalized():
    body = b"\xef\xbb\xbf# \xe6\xa0\x87\r\n\xe6\xad\xa3\xe6\x96\x87\r\n\xff\xfe\xe5\x9d\x8f\r\n\rlast"
    r = run([{"pack": pack(files=[entry("a.md", body, "article")]), "text": True}])[0]
    assert r["text"] == "# 标\n正文\n��坏\n\nlast"
    assert run([{"pack": pack(files=[{"path": "a.md", "role": "article", "data": "!!"}]), "text": True}])[0]["text_error"] == "badData:a.md"


# ---------- 图片地址 → 附件名 ----------

@needs_swiftc
def test_image_name_from_src():
    src = open(os.path.join(IOS, "Spark", "VaultBoxView.swift"), encoding="utf-8").read()
    cls = decl(src, "final class VaultPackImages")
    probe_src = "import Foundation\n" + cls
    work = tempfile.mkdtemp(prefix="name_", dir=_CACHE)
    try:
        for n, text in (("VaultPack.swift", open(os.path.join(IOS, "Spark", "VaultPack.swift"), encoding="utf-8").read()),
                        ("Cls.swift", probe_src), ("main.swift", NAME_MAIN)):
            with open(os.path.join(work, n), "w", encoding="utf-8") as f:
                f.write(text)
        exe = os.path.join(work, "probe")
        r = subprocess.run(["swiftc", "-O", "-o", exe, *(os.path.join(work, n) for n in ("VaultPack.swift", "Cls.swift", "main.swift"))],
                           capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        srcs = ["attachments/fig1.png", "attachments/my%20photo%201.png", "../剪藏/attachments/%E5%9B%BE%E7%89%87.png", "attachments/a.png#x",
                "attachments/a.png?x=1", "attachments/.hidden.png", "attachments/a%2Fb.png", "attachments/", "pic.png", "https://e.com/x.png",
                "attachments/%FF.png", "attachments/a b.png", "attachments/100%.png", "attachments/100%25.png"]
        got = json.loads(subprocess.run([exe], input=json.dumps(srcs), capture_output=True, text=True, timeout=60, check=True).stdout)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    assert got == ["fig1.png", "my photo 1.png", "图片.png", "a.png", "a.png", None, None, None, None, None, "%FF.png", "a", "100%.png", "100%.png"]   # 解不开的百分号保持原样，同 Python unquote
    # 跟电脑端 _ATTACH_RE 同一条（遇到空白就停，所以 "a b.png" 取到 "a"）
    assert r"attachments/([^\s)\]\"'<>|#?]+)" in src


# ---------- B3：电脑端打的包，Swift 解 ----------

def _cases():
    names = sorted(n for n in os.listdir(CASES) if os.path.isdir(os.path.join(CASES, n)))
    assert len(names) >= 8
    return names


def test_case_files_present():
    assert set(_cases()) >= {"clip_image_tags_excerpts", "bom_crlf", "title_escapes", "attachment_space", "paper_pdf",
                             "feed_publish_date", "overview", "attachment_missing"}
    for n in _cases():
        for f in ("case.json", "python_pack.json"):
            assert os.path.isfile(os.path.join(CASES, n, f)), (n, f)
        assert os.path.isdir(os.path.join(CASES, n, "vault"))


@needs_swiftc
@pytest.mark.parametrize("name", sorted(n for n in os.listdir(CASES) if os.path.isdir(os.path.join(CASES, n))))
def test_swift_unpacks_python_pack_byte_exact(name):
    d = os.path.join(CASES, name)
    case = json.load(open(os.path.join(d, "case.json"), encoding="utf-8"))
    raw = open(os.path.join(d, "python_pack.json"), "rb").read()
    py = json.loads(raw.decode("utf-8"))
    assert py["path"] == case["rel"] and py["added_at"] == case["added_at"]
    r = run([{"pack": raw}])[0]
    assert "error" not in r, r
    # title、date、source、kind（和 url、path、added_at）跟包内一致
    for k in ("kind", "title", "date", "source", "url", "path"):
        assert r[k] == py[k], (name, k)
    assert r["added_at"] == py["added_at"]
    # 每个文件逐字节等于样例笔记库里的原文件；files[0] 是文章，其余是附件
    assert [f["path"] for f in r["files"]] == [f["path"] for f in py["files"]]
    assert r["files"][0]["path"] == case["rel"]
    for f in r["files"]:
        assert "error" not in f, (name, f)
        with open(os.path.join(d, "vault", *f["path"].split("/")), "rb") as fh:
            assert base64.b64decode(f["bytes"]) == fh.read(), (name, f["path"])
    # 附件按最后一段名字找得到
    for f in r["files"][1:]:
        name_ = f["path"].rsplit("/", 1)[-1]
        a = run([{"pack": raw, "attachment": name_}])[0]["attachment"]
        assert a["path"] == f["path"] and a["bytes"] == f["bytes"]


@needs_swiftc
def test_case_expectations():
    """样例各自要测到的点：打包的字段不是 Swift 重算的，是照包里读的"""
    got = {}
    for n in _cases():
        raw = open(os.path.join(CASES, n, "python_pack.json"), "rb").read()
        got[n] = (json.loads(raw), run([{"pack": raw, "text": True}])[0])
    py, r = got["clip_image_tags_excerpts"]
    assert r["kind"] == "clip" and len(r["files"]) == 3 and py["records"]["tags"] and py["records"]["excerpts"]
    py, r = got["bom_crlf"]
    assert r["title"] == "CRLF 标题" and r["files"][0]["bytes"] and base64.b64decode(r["files"][0]["bytes"]).startswith(b"\xef\xbb\xbf")
    assert "\r" not in r["text"] and not r["text"].startswith("﻿") and "�" in r["text"]
    py, r = got["title_escapes"]
    assert r["title"] == 'He said "hi" \\ 路径\n第二行 é 😀 / tab\t' and r["source"] == 'Q "S"'
    py, r = got["attachment_space"]
    assert [f["path"].rsplit("/", 1)[-1] for f in r["files"][1:]] == ["my photo 1.png", "图片.png"]
    py, r = got["paper_pdf"]
    assert r["kind"] == "paper" and [f["role"] for f in r["files"]] == ["article", "pdf"]
    py, r = got["feed_publish_date"]
    assert r["kind"] == "feed" and r["date"] == "2026-10-30" and r["source"] == "测试订阅"
    py, r = got["overview"]
    assert r["kind"] == "" and r["title"] == "测试订阅 总览"


# ---------- B8、B9：Swift 打包，交给电脑端解 ----------

BUILD_MAIN = r'''
import Foundation

func errText(_ e: Error) -> String { (e as? LocalizedError)?.errorDescription ?? "other" }
// 文字用 base64 传：Foundation 的 JSONSerialization 解字符串时会吞掉开头的 U+FEFF，这里要原样的
func txt(_ op: [String: Any], _ k: String = "text") -> String { String(decoding: Data(base64Encoded: op[k + "_b64"] as! String)!, as: UTF8.self) }
func jsonOrNull(_ s: Any?) -> Any? { guard let s = s as? String else { return nil }; return try? JSONSerialization.jsonObject(with: Data(s.utf8)) }

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [[String: Any]]
var out: [[String: Any]] = []
for op in input {
    var r: [String: Any] = [:]
    do {
        switch op["op"] as! String {
        case "pack":
            let g = try VaultPackGather.pack(root: URL(fileURLWithPath: op["root"] as! String), rel: op["rel"] as! String,
                                             addedAt: op["added_at"] as! String, maxBytes: op["max_bytes"] as? Int ?? VaultPack.maxPackageBytes)
            r["pack"] = g.data.base64EncodedString(); r["missing"] = g.missing
        case "build":
            let d = try VaultPack.build(rel: op["rel"] as! String, article: Data(base64Encoded: op["article"] as! String)!,
                                        attachments: (op["attachments"] as! [[String: String]]).map { ($0["path"]!, Data(base64Encoded: $0["data"]!)!) },
                                        feedRow: nil, tags: nil, excerpts: [],
                                        meta: VaultPack.Meta(title: "t", date: "", source: "", url: ""), addedAt: "x", maxBytes: op["max_bytes"] as! Int)
            r["size"] = d.count
        case "frontmatter": r["v"] = VaultPack.frontmatter(txt(op))
        case "names": r["v"] = VaultPack.attachmentNames(in: txt(op))
        case "unquote": r["v"] = VaultPack.pyUnquote(txt(op, "s"))
        case "kind": r["v"] = VaultPack.kind(of: op["rel"] as! String)
        case "excerpts": r["v"] = VaultPack.excerpts(from: txt(op), rel: op["rel"] as! String)
        case "meta":
            let row = jsonOrNull(op["row"]) as? [String: Any]
            let m = VaultPack.meta(text: txt(op), rel: op["rel"] as! String, feedRow: row)
            r["v"] = ["title": m.title, "date": m.date, "source": m.source, "url": m.url]
        case "added_at":
            r["v"] = VaultPack.addedAt(now: Date(timeIntervalSince1970: op["t"] as! Double), timeZone: TimeZone(secondsFromGMT: op["tz"] as! Int)!)
        case "tagdoc":
            r["v"] = VaultPack.tagDoc(from: (op["json"] as? String).map { Data($0.utf8) }, rel: op["rel"] as! String) ?? NSNull()
        default: r["error"] = "unknown"
        }
    } catch { r["error"] = errText(error) }
    out.append(r)
}
print(String(decoding: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), as: UTF8.self))
'''

# 电脑端 core/vault_safe.py 所在的工作树：默认是仓库自己；环境变量 SPARK_VAULT_SAFE_ROOT 可改
DRAFT = os.environ.get("SPARK_VAULT_SAFE_ROOT") or ROOT
PY_EXPECT = os.path.join(CASES, "py_expect.py")


def brun(ops):
    if "build" not in _EXE:
        _EXE["build"] = _compile("vault_build", [os.path.join(IOS, "Spark", "VaultPack.swift"),
                                                 os.path.join(IOS, "Spark", "VaultPackGather.swift")], BUILD_MAIN)
    r = subprocess.run([_EXE["build"]], input=json.dumps(ops, ensure_ascii=False), capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def py_expect(req):
    """算 core/vault_safe.py 的期望值；缺 cryptography 才跳过"""
    pytest.importorskip("cryptography")
    r = subprocess.run([sys.executable, "-I", PY_EXPECT, DRAFT], input=json.dumps(req, ensure_ascii=False),
                       capture_output=True, text=True, timeout=300, cwd=tempfile.gettempdir())
    if r.returncode != 0 and "ModuleNotFoundError" in r.stderr:
        pytest.skip(r.stderr.strip().splitlines()[-1])
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


ADDED = "2026-12-05T10:11:12+0000"


@needs_swiftc
@pytest.mark.parametrize("name", sorted(n for n in os.listdir(CASES) if os.path.isdir(os.path.join(CASES, n))))
def test_swift_build_unpacks_in_python_and_equals_python_item(name):
    d = os.path.join(CASES, name)
    case = json.load(open(os.path.join(d, "case.json"), encoding="utf-8"))
    root = os.path.realpath(os.path.join(d, "vault"))
    got = brun([{"op": "pack", "root": root, "rel": case["rel"], "added_at": case["added_at"]}])[0]
    assert "error" not in got, got
    res = py_expect({"op": "check_pack", "root": root, "rel": case["rel"], "added_at": case["added_at"], "pack_b64": got["pack"]})
    assert res["unpack_ok"] and res["equal"], (name, res.get("diff_keys"))
    assert res["files_ok"], res["bad_files"]
    # 手机包里的附件 == 电脑认的附件集合；缺的是「正文提到、电脑也没收」的那些
    pk = json.loads(base64.b64decode(got["pack"]))
    assert [f["path"] for f in pk["files"][1:]] == res["python_attach"]
    folder = case["rel"].rsplit("/", 1)[0]
    mentioned = {f"{folder}/attachments/{n}" for n in res["mentioned"]} if res["python_attach"] or res["mentioned"] else set()
    if name == "overview":
        assert got["missing"] == []
    else:
        assert sorted(got["missing"]) == sorted(mentioned - set(res["python_attach"])), (name, got["missing"])
    # Swift 自己的解包也认它（B1），文件逐字节对得上
    r = run([{"pack": base64.b64decode(got["pack"])}])[0]
    assert "error" not in r and [f["path"] for f in r["files"]] == [f["path"] for f in pk["files"]]


@needs_swiftc
def test_missing_attachment_listed():
    d = os.path.join(CASES, "attachment_missing")
    case = json.load(open(os.path.join(d, "case.json"), encoding="utf-8"))
    got = brun([{"op": "pack", "root": os.path.realpath(os.path.join(d, "vault")), "rel": case["rel"], "added_at": ADDED}])[0]
    assert got["missing"] == ["Spark/剪藏/attachments/gone.png", "Spark/剪藏/attachments/图 丢.png"]
    pk = json.loads(base64.b64decode(got["pack"]))
    assert [f["path"] for f in pk["files"]] == [case["rel"], "Spark/剪藏/attachments/here.png"]


@needs_swiftc
def test_gather_skips_symlinks_and_outside_files(tmp_path):
    root = tmp_path / "v"
    att = root / "Spark" / "剪藏" / "attachments"
    att.mkdir(parents=True)
    (root / "Spark" / "剪藏" / "20261110_x.md").write_text("---\ntitle: T\n---\n\n![a](attachments/real.png) ![b](attachments/link.png) ![c](attachments/dir.png) ![d](attachments/gone.png)\n", encoding="utf-8")
    (att / "real.png").write_bytes(b"R")
    secret = tmp_path / "secret.png"
    secret.write_bytes(b"SECRET")
    os.symlink(secret, att / "link.png")           # 指到库外：不收，也不算缺（电脑也不收）
    (att / "dir.png").mkdir()                       # 不是普通文件：不收
    got = brun([{"op": "pack", "root": str(root), "rel": "Spark/剪藏/20261110_x.md", "added_at": ADDED}])[0]
    pk = json.loads(base64.b64decode(got["pack"]))
    assert [f["path"] for f in pk["files"][1:]] == ["Spark/剪藏/attachments/real.png"]
    assert got["missing"] == ["Spark/剪藏/attachments/gone.png"]
    assert b"SECRET" not in base64.b64decode(got["pack"]) and b64(b"SECRET") not in base64.b64decode(got["pack"]).decode()
    # 文章读不到：报错，不写任何东西
    assert "error" in brun([{"op": "pack", "root": str(root), "rel": "Spark/剪藏/不存在.md", "added_at": ADDED}])[0]
    assert sorted(os.listdir(att)) == ["dir.png", "link.png", "real.png"]


@needs_swiftc
def test_size_limit():
    big = b64(os.urandom(5000))
    one_mb = 1024 * 1024
    r = brun([{"op": "build", "rel": "Spark/剪藏/a.md", "article": b64(b"x"), "attachments": [{"path": "Spark/剪藏/attachments/a.png", "data": big}],
               "max_bytes": 1000},
              {"op": "build", "rel": "Spark/剪藏/a.md", "article": b64(b"x"), "attachments": [], "max_bytes": 100000},
              {"op": "build", "rel": "Spark/剪藏/a.md", "article": b64(b"x"), "attachments": [], "max_bytes": 3 * one_mb}])
    assert r[0] == {"error": "这篇连图片超过 0 MB，放不进保险箱"}
    assert r[1]["size"] < 100000 and r[2]["size"] == r[1]["size"]
    # 恰好等于上限不报错，多一个字节报错
    n = r[1]["size"]
    r = brun([{"op": "build", "rel": "Spark/剪藏/a.md", "article": b64(b"x"), "attachments": [], "max_bytes": n},
              {"op": "build", "rel": "Spark/剪藏/a.md", "article": b64(b"x"), "attachments": [], "max_bytes": n - 1}])
    assert "size" in r[0] and "error" in r[1]
    src = open(os.path.join(IOS, "Spark", "VaultPack.swift"), encoding="utf-8").read()
    assert "static let maxPackageBytes = 36 * 1024 * 1024" in src
    assert "这篇连图片超过 \\(mb) MB，放不进保险箱" in src


@needs_swiftc
def test_added_at_format():
    got = brun([{"op": "added_at", "t": 1796465472, "tz": 0}, {"op": "added_at", "t": 1796465472, "tz": 8 * 3600},
                {"op": "added_at", "t": 1796465472, "tz": -(5 * 3600 + 1800)}])
    assert [g["v"] for g in got] == ["2026-12-05T10:11:12+0000", "2026-12-05T18:11:12+0800", "2026-12-05T04:41:12-0530"]


# ---------- B8：辅助函数跟电脑端逐项对照 ----------

FM = [
    "---\ntitle: 普通\nsource: 来源: 带冒号\nurl: https://e.com/a?b=c:d\n---\n正文",
    "---\ntitle: \"He said \\\"hi\\\" \\u00e9 \\ud83d\\ude00\"\nsource: \"未结束\n---\n",
    "---\ntitle: \"ok\" 后面还有\nsource: \"a\tb\"\nurl: \"\\/x\"\n---\n",
    "---\r\ntitle: CRLF\r\n---\r\n",
    "---\n---\nx",
    "---\n\n---\ntitle: 后面\n---\n",
    "---\ntitle: 无结尾\n",
    "\ufeff---\ntitle: BOM\n---\n",
    "---\ntitle:\u3000全角空格\u3000\nTitle: 大写\n :a: b\n: 空键\ntitle: 重复\n---\n",
    "---\ntitle: 甲\u2028source: 乙\u0085url: 丙\x0bpublished: 2026-01-02\x1clipped: x\n---\n",
    "---\ntitle: \"\"\nsource: \"\\\"\n---\n",
    "---\ntitle: \"\\u00zz\"\n---\n",
    "---\ntitle: \"a\" \n---\n",
    "不是文件头\n---\n",
    "",
]
NAMES = [
    "![a](attachments/a%20b.png) ![c](attachments/c.png)",
    "attachments/%FF.png attachments/%zz.png attachments/a%41%zz.png attachments/%E4%B8%AD%E6%96%87.png attachments/中文.png",
    "attachments/.hid attachments/a%2Fb attachments/a%5Cb attachments/ x attachments/) attachments/attachments/x.png",
    "attachments/x.png)attachments/y.png\"attachments/z.png'attachments/w.png<attachments/v.png",
    "attachments/a\u3000b.png attachments/a\u00a0b.png attachments/a\tb.png attachments/a%20b",
    "attachments/%2e%2e attachments/% attachments/%4 attachments/%e4%b8 attachments/a%",
    "Attachments/x.png xattachments/y.png",
    "attachments/#x attachments/?x attachments/a#b attachments/a?b",
    "",
]
UNQUOTE = ["", "%", "%4", "%41", "a%20b", "%E4%B8%AD", "%E4%B8", "%FF%FE", "%zz", "a%2", "%e4%b8%ad%e6%96%87", "100%", "%%41", "\u4e2d%20"]
EXCERPTS = [
    ("# 摘录\n\n## 2026-11-06 08:30\n\n> a\n\n出处：[[Spark/剪藏/x|X]]\n\n## 2026-11-07 09:00\n\n> b\n\n出处：[[Spark/剪藏/y|Y]]\n", "Spark/剪藏/x.md"),
    ("# 摘录\n\n## 2026-11-06 08:30\n出处：[[Spark/剪藏/x|X]]\n## b\n出处：[[Spark/剪藏/x|X2]]\n##没空格\n出处：[[Spark/剪藏/x|X3]]\n", "Spark/剪藏/x.md"),
    ("## 开头就是条目\n出处：[[Spark/剪藏/x|X]]\n", "Spark/剪藏/x.md"),
    ("只有开头，没有条目 出处：[[Spark/剪藏/x|X]]\n", "Spark/剪藏/x.md"),
    ("头\n## a\n\n\n## b\n出处：[[Spark/论文/p|P]]\n## c", "Spark/论文/p.md"),
    ("头\n## a 出处：[[Spark/剪藏/x|X]]", "Spark/剪藏/x.md"),
    ("", "Spark/剪藏/x.md"),
]
FEED_ROW = json.dumps({"entry": {"publish_date": "20261030", "url": "https://f.example/a"}})
META = [
    ("---\ntitle: 甲\npublished: 2026-01-02\nsource: S\nurl: U\n---\n", "Spark/剪藏/20260101_a.md", None),
    ("---\nclipped: 2026-03-04\n---\n# 标题行\n", "Spark/剪藏/20260101_a.md", None),
    ("# 带 CR \r\n正文", "Spark/剪藏/20261105_b.md", None),
    ("#  \n正文", "Spark/剪藏/20261105_b.md", None),
    ("#\u3000全角\u3000\n", "Spark/剪藏/20261105_b.md", None),
    ("#no space\n## 二级\n# 第二个\n", "Spark/论文/20261105_c.md", None),
    ("没有标题", "Spark/剪藏/abc.md", None),
    ("没有标题", "Spark/剪藏/٢٠٢٦١١٠٥_x.md", None),
    ("正文", "Spark/信息/某订阅/20261101_f.md", FEED_ROW),
    ("---\ntitle: T\n---\n", "Spark/信息跟进/老订阅/f.md", json.dumps({"entry": {"publish_date": "2026103x", "url": ""}})),
    ("---\ntitle: T\nurl: FM\n---\n", "Spark/信息/某订阅/f.md", FEED_ROW),
    ("正文", "Spark/信息/某订阅/某订阅.md", FEED_ROW),
    ("正文", "Spark/信息/简报/f.md", None),
    ("# x", "笔记/a.md", None),
]
KINDS = ["Spark/剪藏/a.md", "Spark/论文/a.md", "Spark/剪藏/索引.md", "Spark/论文/.a.md", "Spark/剪藏/sub/a.md", "Spark/剪藏/a.txt",
         "Spark/信息/订阅/a.md", "Spark/信息跟进/订阅/a.md", "Spark/信息/订阅/订阅.md", "Spark/信息/简报/a.md", "Spark/信息/.隐藏/a.md",
         "Spark/信息/订阅/.a.md", "Spark/信息/订阅/sub/a.md", "Spark/信息/a.md", "信息/订阅/a.md", "Spark/笔记/a.md", "Spark/会议/x/a.md", ""]


@needs_swiftc
def test_helpers_match_desktop():
    want = py_expect({"op": "units", "cases": {"frontmatter": FM, "names": NAMES, "unquote": UNQUOTE, "kind": KINDS, "excerpts": EXCERPTS,
                                              "meta": [[t, r, json.loads(row) if row else None] for t, r, row in META]}})
    e = lambda t: b64(t.encode("utf-8"))
    ops = ([{"op": "frontmatter", "text_b64": e(t)} for t in FM] + [{"op": "names", "text_b64": e(t)} for t in NAMES] +
           [{"op": "unquote", "s_b64": e(t)} for t in UNQUOTE] + [{"op": "kind", "rel": r} for r in KINDS] +
           [{"op": "excerpts", "text_b64": e(t), "rel": r} for t, r in EXCERPTS] +
           [{"op": "meta", "text_b64": e(t), "rel": r, "row": row} for t, r, row in META])
    got = [g["v"] for g in brun(ops)]
    i = 0
    for key, n in (("frontmatter", len(FM)), ("names", len(NAMES)), ("unquote", len(UNQUOTE)), ("kind", len(KINDS)),
                   ("excerpts", len(EXCERPTS)), ("meta", len(META))):
        for k in range(n):
            assert got[i] == want[key][k], (key, k, got[i], want[key][k])
            i += 1


@needs_swiftc
def test_tag_doc_and_feed_row_parsing():
    rel = "Spark/剪藏/a.md"
    docs = lambda v, d: json.dumps({"version": v, "docs": d}) if v is not None else json.dumps({"docs": d})
    cases = [
        (docs(1, {"剪藏/a.md": ["x", "y"]}), ["x", "y"]), (docs(None, {"剪藏/a.md": ["x"]}), ["x"]), (docs(2, {"剪藏/a.md": ["x"]}), None),
        (docs(True, {"剪藏/a.md": ["x"]}), None), (docs(1.0, {"剪藏/a.md": ["x"]}), None), (docs(1, {"剪藏/a.md": ["x", 1]}), None),
        (docs(1, {"剪藏/a.md": "x"}), None), (docs(1, {"剪藏/b.md": ["x"]}), None), (docs(1, {"剪藏/a.md": []}), []),
        ("not json", None), ("[]", None), (json.dumps({"version": 1}), None), (None, None),
    ]
    got = brun([{"op": "tagdoc", "json": j, "rel": rel} for j, _ in cases])
    for (j, want), g in zip(cases, got):
        v = None if g["v"] is None or isinstance(g["v"], type(None)) else g["v"]
        assert v == want, (j, g, want)
    # 处理记录：带信息文章的那一行放进 records.feed_row；坏文件让整个打包失败，不写东西
    d = os.path.join(CASES, "feed_publish_date")
    case = json.load(open(os.path.join(d, "case.json"), encoding="utf-8"))
    pk = json.loads(base64.b64decode(brun([{"op": "pack", "root": os.path.realpath(os.path.join(d, "vault")), "rel": case["rel"], "added_at": ADDED}])[0]["pack"]))
    assert pk["records"]["feed_row"]["id"] == "e1" and pk["records"]["feed_row"]["row"]["entry"]["publish_date"] == "20261030"


@needs_swiftc
def test_feed_manifest_corrupt_refuses(tmp_path):
    folder = tmp_path / "Spark" / "信息" / "订阅"
    folder.mkdir(parents=True)
    (folder / "20261101_a.md").write_text("# A\n", encoding="utf-8")
    for body in (b"{bad", b"[]", b'{"entries": []}', b"\xff\xfe"):
        (folder / ".manifest.json").write_bytes(body)
        got = brun([{"op": "pack", "root": str(tmp_path), "rel": "Spark/信息/订阅/20261101_a.md", "added_at": ADDED}])[0]
        assert got == {"error": "这个订阅的处理记录读不出来，先没放"}, body
    (folder / ".manifest.json").unlink()   # 没有处理记录：照常打，feed_row 是 null
    pk = json.loads(base64.b64decode(brun([{"op": "pack", "root": str(tmp_path), "rel": "Spark/信息/订阅/20261101_a.md", "added_at": ADDED}])[0]["pack"]))
    assert pk["records"]["feed_row"] is None and pk["kind"] == "feed" and pk["source"] == "订阅"


# ---------- 评审修复：先看大小再读、读不了不等于没有、大小写、码点键 ----------

ART = "Spark/剪藏/20261110_x.md"
UNAVAILABLE = "手机上这篇的附属记录还没下载全，同步后再放"


def _clip(tmp_path, body="![a](attachments/a.png)\n"):
    root = tmp_path / "v"
    att = root / "Spark" / "剪藏" / "attachments"
    att.mkdir(parents=True)
    (root / "Spark" / "剪藏" / "20261110_x.md").write_text("---\ntitle: T\n---\n\n" + body, encoding="utf-8")
    return root, att


def _pack(root, rel=ART, **kw):
    return brun([{"op": "pack", "root": str(root), "rel": rel, "added_at": ADDED, **kw}])[0]


@needs_swiftc
def test_large_attachment_rejected_by_size_before_reading(tmp_path):
    """第 1 条：只 stat、不读。1 GB 的稀疏文件：要是读了，探针的内存峰值会到 1 GB 以上；没读，峰值很小"""
    root, att = _clip(tmp_path, "![a](attachments/big.png) ![b](attachments/s.png)\n")
    (att / "s.png").write_bytes(b"S")
    with open(att / "big.png", "wb") as f:
        f.truncate(1024 * 1024 * 1024)
    ops = [{"op": "pack", "root": str(root), "rel": ART, "added_at": ADDED}]
    brun(ops[:0])   # 先编好
    r = subprocess.run(["/usr/bin/time", "-l", _EXE["build"]], input=json.dumps(ops, ensure_ascii=False), capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [{"error": "这篇连图片超过 36 MB，放不进保险箱"}]
    rss = int(re.search(r"(\d+)\s+maximum resident set size", r.stderr).group(1))
    assert rss < 300 * 1024 * 1024, rss
    # 40 MB（估计 53 MB）也直接拒；小上限、没超的情况
    with open(att / "big.png", "wb") as f:
        f.truncate(40 * 1024 * 1024)
    assert _pack(root) == {"error": "这篇连图片超过 36 MB，放不进保险箱"}
    (att / "big.png").write_bytes(b"x")
    assert "pack" in _pack(root)
    assert _pack(root, max_bytes=100) == {"error": "这篇连图片超过 0 MB，放不进保险箱"}
    # 源码次序：估计和抛错在第一次读附件字节之前
    src = open(os.path.join(IOS, "Spark", "VaultPackGather.swift"), encoding="utf-8").read()
    body = src[src.index("static func gather("):src.index("static func pack(")]
    assert body.index("estimatedPackageBytes(total) > maxBytes") < body.index("Data(contentsOf: URL(fileURLWithPath: p.full))")
    assert body.index("estimatedPackageBytes(n) > maxBytes") < body.index("try Data(contentsOf: articleURL)")


@needs_swiftc
def test_unreadable_attachment_is_missing_not_skipped(tmp_path):
    root, att = _clip(tmp_path, "![a](attachments/a.png) ![b](attachments/b.png)\n")
    (att / "a.png").write_bytes(b"A")
    (att / "b.png").write_bytes(b"B")
    os.chmod(att / "b.png", 0)
    try:
        got = _pack(root)
    finally:
        os.chmod(att / "b.png", 0o644)
    pk = json.loads(base64.b64decode(got["pack"]))
    assert [f["path"] for f in pk["files"][1:]] == ["Spark/剪藏/attachments/a.png"]
    assert got["missing"] == ["Spark/剪藏/attachments/b.png"]


@needs_swiftc
def test_icloud_placeholder_attachment_is_missing(tmp_path):
    root, att = _clip(tmp_path, "![a](attachments/a.png)\n")
    (att / ".a.png.icloud").write_bytes(b"plist")
    got = _pack(root)
    assert got["missing"] == ["Spark/剪藏/attachments/a.png"]
    assert [f["path"] for f in json.loads(base64.b64decode(got["pack"]))["files"]] == [ART]


@needs_swiftc
@pytest.mark.parametrize("what", ["tags", "excerpts"])
@pytest.mark.parametrize("how", ["unreadable", "placeholder"])
def test_unavailable_records_refuse(tmp_path, what, how):
    root, att = _clip(tmp_path)
    (att / "a.png").write_bytes(b"A")
    name = ".tags.json" if what == "tags" else "摘录.md"
    spark = root / "Spark"
    if how == "unreadable":
        (spark / name).write_text("{}" if what == "tags" else "# x\n", encoding="utf-8")
        os.chmod(spark / name, 0)
    else:
        (spark / ("." + name + ".icloud")).write_bytes(b"plist")
    try:
        got = _pack(root)
    finally:
        if how == "unreadable":
            os.chmod(spark / name, 0o644)
    assert got == {"error": UNAVAILABLE}, got
    # 真的没有：照常
    if how == "unreadable":
        (spark / name).unlink()
    else:
        (spark / ("." + name + ".icloud")).unlink()
    pk = json.loads(base64.b64decode(_pack(root)["pack"]))
    assert pk["records"]["tags"] is None and pk["records"]["excerpts"] == []


_STATE_MAIN = '''import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String]
let out: [String] = input.map { p in
    switch VaultPackGather.readState(URL(fileURLWithPath: p)) {
    case .absent: return "absent"
    case .ok: return "ok"
    case .unreadable: return "unreadable"
    }
}
print(String(decoding: try! JSONSerialization.data(withJSONObject: out), as: UTF8.self))
'''


@needs_swiftc
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root 不受权限限制")
def test_lstat_error_other_than_absent_is_unreadable(tmp_path):
    """lstat 本身失败、又不是 ENOENT/ENOTDIR（这里是上级目录没有搜索权限，EACCES）：文件可能在，必须是 unreadable。
    只有这条路径会走到 readState 里按 errno 分类的那一行；chmod 000 的文件 lstat 是成功的，走不到这里。"""
    if "state" not in _EXE:
        _EXE["state"] = _compile("vault_state", [os.path.join(IOS, "Spark", "VaultPack.swift"),
                                                 os.path.join(IOS, "Spark", "VaultPackGather.swift")], _STATE_MAIN)
    d = tmp_path / "locked"
    d.mkdir()
    (d / ".tags.json").write_text("{}", encoding="utf-8")
    plain = tmp_path / "plain.txt"
    plain.write_text("x", encoding="utf-8")
    paths = [str(d / ".tags.json"), str(tmp_path / "nope.json"), str(plain / "under"), str(plain)]
    os.chmod(d, 0o600)   # 没有 x：进不去，lstat 得 EACCES
    try:
        r = subprocess.run([_EXE["state"]], input=json.dumps(paths), capture_output=True, text=True, timeout=300)
    finally:
        os.chmod(d, 0o755)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["unreadable", "absent", "absent", "ok"]


@needs_swiftc
def test_unavailable_manifest_refuses(tmp_path):
    folder = tmp_path / "Spark" / "信息" / "订阅"
    folder.mkdir(parents=True)
    (folder / "20261101_a.md").write_text("# A\n", encoding="utf-8")
    rel = "Spark/信息/订阅/20261101_a.md"
    (folder / ".manifest.json").write_text("{}", encoding="utf-8")
    os.chmod(folder / ".manifest.json", 0)
    try:
        assert _pack(tmp_path, rel) == {"error": UNAVAILABLE}
    finally:
        os.chmod(folder / ".manifest.json", 0o644)
    (folder / ".manifest.json").unlink()
    (folder / "..manifest.json.icloud").write_bytes(b"plist")
    assert _pack(tmp_path, rel) == {"error": UNAVAILABLE}


@needs_swiftc
def test_corrupt_tags_json_refuses(tmp_path):
    root, att = _clip(tmp_path)
    (att / "a.png").write_bytes(b"A")
    for body in (b"{bad", b"\xff\xfe", b"[1]"):
        (root / "Spark" / ".tags.json").write_bytes(body)
        assert _pack(root) == {"error": UNAVAILABLE}, body
    # 版本不对、没有这篇：照旧当没有标签（同电脑端），不抛
    (root / "Spark" / ".tags.json").write_text('{"version": 2}', encoding="utf-8")
    assert json.loads(base64.b64decode(_pack(root)["pack"]))["records"]["tags"] is None


@pytest.fixture(scope="module")
def case_sensitive_dir(tmp_path_factory):
    """iOS 的文件系统分大小写，Mac 默认不分：挂一个区分大小写的 APFS 映像来复现手机"""
    base = tmp_path_factory.mktemp("cs")
    img, mnt = str(base / "cs.sparseimage"), str(base / "mnt")
    os.makedirs(mnt)
    r = subprocess.run(["hdiutil", "create", "-size", "20m", "-type", "SPARSE", "-fs", "Case-sensitive APFS", "-volname", "cs", img],
                       capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("hdiutil 建不了区分大小写的映像")
    r = subprocess.run(["hdiutil", "attach", img, "-mountpoint", mnt, "-nobrowse"], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("hdiutil 挂不上")
    yield mnt
    subprocess.run(["hdiutil", "detach", mnt, "-force"], capture_output=True)


@needs_swiftc
def test_case_insensitive_attachment_match(case_sensitive_dir):
    root = os.path.join(case_sensitive_dir, "v")
    att = os.path.join(root, "Spark", "剪藏", "attachments")
    os.makedirs(att)
    with open(os.path.join(root, "Spark", "剪藏", "20261110_x.md"), "w", encoding="utf-8") as f:
        f.write("---\ntitle: T\n---\n\n![a](attachments/Fig1.PNG) ![b](attachments/Two.png) ![c](attachments/gone.png)\n")
    assert not os.path.exists(os.path.join(att, "Fig1.PNG")) and not os.path.exists(os.path.join(att, "FIG1.png"))
    open(os.path.join(att, "fig1.png"), "wb").write(b"ONE")
    open(os.path.join(att, "TWO.png"), "wb").write(b"T1")     # Two.png 在这里有两个大小写不同的候选
    open(os.path.join(att, "two.PNG"), "wb").write(b"T2")
    open(os.path.join(att, "two.png"), "wb").write(b"T3")
    got = brun([{"op": "pack", "root": root, "rel": ART, "added_at": ADDED}])[0]
    pk = json.loads(base64.b64decode(got["pack"]))
    # 单一的大小写不同的文件：收，路径用正文里的写法（同电脑端，它按正文的名字读）
    assert [(f["path"], base64.b64decode(f["data"])) for f in pk["files"][1:]] == [("Spark/剪藏/attachments/Fig1.PNG", b"ONE")]
    # 不止一个候选、或根本没有：算缺
    assert got["missing"] == ["Spark/剪藏/attachments/Two.png", "Spark/剪藏/attachments/gone.png"]


@needs_swiftc
def test_nfc_and_nfd_names_are_two_entries_like_python(tmp_path):
    nfc, nfd = unicodedata.normalize("NFC", "é.png"), unicodedata.normalize("NFD", "é.png")
    assert nfc != nfd.encode() and nfc.encode() != nfd.encode()
    root, att = _clip(tmp_path, f"![a](attachments/{nfc}) ![b](attachments/{nfd})\n")
    (att / nfc).write_bytes(b"E")
    got = _pack(root)
    pk = json.loads(base64.b64decode(got["pack"]))
    paths = [f["path"] for f in pk["files"][1:]]
    assert len(paths) == 2 and sorted(p.encode() for p in paths) == sorted(f"Spark/剪藏/attachments/{n}".encode() for n in (nfc, nfd))
    res = py_expect({"op": "check_pack", "root": str(root), "rel": ART, "added_at": ADDED, "pack_b64": got["pack"]})
    assert [p.encode() for p in paths] == [p.encode() for p in res["python_attach"]]

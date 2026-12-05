"""手机端保险箱（apps/mobile-ios/Spark/VaultBox.swift）的格式、输错计时、自动锁（docs/方案-保险箱.md §3、§4）。

swiftc 单独编 VaultBox.swift（只用 Foundation、CryptoKit、CommonCrypto），加 -D SPARK_VAULT_TEST 打开只给测试用的
allowWeakKDF（同 Python 的 allow_weak_kdf），stdin 给一串操作、stdout 读结果。
- Swift 自己往返：改一个字节、换 file_id、换密钥都要失败；格式不对、版本更高明确报错。
- 跟 Python（hashlib + cryptography）互相加解密：逐字节一致。
- 电脑端的测试向量 tests/fixtures/vault_box_vectors.json：逐字节一致（文件不在时跳过）。
- 样例库里的保险箱（apps/mobile-ios/dev/fixture-vault/Spark/保险箱/）用说明里的密码能解开。
- 手机端源码不把明文、密钥写盘或写日志（静态扫描）。
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata

import pytest

from swift_probe import IOS, ROOT, decl, needs_swiftc

VECTORS = os.path.join(ROOT, "tests", "fixtures", "vault_box_vectors.json")
FIXTURE_BOX = os.path.join(IOS, "dev", "fixture-vault", "Spark", "保险箱")
FIXTURE_PASSWORD = "spark-fixture-box"   # 样例库保险箱的密码（纯 ASCII，模拟器里能直接敲）
_CACHE = os.path.join(tempfile.gettempdir(), "spark_swift_probe_cache")

MAIN = r'''
import CryptoKit
import Foundation

func b64(_ d: Data) -> String { d.base64EncodedString() }
func unb64(_ v: Any?) -> Data { Data(base64Encoded: v as? String ?? "") ?? Data() }
func errName(_ e: Error) -> String {
    switch e as? VaultBoxError {
    case .badHeader?: return "badHeader"
    case .newerVersion(let v)?: return "newerVersion:\(v)"
    case .wrongPassword?: return "wrongPassword"
    case .badFile?: return "badFile"
    case .tagMismatch?: return "tagMismatch"
    case .badPassword?: return "badPassword"
    case nil: return "other"
    }
}
func keyB64(_ k: SymmetricKey) -> String { k.withUnsafeBytes { Data($0) }.base64EncodedString() }

let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
#if SPARK_VAULT_TEST
VaultBox.allowWeakKDF = input["weak"] as? Bool ?? false
#endif
var out: [[String: Any]] = []
for op in input["ops"] as! [[String: Any]] {
    var r: [String: Any] = [:]
    do {
        switch op["op"] as! String {
        case "derive":
            r["key"] = keyB64(try VaultBox.deriveKey(password: op["password"] as! String, salt: unb64(op["salt"]),
                                                     iterations: op["iterations"] as! Int))
        case "parse":
            let h = try VaultBoxHeader.parse(Data((op["json"] as! String).utf8))
            r["iterations"] = h.iterations; r["salt"] = b64(h.salt); r["nonce"] = b64(h.wrapNonce)
            r["ciphertext"] = b64(h.wrapCiphertext); r["tag"] = b64(h.wrapTag)
        case "unlock":
            let h = try VaultBoxHeader.parse(Data((op["json"] as! String).utf8))
            r["key"] = keyB64(try VaultBox.unlock(h, password: op["password"] as! String))
        case "wrap":
            let h = try VaultBox.wrap(dataKey: SymmetricKey(data: unb64(op["key"])), password: op["password"] as! String,
                                      salt: unb64(op["salt"]), iterations: op["iterations"] as! Int,
                                      nonce: op["nonce"] == nil ? nil : unb64(op["nonce"]))
            r["json"] = String(decoding: h.json(), as: UTF8.self)
        case "encrypt":
            r["blob"] = b64(try VaultBox.encrypt(unb64(op["plaintext"]), fileID: op["file_id"] as! String,
                                                 key: SymmetricKey(data: unb64(op["key"])),
                                                 nonce: op["nonce"] == nil ? nil : unb64(op["nonce"])))
        case "decrypt":
            let pt = try VaultBox.decrypt(unb64(op["blob"]), fileID: op["file_id"] as! String, key: SymmetricKey(data: unb64(op["key"])))
            r["plaintext"] = b64(pt)
        case "create":
            let (h, k) = try VaultBox.create(password: op["password"] as! String, iterations: op["iterations"] as? Int ?? 600_000)
            r["json"] = String(decoding: h.json(), as: UTF8.self); r["key"] = keyB64(k)
        case "rekey":
            let h = try VaultBoxHeader.parse(Data((op["json"] as! String).utf8))
            var sample: (fileID: String, blob: Data)?
            if let sm = op["sample"] as? [String: Any] { sample = (sm["file_id"] as! String, unb64(sm["blob"])) }
            let n = try VaultBox.rekey(h, old: op["old"] as! String, new: op["new"] as! String, sample: sample)
            r["json"] = String(decoding: n.json(), as: UTF8.self)
        case "text":
            r["text"] = try VaultBox.text(unb64(op["plaintext"]))
        case "file_id":
            r["id"] = VaultBox.fileID(name: op["name"] as! String) ?? NSNull()
        case "path":
            r["path"] = try VaultBox.path(fileID: op["id"] as! String)
        case "wait":
            r["wait"] = VaultLockout.wait(afterFailures: op["n"] as! Int)
        case "lockout":
            // 按顺序：fail@t / try@t（等待期间只看剩多久，不计数）/ ok / decode
            var l = VaultLockout()
            var trace: [[String: Any]] = []
            for s in op["steps"] as! [[String: Any]] {
                let t = s["t"] as? Double ?? 0
                switch s["do"] as! String {
                case "fail": if l.remaining(now: t) == 0 { l = l.failed(now: t) }
                case "ok": l = l.succeeded()
                case "reload": l = VaultLockout.decode(l.encoded())
                default: break
                }
                trace.append(["failures": l.failures, "remaining": l.remaining(now: t)])
            }
            r["trace"] = trace
        case "decode_lockout":
            let l = VaultLockout.decode((op["raw"] as? String).map { Data($0.utf8) })
            r["failures"] = l.failures; r["until"] = l.until ?? NSNull()
            r["after_fail"] = l.failed(now: 0).failures
        case "should_lock":
            r["lock"] = VaultAutoLock.shouldLock(backgroundedAt: op["bg"] as? Double, now: op["now"] as! Double)
        default:
            r["error"] = "unknown op"
        }
    } catch {
        r["error"] = errName(error)
    }
    out.append(r)
}
print(String(decoding: try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys]), as: UTF8.self))
'''


def _build(flags):
    src = os.path.join(IOS, "Spark", "VaultBox.swift")
    with open(src, "rb") as f:
        text = f.read()
    h = hashlib.sha1(text + MAIN.encode() + " ".join(flags).encode()).hexdigest()[:16]
    os.makedirs(_CACHE, exist_ok=True)
    exe = os.path.join(_CACHE, f"vault_box-{h}")
    if not os.path.exists(exe):
        work = tempfile.mkdtemp(prefix="probe_", dir=_CACHE)
        mp = os.path.join(work, "main.swift")
        with open(mp, "w", encoding="utf-8") as f:
            f.write(MAIN)
        tmp = os.path.join(work, "probe")
        r = subprocess.run(["swiftc", "-O", *flags, "-o", tmp, src, mp], capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        os.replace(tmp, exe)
        shutil.rmtree(work, ignore_errors=True)
    return exe


_EXE = {}


def run(ops, weak=True, test_flag=True):
    key = test_flag
    if key not in _EXE:
        _EXE[key] = _build(["-D", "SPARK_VAULT_TEST"] if test_flag else [])
    payload = {"ops": ops}
    if weak:
        payload["weak"] = True
    r = subprocess.run([_EXE[key]], input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def one(op, **kw):
    return run([op], **kw)[0]


def b64(b):
    return base64.b64encode(b).decode()


def ub64(s):
    return base64.b64decode(s)


KEY = bytes(range(32))
FID = "0123456789abcdef"


# ---------- Swift 自己往返 ----------

@needs_swiftc
def test_roundtrip_and_tamper():
    pt = "---\ntitle: 往返\n---\n\n正文 🔐\n".encode()
    blob = ub64(one({"op": "encrypt", "key": b64(KEY), "file_id": FID, "plaintext": b64(pt)})["blob"])
    assert blob[:7] == b"SPKENC1" and len(blob) == 7 + 12 + len(pt) + 16
    ops = [{"op": "decrypt", "key": b64(KEY), "file_id": FID, "blob": b64(blob)}]
    # 改 nonce、密文、标签里的任何一个字节都要校验失败
    for i in range(7, len(blob)):
        bad = bytearray(blob)
        bad[i] ^= 0x01
        ops.append({"op": "decrypt", "key": b64(KEY), "file_id": FID, "blob": b64(bytes(bad))})
    ops.append({"op": "decrypt", "key": b64(KEY), "file_id": "fedcba9876543210", "blob": b64(blob)})   # file_id 不同
    ops.append({"op": "decrypt", "key": b64(bytes(32)), "file_id": FID, "blob": b64(blob)})            # 密钥不同
    got = run(ops)
    assert ub64(got[0]["plaintext"]) == pt
    assert all(g == {"error": "tagMismatch"} for g in got[1:]), got[1:]
    assert "plaintext" not in json.dumps(got[1:])   # 失败时没有半截明文


@needs_swiftc
def test_random_nonce_differs():
    ops = [{"op": "encrypt", "key": b64(KEY), "file_id": FID, "plaintext": b64(b"same")}] * 2
    a, b = run(ops)
    assert a["blob"] != b["blob"]


@needs_swiftc
def test_bad_files():
    good = ub64(one({"op": "encrypt", "key": b64(KEY), "file_id": FID, "plaintext": b64(b"x")})["blob"])
    cases = {
        b"": "badFile",
        b"SPKENC": "badFile",
        b"SPKENC1" + bytes(27): "badFile",            # 7+12+16-1 字节：太短
        b"SPKENC2" + good[7:]: "newerVersion:2",       # 魔数版本更高
        b"XPKENC1" + good[7:]: "badFile",
        b"SPKENCx" + good[7:]: "badFile",
    }
    got = run([{"op": "decrypt", "key": b64(KEY), "file_id": FID, "blob": b64(k)} for k in cases])
    assert [g.get("error") for g in got] == list(cases.values())
    # 明文不是 UTF-8：报错，不做有损解码
    assert one({"op": "text", "plaintext": b64(b"\xff\xfe")}) == {"error": "badFile"}
    assert one({"op": "text", "plaintext": b64("中文".encode())}) == {"text": "中文"}


@needs_swiftc
def test_file_id_rules():
    """file_id：16 位小写十六进制全匹配；读写、拼路径前都查（防路径穿越）"""
    bad = ["0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", "../456789abcdef0", "01234567/9abcdef",
           "0123456789abcdeg", "", "０123456789abcdef", "0123456789abcde\n"]
    ops = []
    for fid in bad:
        ops.append({"op": "encrypt", "key": b64(KEY), "file_id": fid, "plaintext": b64(b"x")})
        ops.append({"op": "decrypt", "key": b64(KEY), "file_id": fid, "blob": b64(b"SPKENC1" + bytes(40))})
        ops.append({"op": "path", "id": fid})
        ops.append({"op": "file_id", "name": fid + ".spark-enc"})
    got = run(ops)
    for i, fid in enumerate(bad):
        e, d, p, n = got[4 * i:4 * i + 4]
        assert e == {"error": "badFile"} and d == {"error": "badFile"} and p == {"error": "badFile"}, fid
        assert n == {"id": None}, fid
    ok = run([{"op": "path", "id": FID}, {"op": "file_id", "name": FID + ".spark-enc"},
              {"op": "file_id", "name": FID + ".conflict.spark-enc"}, {"op": "file_id", "name": ".vault.json"},
              {"op": "file_id", "name": FID + ".md"}])
    assert ok == [{"path": f"Spark/保险箱/{FID}.spark-enc"}, {"id": FID}, {"id": FID}, {"id": None}, {"id": None}]


# ---------- .vault.json ----------

SALT = bytes(range(16))


def _header(**over):
    h = json.loads(one({"op": "wrap", "key": b64(KEY), "password": "pw", "salt": b64(SALT), "iterations": 1000})["json"])
    for k, v in over.items():
        node = h
        *path, last = k.split(".")
        for p in path:
            node = node[p]
        if v is ...:
            del node[last]
        else:
            node[last] = v
    return json.dumps(h)


@needs_swiftc
def test_header_roundtrip_and_wrong_password():
    h = _header()
    obj = json.loads(h)
    assert obj["kdf"]["algorithm"] == "pbkdf2-sha256" and obj["version"] == 1
    got = run([{"op": "unlock", "json": h, "password": "pw"}, {"op": "unlock", "json": h, "password": "pW"}])
    assert got == [{"key": b64(KEY)}, {"error": "wrongPassword"}]


@needs_swiftc
def test_password_nfc():
    nfc, nfd = "café", unicodedata.normalize("NFD", "café")
    assert nfc != nfd
    h = json.loads(one({"op": "wrap", "key": b64(KEY), "password": nfc, "salt": b64(SALT), "iterations": 1000})["json"])
    assert one({"op": "unlock", "json": json.dumps(h), "password": nfd}) == {"key": b64(KEY)}


@needs_swiftc
def test_header_errors():
    cases = [
        ("not json", "badHeader"),
        ("[]", "badHeader"),
        (_header(version=2), "newerVersion:2"),
        (_header(version=0), "badHeader"),
        (_header(version="1"), "badHeader"),
        (_header(version=True), "badHeader"),
        (_header(**{"kdf.algorithm": "scrypt"}), "badHeader"),
        (_header(**{"kdf.algorithm": ...}), "badHeader"),
        (_header(**{"kdf.name": "pbkdf2-sha256", "kdf.algorithm": ...}), "badHeader"),
        (_header(**{"kdf.iterations": 0}), "badHeader"),
        (_header(**{"kdf.iterations": 10_000_001}), "badHeader"),
        (_header(**{"kdf.iterations": 1000.0}), "badHeader"),
        (_header(**{"kdf.iterations": "1000"}), "badHeader"),
        (_header(**{"kdf.iterations": -9223372036854775808}), "badHeader"),   # Int64.min：不能因为取绝对值溢出而崩溃
        (_header(**{"kdf.iterations": 9223372036854775807}), "badHeader"),
        (_header(version=-9223372036854775808), "badHeader"),
        (_header(**{"kdf.salt": b64(bytes(15))}), "badHeader"),
        (_header(**{"kdf.salt": "@@@"}), "badHeader"),
        (_header(**{"wrapped_key.nonce": b64(bytes(11))}), "badHeader"),
        (_header(**{"wrapped_key.tag": b64(bytes(15))}), "badHeader"),
        (_header(**{"wrapped_key.ciphertext": b64(bytes(31))}), "badHeader"),
        (_header(**{"wrapped_key": ...}), "badHeader"),
        (_header(**{"wrapped_key.tag": b64(bytes(16))}), "wrongPassword"),   # 被改过：标签对不上
    ]
    got = run([{"op": "unlock", "json": j, "password": "pw"} for j, _ in cases])
    assert [g.get("error") for g in got] == [w for _, w in cases]


@needs_swiftc
def test_weak_kdf_only_with_test_switch():
    """少于 100000 次的迭代：不带 -D SPARK_VAULT_TEST 编（同 App 的构建）一律拒绝，开关不存在；测试构建也要显式打开开关"""
    h = _header()
    v = {"op": "unlock", "json": h, "password": "pw"}
    assert one(v, weak=True, test_flag=False) == {"error": "badHeader"}
    assert one({"op": "derive", "password": "pw", "salt": b64(SALT), "iterations": 1000}, weak=True, test_flag=False) == {"error": "badHeader"}
    assert one({"op": "derive", "password": "pw", "salt": b64(SALT), "iterations": 100_000}, test_flag=False)["key"]
    assert one({"op": "unlock", "json": h, "password": "pw"}, weak=False) == {"error": "badHeader"}
    assert one({"op": "derive", "password": "pw", "salt": b64(SALT), "iterations": 1000}, weak=False) == {"error": "badHeader"}
    assert one({"op": "unlock", "json": h, "password": "pw"}, weak=True) == {"key": b64(KEY)}
    src = open(os.path.join(IOS, "Spark", "VaultBox.swift"), encoding="utf-8").read()
    # 开关只在 #if SPARK_VAULT_TEST 里声明；App 源码别处不提它
    assert re.search(r"#if SPARK_VAULT_TEST\n[^#]*static var allowWeakKDF = false\n\s*#endif", src)
    for name in os.listdir(os.path.join(IOS, "Spark")):
        if name.endswith(".swift") and name != "VaultBox.swift":
            assert "allowWeakKDF" not in open(os.path.join(IOS, "Spark", name), encoding="utf-8").read(), name
    pbx = open(os.path.join(IOS, "Spark.xcodeproj", "project.pbxproj"), encoding="utf-8").read()
    assert "SPARK_VAULT_TEST" not in pbx


# ---------- 跟 Python 互相加解密 ----------

def _py():
    aead = pytest.importorskip("cryptography.hazmat.primitives.ciphers.aead")
    return aead.AESGCM


def _py_derive(pw, salt, it):
    return hashlib.pbkdf2_hmac("sha256", unicodedata.normalize("NFC", pw).encode(), salt, it, 32)


@needs_swiftc
def test_python_crosscheck():
    AESGCM = _py()
    pw, salt, it = "密码 pässwörd 🔐", os.urandom(16), 1000
    data_key, wnonce, fnonce = os.urandom(32), os.urandom(12), os.urandom(12)
    wk = _py_derive(pw, salt, it)
    ct = AESGCM(wk).encrypt(wnonce, data_key, b"SPKVAULT1")
    header = {"version": 1, "kdf": {"algorithm": "pbkdf2-sha256", "iterations": it, "salt": b64(salt)},
              "wrapped_key": {"nonce": b64(wnonce), "ciphertext": b64(ct[:-16]), "tag": b64(ct[-16:])}}
    pt = "---\ntitle: 互通\n---\n\n正文\n".encode()
    blob = b"SPKENC1" + fnonce + AESGCM(data_key).encrypt(fnonce, pt, b"SPKENC1" + FID.encode())
    got = run([
        {"op": "derive", "password": pw, "salt": b64(salt), "iterations": it},
        {"op": "unlock", "json": json.dumps(header, ensure_ascii=False), "password": pw},
        {"op": "decrypt", "key": b64(data_key), "file_id": FID, "blob": b64(blob)},
        {"op": "encrypt", "key": b64(data_key), "file_id": FID, "plaintext": b64(pt), "nonce": b64(fnonce)},
        {"op": "wrap", "key": b64(data_key), "password": pw, "salt": b64(salt), "iterations": it, "nonce": b64(wnonce)},
    ])
    assert ub64(got[0]["key"]) == wk
    assert ub64(got[1]["key"]) == data_key
    assert ub64(got[2]["plaintext"]) == pt
    assert ub64(got[3]["blob"]) == blob
    assert json.loads(got[4]["json"]) == header
    # Swift 随机 nonce 加密的，Python 解得开
    sb = ub64(one({"op": "encrypt", "key": b64(data_key), "file_id": FID, "plaintext": b64(pt)})["blob"])
    assert AESGCM(data_key).decrypt(sb[7:19], sb[19:], b"SPKENC1" + FID.encode()) == pt


# ---------- 电脑端的测试向量 ----------

def _vectors():
    if not os.path.exists(VECTORS):
        pytest.skip("还没有 tests/fixtures/vault_box_vectors.json（电脑端第 1 步出）")
    with open(VECTORS, encoding="utf-8") as f:
        return json.load(f)["vectors"]


@needs_swiftc
def test_desktop_vectors_byte_exact():
    vs = _vectors()
    assert len(vs) >= 3
    ops = []
    for v in vs:
        vj = json.dumps(v["vault_json"], ensure_ascii=False)
        wk = v["vault_json"]["wrapped_key"]
        ops += [
            {"op": "derive", "password": v["password"], "salt": v["salt"], "iterations": v["iterations"]},
            {"op": "unlock", "json": vj, "password": v["password"]},
            {"op": "wrap", "key": v["data_key"], "password": v["password"], "salt": v["salt"],
             "iterations": v["iterations"], "nonce": wk["nonce"]},
            {"op": "encrypt", "key": v["data_key"], "file_id": v["file_id"], "plaintext": v["plaintext_b64"], "nonce": v["nonce"]},
            {"op": "decrypt", "key": v["data_key"], "file_id": v["file_id"], "blob": v["blob"]},
            {"op": "unlock", "json": vj, "password": v["password"] + "x"},
        ]
    got = run(ops)
    for i, v in enumerate(vs):
        d, u, w, e, dec, bad = got[6 * i:6 * i + 6]
        assert d == {"key": v["wrapping_key"]}, v["name"]
        assert u == {"key": v["data_key"]}, v["name"]
        assert json.loads(w["json"]) == v["vault_json"], v["name"]
        assert ub64(e["blob"]) == ub64(v["blob"]), v["name"]   # 逐字节
        assert ub64(dec["plaintext"]) == ub64(v["plaintext_b64"]) == v["plaintext"].encode(), v["name"]
        assert bad == {"error": "wrongPassword"}, v["name"]
    # 有一组密码是 NFD 形式：规范化后才对得上
    assert any(unicodedata.normalize("NFC", v["password"]) != v["password"] for v in vs)


@needs_swiftc
def test_desktop_vectors_rejected_without_weak_switch():
    v = _vectors()[0]
    assert one({"op": "unlock", "json": json.dumps(v["vault_json"]), "password": v["password"]}, weak=False) == {"error": "badHeader"}


# ---------- 样例库里的保险箱 ----------

@needs_swiftc
def test_fixture_box_opens():
    with open(os.path.join(FIXTURE_BOX, ".vault.json"), encoding="utf-8") as f:
        header = f.read()
    assert json.loads(header)["kdf"]["iterations"] >= 100_000
    names = sorted(n for n in os.listdir(FIXTURE_BOX) if n.endswith(".spark-enc"))
    assert len(names) >= 2
    key = one({"op": "unlock", "json": header, "password": FIXTURE_PASSWORD}, weak=False)["key"]
    ops = []
    for n in names:
        with open(os.path.join(FIXTURE_BOX, n), "rb") as f:
            ops.append({"op": "decrypt", "key": key, "file_id": n[:-len(".spark-enc")], "blob": b64(f.read())})
    items = []
    for g in run(ops, weak=False):
        item = json.loads(ub64(g["plaintext"]).decode())   # 包格式（docs/方案-保险箱.md §11）
        assert item["format"] == "spark-vault-item" and item["version"] == 1
        assert item["title"].startswith("样例保险箱文章：") and item["added_at"]
        for f in item["files"]:
            assert hashlib.sha256(base64.b64decode(f["data"], validate=True)).hexdigest() == f["sha256"]
        assert base64.b64decode(item["files"][0]["data"]).decode().startswith("---\ntitle: ")
        items.append(item)
    # 一篇带一张 PNG（文件名带空格，文章里写成 %20），另一篇没有附件；最新放进的在前，样例要能看出排序
    with_img = [i for i in items if len(i["files"]) > 1]
    assert len(with_img) == 1
    img = with_img[0]["files"][1]
    assert img["path"].endswith("attachments/chart one.png") and base64.b64decode(img["data"])[:8] == b"\x89PNG\r\n\x1a\n"
    assert "attachments/chart%20one.png" in base64.b64decode(with_img[0]["files"][0]["data"]).decode()
    assert len({i["added_at"] for i in items}) == len(items)


# ---------- 输错计时、自动锁（纯函数） ----------

@needs_swiftc
def test_wait_schedule():
    ns = [0, 1, 4, 5, 6, 7, 8, 9, 10, 11, 100, 10**9]
    got = [g["wait"] for g in run([{"op": "wait", "n": n} for n in ns])]
    assert got == [0, 0, 0, 30, 60, 120, 240, 480, 600, 600, 600, 600]


@needs_swiftc
def test_lockout_sequence():
    steps = [{"do": "fail", "t": t} for t in (0, 1, 2, 3)]   # 4 次：不用等
    steps += [{"do": "fail", "t": 4}]                         # 第 5 次：等 30 秒
    steps += [{"do": "fail", "t": 10}]                        # 等待中再输：不计数
    steps += [{"do": "reload", "t": 20}]                      # App 重启：照样还要等
    steps += [{"do": "fail", "t": 34}]                        # 到点后再错：第 6 次，等 60 秒
    steps += [{"do": "try", "t": 0}]                          # 时钟往回拨：最多等这一档的 60 秒
    steps += [{"do": "ok", "t": 200}]                         # 解开了：清零
    tr = one({"op": "lockout", "steps": steps})["trace"]
    assert [s["failures"] for s in tr] == [1, 2, 3, 4, 5, 5, 5, 6, 6, 0]
    assert [s["remaining"] for s in tr] == [0, 0, 0, 0, 30, 24, 14, 60, 60, 0]


@needs_swiftc
def test_lockout_decode_bad_data():
    raws = (None, "", "garbage", '{"failures":-3}', '{"failures":6,"until":99.5}', '{"failures":9223372036854775807}',
            '{"failures":1001}', '{"failures":1e30}')
    got = run([{"op": "decode_lockout", "raw": r} for r in raws])
    assert got[:4] == [{"failures": 0, "until": None, "after_fail": 1}] * 4
    assert got[4] == {"failures": 6, "until": 99.5, "after_fail": 7}
    # 次数限在 0...1000：存储里写了天文数字也不溢出，再输错一次还是 1000
    assert got[5] == {"failures": 1000, "until": None, "after_fail": 1000}
    assert got[6] == {"failures": 1000, "until": None, "after_fail": 1000}
    assert got[7] == {"failures": 0, "until": None, "after_fail": 1}


@needs_swiftc
def test_auto_lock():
    cases = [(None, 1000, False), (1000, 1000, False), (1000, 1060, False), (1000, 1060.5, True), (1000, 5000, True),
             (1000, 999, True)]   # 时钟往回拨也锁
    got = run([{"op": "should_lock", "bg": bg, "now": now} for bg, now, _ in cases])
    assert [g["lock"] for g in got] == [w for *_, w in cases]


# ---------- 静态检查：手机端不把明文和密钥写盘、写日志 ----------

def test_no_plaintext_or_key_persistence():
    files = ["VaultBox.swift", "VaultBoxSession.swift", "VaultBoxView.swift"]
    for name in files:
        code = "\n".join(l.split("//")[0] for l in open(os.path.join(IOS, "Spark", name), encoding="utf-8").read().split("\n"))
        for bad in ["print(", "NSLog(", "os_log(", "Logger(", "CrashLog.", ".write(to:", "createFile(", "@AppStorage",
                    "write(toFile:", "debugPrint(", "dump(", "UIPasteboard", "URLCache", "FileHandle(",
                    "ReadState", "ReadingPosition", "LibraryCache", "kSecAttrSynchronizable as String: true"]:
            assert bad not in code, f"{name}: {bad}"
    sess = open(os.path.join(IOS, "Spark", "VaultBoxSession.swift"), encoding="utf-8").read()
    # UserDefaults 只存输错计时和 Face ID 开关
    keys = set(re.findall(r'forKey: ([\w.]+|"[^"]+")', sess))
    assert keys <= {"Self.lockoutKey", "Self.faceIDKey", "VaultBoxSession.lockoutKey", "VaultBoxSession.faceIDKey"}, keys
    # 钥匙串：只能本机、解锁状态、当前登记的面容；不同步
    assert "kSecAttrAccessibleWhenUnlockedThisDeviceOnly" in sess and ".biometryCurrentSet" in sess
    assert "kSecAttrSynchronizable as String: kCFBooleanFalse" in sess
    assert "kSecAttrAccessible as String" not in sess   # 跟 kSecAttrAccessControl 冲突，不另写
    plist = open(os.path.join(IOS, "SparkInfo.plist"), encoding="utf-8").read()
    assert "NSFaceIDUsageDescription" in plist


def _src(rel):
    with open(os.path.join(IOS, rel), encoding="utf-8") as f:
        return "\n".join(re.sub(r"(^|\s)//.*$", "", l) for l in f.read().split("\n"))   # 去掉注释，不碰字符串里的 http://


def test_keychain_store_not_synchronized():
    """存钥匙串的那个函数本身：不同步 iCloud、BiometryCurrentSet、只能本机解锁状态"""
    body = decl(_src("Spark/VaultBoxSession.swift"), "static func store(")
    assert "kSecAttrSynchronizable as String: kCFBooleanFalse" in body
    assert "kCFBooleanTrue" not in body
    assert "kSecAttrAccessibleWhenUnlockedThisDeviceOnly" in body and ".biometryCurrentSet" in body
    assert "SecItemAdd(" in body and body.index("delete(account: account)") < body.index("SecItemAdd(")


def test_wiring():
    """接线：自动锁、遮盖、关 Face ID 删钥匙串、同步下载保险箱文件、输错计时写回和清零"""
    app = _src("Spark/SparkApp.swift")
    assert "VaultBoxSession.shared.scenePhaseChanged(now)" in decl(app, ".onChange(of: phase)")
    view = _src("Spark/VaultBoxView.swift")
    for name in ("struct VaultBoxView: View", "struct VaultBoxReader: View"):
        assert ".overlay { if phase != .active { VaultBoxCover() } }" in decl(view, name), name
    # 书架「保险箱」页签（最后一个页签、有保险箱才显示、没了回默认、离开就锁、进后台盖住）
    lib = _src("Spark/LibraryView.swift")
    assert 'VaultBoxContent(lockRow: true)' in lib and "NavigationLink { VaultBoxView() }" not in lib
    assert '(vaultShown ? [(Self.vaultTab, "保险箱")] : [])' in lib
    assert "VaultBoxSession.exists(vault)" in decl(lib, "private var vaultShown: Bool")
    assert "Category.clip.rawValue" in decl(lib, "private var shownTab: String")
    assert "old == Self.vaultTab && new != Self.vaultTab { VaultBoxSession.shared.lock() }" in decl(lib, ".onChange(of: tabRaw)")
    assert "VaultBoxSession.shared.lock()" in decl(lib, ".onChange(of: vaultShown)")
    assert ".overlay { if shownTab == Self.vaultTab, scenePhase != .active { VaultBoxCover() } }" in lib
    sess = _src("Spark/VaultBoxSession.swift")
    assert "VaultBoxKeychain.deleteAll()" in decl(sess, "func disableFaceID(")
    assert "faceIDEnabled = false" in decl(sess, "func disableFaceID(")
    assert "UserDefaults.standard.set(v.encoded(), forKey: Self.lockoutKey)" in decl(sess, "private func setLockout(")
    unlock = decl(sess, "func unlock(password: String, vault: Vault)")
    ok = unlock.index("case .success(let k):")
    assert unlock.index("setLockout(lockout.succeeded())", ok) < unlock.index("case .failure(VaultBoxError.wrongPassword):")
    assert "setLockout(lockout.failed(now:" in unlock
    assert unlock.index("if left > 0") < unlock.index("VaultBox.unlock(")   # 等待期间不跑 PBKDF2
    load = decl(sess, "func load(_ vault: Vault)")
    assert load.count("lock()") >= 2   # 读不到头、头坏了都锁上
    eager = decl(_src("Spark/Vault.swift"), "func isEager(")
    assert 'path.hasPrefix(VaultBox.folder + "/"), name == VaultBox.headerName || VaultBox.fileID(name: name) != nil { return true }' in eager


def test_reader_offline_only():
    """保险箱阅读页：不联网、不进图片缓存；图片只从包里取；公式网页加 CSP、数据不落盘、不读笔记库文件"""
    view = _src("Spark/VaultBoxView.swift")
    reader = decl(view, "struct VaultBoxReader: View")
    assert ".environment(\\.mdOfflineOnly, true)" in reader
    assert ".environment(\\.mdPackImage," in reader
    assert "VaultPack.parse" in _src("Spark/VaultBoxSession.swift") and "VaultBox.text(" not in _src("Spark/VaultBoxSession.swift")
    md = _src("Spark/Markdown.swift")
    assert "@Entry var mdOfflineOnly: Bool = false" in md
    assert "@Entry var mdPackImage: ((String) -> Data?)? = nil" in md
    load = decl(md, "private func load() async {")
    # offline 分支在一切联网、缓存、读笔记库的调用之前，而且分支里不联网、不进 ImageThumb、不写盘
    first = load.index("if offline {")
    branch = decl(load[first:], "if offline {")
    assert "packImage?(src)" in branch and "UIImage(data:" in branch
    for bad in ("URLSession", "ImageThumb", "fileURL(", "http", ".write(", "NetGate", "Data(contentsOf"):
        assert bad not in branch, bad
        assert bad not in load or first < load.index(bad), bad
    math = _src("Spark/MathArticle.swift")
    assert "Fixture.isOn ? fixtureCSP : (offline ? fixtureCSP" in math
    assert "if offline { config.websiteDataStore = .nonPersistent() }" in decl(math, "func makeUIView(")
    assert "offline: offline" in decl(math, "struct MathArticle: View")
    assert 'DocFiles(vault: vault, offline: offline)' in decl(math, "func makeUIView(")
    assert 'url.host == "vault", !offline' in decl(math, "private final class DocFiles")
    csp = re.search(r'static let fixtureCSP = (.+?)\n\n', math, re.S).group(1)
    assert "http:" not in csp and "https:" not in csp and "*" not in csp and "default-src sparkdoc: data:" in csp


def test_faceid_flag_is_observable_storage():
    sess = _src("Spark/VaultBoxSession.swift")
    assert re.search(r"private\(set\) var faceIDEnabled: Bool = UserDefaults\.standard\.bool\(forKey: VaultBoxSession\.faceIDKey\)", sess)
    assert "didSet { UserDefaults.standard.set(faceIDEnabled, forKey: Self.faceIDKey) }" in sess


# ---------- 新建、改密码（B5） ----------

def _desktop():
    pytest.importorskip("cryptography")
    from core import vault_box
    return vault_box


def _vault_root(tmp_path, header_json):
    d = tmp_path / "Spark" / "保险箱"
    d.mkdir(parents=True)
    (d / ".vault.json").write_bytes(header_json.encode("utf-8"))
    return str(tmp_path)


@needs_swiftc
def test_header_json_byte_exact_with_desktop_dump_header():
    """3 组电脑端向量：Swift 的 json() 跟 core/vault_box._dump_header 逐字节相同"""
    vb = _desktop()
    vs = _vectors()
    assert len(vs) >= 3
    ops = []
    for v in vs:
        wk = v["vault_json"]["wrapped_key"]
        ops.append({"op": "wrap", "key": v["data_key"], "password": v["password"], "salt": v["salt"],
                    "iterations": v["iterations"], "nonce": wk["nonce"]})
    for v, g in zip(vs, run(ops)):
        assert g["json"].encode("utf-8") == vb._dump_header(v["vault_json"]), v["name"]
        assert g["json"].endswith("}\n") and not g["json"].endswith("\n\n")


@needs_swiftc
def test_create_opens_in_python_and_rekey_both_ways(tmp_path):
    vb = _desktop()
    pw, pw2 = "密码 pässwörd 🔐", "new pw ✓"
    made = one({"op": "create", "password": pw, "iterations": 1000})
    root = _vault_root(tmp_path / "a", made["json"])
    py_key = vb.unlock(root, pw, allow_weak_kdf=True)
    assert b64(py_key) == made["key"] and len(py_key) == 32
    with pytest.raises(vb.WrongPassword):
        vb.unlock(root, pw2, allow_weak_kdf=True)
    # Swift 建的头，写出来的字节就是电脑端 _dump_header 的格式
    assert made["json"].encode() == vb._dump_header(json.loads(made["json"]))
    # Swift 改密码：Python 用新密码解出的数据密钥不变，旧密码不能用；迭代次数沿用，盐和 nonce 换新
    new = one({"op": "rekey", "json": made["json"], "old": pw, "new": pw2})["json"]
    root2 = _vault_root(tmp_path / "b", new)
    assert vb.unlock(root2, pw2, allow_weak_kdf=True) == py_key
    with pytest.raises(vb.WrongPassword):
        vb.unlock(root2, pw, allow_weak_kdf=True)
    a, b = json.loads(made["json"]), json.loads(new)
    assert b["kdf"]["iterations"] == a["kdf"]["iterations"] == 1000
    assert b["kdf"]["salt"] != a["kdf"]["salt"] and b["wrapped_key"]["nonce"] != a["wrapped_key"]["nonce"]
    assert new.encode() == vb._dump_header(b)
    # 反过来：Python 建、Python 改密码，Swift 解、再改
    root3 = str(tmp_path / "c")
    key3 = vb.create(root3, pw, iterations=1000, allow_weak_kdf=True)
    vb.change_password(root3, pw, pw2, allow_weak_kdf=True)
    h3 = open(os.path.join(root3, "Spark", "保险箱", ".vault.json"), encoding="utf-8").read()
    assert one({"op": "unlock", "json": h3, "password": pw2})["key"] == b64(key3)
    again = one({"op": "rekey", "json": h3, "old": pw2, "new": "third"})["json"]
    root4 = _vault_root(tmp_path / "d", again)
    assert vb.unlock(root4, "third", allow_weak_kdf=True) == key3


@needs_swiftc
def test_password_length_counts_unicode_scalars():
    e2 = "e\u0301"   # 一个字形、两个码点；NFC 后是 1 个码点
    cases = [("e" * 1024, True), ("e" * 1025, False), (e2 * 600, False), (e2 * 512, True), ("\u00e9" * 1024, True), ("\u00e9" * 1025, False)]
    got = run([{"op": "create", "password": pw, "iterations": 1000} for pw, _ in cases])
    for (pw, ok), g in zip(cases, got):
        assert ("key" in g) == ok, (len(pw), g)
        if not ok:
            assert g == {"error": "badPassword"}


@needs_swiftc
def test_password_length_rule_matches_core_vault_safe():
    """手机 checkNewPassword 和电脑端 core/vault_safe._check_password_arg 对同一批密码的接受/拒绝要一致（原文和 NFC 后码点数都 <= 1024）"""
    from core import vault_safe
    e2 = "e\u0301"
    # 三个"原文长、NFC 短"和"原文短、NFC 长"的边界：\u212b（埃）NFC 后仍是 1 个码点；\ufb01 NFC 不变
    pws = ["a", "e" * 1024, "e" * 1025, e2 * 512, e2 * 513, e2 * 600, "\u00e9" * 1024, "\u00e9" * 1025,
           "\u212b" * 1024, "\u212b" * 1025, "\U0001F600" * 1024, "\U0001F600" * 1025, "\u0958" * 600]
    got = run([{"op": "create", "password": pw, "iterations": 1000} for pw in pws])
    for pw, g in zip(pws, got):
        try:
            vault_safe._check_password_arg(pw)
            py_ok = True
        except vault_safe.VaultUserError:
            py_ok = False
        assert ("key" in g) == py_ok, (len(pw), g, py_ok)


@needs_swiftc
def test_create_random_and_limits():
    a = one({"op": "create", "password": "pw", "iterations": 1000})
    b = one({"op": "create", "password": "pw", "iterations": 1000})
    ha, hb = json.loads(a["json"]), json.loads(b["json"])
    assert a["key"] != b["key"] and ha["kdf"]["salt"] != hb["kdf"]["salt"] and ha["wrapped_key"]["nonce"] != hb["wrapped_key"]["nonce"]
    assert len(ub64(ha["kdf"]["salt"])) == 16 and len(ub64(ha["wrapped_key"]["nonce"])) == 12 and len(ub64(a["key"])) == 32
    got = run([{"op": "create", "password": ""}, {"op": "create", "password": "x" * 1025},
               {"op": "create", "password": "x" * 1024, "iterations": 1000},
               {"op": "create", "password": "pw", "iterations": 1000},
               {"op": "rekey", "json": a["json"], "old": "pw", "new": ""},
               {"op": "rekey", "json": a["json"], "old": "wrong", "new": "n"},
               {"op": "rekey", "json": a["json"], "old": "pw", "new": "x" * 1025}])
    assert got[0] == {"error": "badPassword"} and got[1] == {"error": "badPassword"} and "key" in got[2]
    assert got[4] == {"error": "badPassword"} and got[5] == {"error": "wrongPassword"} and got[6] == {"error": "badPassword"}
    # 默认 600000 次：不开 allowWeakKDF 也能建（App 构建里的行为）
    d = one({"op": "create", "password": "pw"}, weak=False)
    assert json.loads(d["json"])["kdf"]["iterations"] == 600_000
    assert one({"op": "create", "password": "pw", "iterations": 1000}, weak=False) == {"error": "badHeader"}
    assert one({"op": "create", "password": "pw", "iterations": 10_000_001}, weak=True) == {"error": "badHeader"}


@needs_swiftc
def test_rekey_sample_check():
    """B10：给了 sample 就用新头解出的数据密钥解一次这篇，解不开不返回新头"""
    made = one({"op": "create", "password": "pw", "iterations": 1000})
    key = ub64(made["key"])
    fid = "0123456789abcdef"
    good = one({"op": "encrypt", "key": b64(key), "file_id": fid, "plaintext": b64(b"x")})["blob"]
    other = one({"op": "encrypt", "key": b64(bytes(32)), "file_id": fid, "plaintext": b64(b"x")})["blob"]   # 别的数据密钥加密的
    tampered = bytearray(ub64(good))
    tampered[-1] ^= 1
    ok = one({"op": "rekey", "json": made["json"], "old": "pw", "new": "n", "sample": {"file_id": fid, "blob": good}})
    assert "json" in ok and one({"op": "unlock", "json": ok["json"], "password": "n"})["key"] == made["key"]
    for sample, err in (({"file_id": fid, "blob": other}, "tagMismatch"), ({"file_id": fid, "blob": b64(bytes(tampered))}, "tagMismatch"),
                        ({"file_id": "fedcba9876543210", "blob": good}, "tagMismatch"), ({"file_id": "../x", "blob": good}, "badFile"),
                        ({"file_id": fid, "blob": b64(b"SPKENC1")}, "badFile")):
        got = one({"op": "rekey", "json": made["json"], "old": "pw", "new": "n", "sample": sample})
        assert got == {"error": err}, (sample, got)   # 没有 json：不返回新头
    # 旧密码不对比 sample 先报
    assert one({"op": "rekey", "json": made["json"], "old": "bad", "new": "n", "sample": {"file_id": fid, "blob": good}}) == {"error": "wrongPassword"}
    # 不给 sample 照旧
    assert "json" in one({"op": "rekey", "json": made["json"], "old": "pw", "new": "n"})


def test_rekey_sample_has_no_default():
    """rekey 的 sample 没有默认值：每个调用方都得明说，漏传编不过（不会悄悄跳过自检）"""
    src = open(os.path.join(IOS, "Spark", "VaultBox.swift"), encoding="utf-8").read()
    sig = re.search(r"static func rekey\(([^\n]*)\) throws", src).group(1)
    assert "sample: (fileID: String, blob: Data)?" in sig and "= nil" not in sig
    assert "调用方必须自己传 sample" in src

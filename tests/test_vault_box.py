"""core/vault_box：保险箱加密核心。只用 tmp_path，不碰真实笔记库。"""

import base64
import hashlib
import json
import unicodedata
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core import vault_box as vb

FAST = dict(iterations=1000, allow_weak_kdf=True)
WEAK = dict(allow_weak_kdf=True)
VECTORS = Path(__file__).parent / "fixtures" / "vault_box_vectors.json"


def _b64(s):
    return base64.b64decode(s)


def _new(tmp_path, pw="正确的密码"):
    return vb.create(tmp_path, pw, **FAST)


# ---------- 建库、解锁 ----------

def test_create_and_unlock(tmp_path):
    key = _new(tmp_path)
    assert len(key) == 32
    head = json.loads(vb.header_path(tmp_path).read_text("utf-8"))
    assert vb.header_path(tmp_path) == tmp_path / "Spark" / "保险箱" / ".vault.json"
    assert head["version"] == 1
    assert head["kdf"]["algorithm"] == "pbkdf2-sha256"
    assert head["kdf"]["iterations"] == 1000
    assert len(_b64(head["kdf"]["salt"])) == 16
    assert len(_b64(head["wrapped_key"]["nonce"])) == 12
    assert len(_b64(head["wrapped_key"]["ciphertext"])) == 32
    assert len(_b64(head["wrapped_key"]["tag"])) == 16
    assert vb.unlock(tmp_path, "正确的密码", **WEAK) == key
    assert not list(vb.vault_dir(tmp_path).glob(".tmp-*"))


def test_password_nfc_normalized(tmp_path):
    key = vb.create(tmp_path, "café", **FAST)
    assert vb.unlock(tmp_path, unicodedata.normalize("NFC", "café"), **WEAK) == key


def test_wrong_password(tmp_path):
    _new(tmp_path)
    with pytest.raises(vb.WrongPassword):
        vb.unlock(tmp_path, "错的密码", **WEAK)


def test_create_refuses_existing(tmp_path):
    _new(tmp_path)
    before = vb.header_path(tmp_path).read_bytes()
    with pytest.raises(vb.VaultExists):
        _new(tmp_path, "另一个密码")
    assert vb.header_path(tmp_path).read_bytes() == before


def test_unlock_missing(tmp_path):
    with pytest.raises(vb.VaultMissing):
        vb.unlock(tmp_path, "x")


def test_default_iterations_and_weak_guard(tmp_path):
    with pytest.raises(ValueError):
        vb.create(tmp_path, "pw", iterations=1000)
    with pytest.raises(ValueError):
        vb.create(tmp_path, "")
    assert vb.create.__kwdefaults__["iterations"] == 600_000
    _new(tmp_path, "pw")
    with pytest.raises(vb.VaultCorrupt):
        vb.unlock(tmp_path, "pw")  # 文件里 1000 次，没带 allow_weak_kdf 就拒绝


@pytest.mark.parametrize("mutate", [
    lambda h: h.update(version=2),
    lambda h: h["kdf"].update(algorithm="scrypt"),
    lambda h: h["kdf"].update(iterations="1000"),
    lambda h: h["kdf"].update(iterations=vb.MAX_ITERATIONS + 1),
    lambda h: h["kdf"].update(salt="不是base64"),
    lambda h: h["kdf"].update(salt=base64.b64encode(b"short").decode()),
    lambda h: h["wrapped_key"].update(tag=base64.b64encode(b"x" * 15).decode()),
    lambda h: h.pop("wrapped_key"),
])
def test_corrupt_header(tmp_path, mutate):
    _new(tmp_path, "pw")
    p = vb.header_path(tmp_path)
    h = json.loads(p.read_text("utf-8"))
    mutate(h)
    p.write_text(json.dumps(h), "utf-8")
    with pytest.raises(vb.VaultCorrupt):
        vb.unlock(tmp_path, "pw", **WEAK)


def test_header_not_json(tmp_path):
    _new(tmp_path, "pw")
    vb.header_path(tmp_path).write_bytes(b"{not json")
    with pytest.raises(vb.VaultCorrupt):
        vb.unlock(tmp_path, "pw", **WEAK)


# ---------- 改密码 ----------

def test_change_password(tmp_path):
    key = _new(tmp_path, "旧密码")
    fid = vb.write_article(tmp_path, key, "改密码前写的文章".encode())
    old_head = json.loads(vb.header_path(tmp_path).read_text("utf-8"))
    vb.change_password(tmp_path, "旧密码", "新密码🔑", **WEAK)
    new_head = json.loads(vb.header_path(tmp_path).read_text("utf-8"))
    assert new_head["kdf"]["iterations"] == 1000
    assert new_head["kdf"]["salt"] != old_head["kdf"]["salt"]
    with pytest.raises(vb.WrongPassword):
        vb.unlock(tmp_path, "旧密码", **WEAK)
    key2 = vb.unlock(tmp_path, "新密码🔑", **WEAK)
    assert key2 == key
    assert vb.read_article(tmp_path, key2, fid) == "改密码前写的文章".encode()
    assert not list(vb.vault_dir(tmp_path).glob(".tmp-*"))


def test_change_password_wrong_old(tmp_path):
    _new(tmp_path, "旧密码")
    before = vb.header_path(tmp_path).read_bytes()
    with pytest.raises(vb.WrongPassword):
        vb.change_password(tmp_path, "猜的", "新密码", **WEAK)
    assert vb.header_path(tmp_path).read_bytes() == before


# ---------- 文章加解密 ----------

def test_new_file_id():
    ids = {vb.new_file_id() for _ in range(200)}
    assert len(ids) == 200
    assert all(len(i) == 16 and all(c in "0123456789abcdef" for c in i) for i in ids)


def test_encrypt_roundtrip_and_format():
    key = bytes(range(32))
    pt = "正文 🌙\n".encode()
    blob = vb.encrypt(key, "0123456789abcdef", pt)
    assert blob.startswith(b"SPKENC1")
    assert len(blob) == 7 + 12 + len(pt) + 16
    assert vb.decrypt(key, "0123456789abcdef", blob) == pt
    assert vb.encrypt(key, "0123456789abcdef", pt) != blob  # nonce 每次随机


@pytest.mark.parametrize("bad", ["tamper", "wrong_id", "truncate", "truncate_short",
                                 "magic", "wrong_key"])
def test_decrypt_rejects(bad):
    key = bytes(range(32))
    fid = "0123456789abcdef"
    blob = bytearray(vb.encrypt(key, fid, b"some secret text"))
    use_key, use_id = key, fid
    if bad == "tamper":
        blob[25] ^= 0x01
    elif bad == "wrong_id":
        use_id = "fedcba9876543210"
    elif bad == "truncate":
        blob = blob[:-1]
    elif bad == "truncate_short":
        blob = blob[:20]
    elif bad == "magic":
        blob[0:7] = b"SPKENC2"
    elif bad == "wrong_key":
        use_key = bytes(32)
    with pytest.raises(vb.VaultCorrupt):
        vb.decrypt(use_key, use_id, bytes(blob))


def test_write_and_read_article(tmp_path):
    key = _new(tmp_path)
    pt = "---\ntitle: 秘密\n---\n\n正文\r\n🔒\n".encode()
    fid = vb.write_article(tmp_path, key, pt)
    path = tmp_path / "Spark" / "保险箱" / f"{fid}.spark-enc"
    assert path.is_file()
    assert "秘密".encode() not in path.read_bytes()
    assert vb.read_article(tmp_path, key, fid) == pt
    assert vb.write_article(tmp_path, key, b"") != fid
    assert not list(vb.vault_dir(tmp_path).glob(".tmp-*"))


def test_write_article_swapped_file_rejected(tmp_path):
    key = _new(tmp_path)
    a = vb.write_article(tmp_path, key, b"A")
    b = vb.write_article(tmp_path, key, b"B")
    vb.article_path(tmp_path, b).write_bytes(vb.article_path(tmp_path, a).read_bytes())
    with pytest.raises(vb.VaultCorrupt):
        vb.read_article(tmp_path, key, b)


def test_write_article_verify_failure_removes_file(tmp_path, monkeypatch):
    key = _new(tmp_path)
    real = vb.encrypt
    monkeypatch.setattr(vb, "encrypt", lambda k, i, p: real(k, i, p + b"!"))
    with pytest.raises(vb.VaultCorrupt):
        vb.write_article(tmp_path, key, b"original")
    assert not list(vb.vault_dir(tmp_path).glob("*.spark-enc"))
    assert not list(vb.vault_dir(tmp_path).glob(".tmp-*"))


def test_write_article_needs_vault(tmp_path):
    with pytest.raises(vb.VaultMissing):
        vb.write_article(tmp_path, bytes(32), b"x")


def test_read_article_rejects_bad_id(tmp_path):
    key = _new(tmp_path)
    for bad in ["../x", "ABCDEF0123456789", "123", "0123456789abcdef0"]:
        with pytest.raises(ValueError):
            vb.read_article(tmp_path, key, bad)


# ---------- 跨端测试向量 ----------

def _vectors():
    return json.loads(VECTORS.read_text("utf-8"))["vectors"]


def test_vectors_cover_cases():
    vs = _vectors()
    assert len(vs) >= 3
    texts = [v["plaintext"] for v in vs]
    assert any("中" in t or "文" in t for t in texts)
    assert any(any(ord(c) > 0xFFFF for c in t) for t in texts)
    assert "" in texts
    assert all(v["iterations"] == 1000 for v in vs)


@pytest.mark.parametrize("i", range(3))
def test_vectors_match(tmp_path, i):
    v = _vectors()[i]
    salt, data_key, nonce = _b64(v["salt"]), _b64(v["data_key"]), _b64(v["nonce"])
    wk = v["vault_json"]["wrapped_key"]
    assert _b64(v["plaintext_b64"]) == v["plaintext"].encode("utf-8")

    # 1. 内部函数用固定 nonce 生成，逐字节一致
    assert vb._derive(v["password"], salt, v["iterations"]) == _b64(v["wrapping_key"])
    header = vb._header_with(data_key, v["password"], salt, v["iterations"], _b64(wk["nonce"]))
    assert header == v["vault_json"]
    blob = vb._encrypt_with_nonce(data_key, v["file_id"], v["plaintext"].encode(), nonce)
    assert blob == _b64(v["blob"])

    # 2. 不经 vault_box，按方案独立算一遍
    pw = unicodedata.normalize("NFC", v["password"]).encode("utf-8")
    wrapping = hashlib.pbkdf2_hmac("sha256", pw, salt, v["iterations"], 32)
    assert AESGCM(wrapping).decrypt(_b64(wk["nonce"]), _b64(wk["ciphertext"]) + _b64(wk["tag"]),
                                    b"SPKVAULT1") == data_key
    raw = _b64(v["blob"])
    assert raw[:7] == b"SPKENC1" and raw[7:19] == nonce
    assert AESGCM(data_key).decrypt(nonce, raw[19:], b"SPKENC1" + v["file_id"].encode()) \
        == v["plaintext"].encode()

    # 3. 走公开接口能解开
    p = vb.header_path(tmp_path)
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(v["vault_json"]), "utf-8")
    key = vb.unlock(tmp_path, v["password"], **WEAK)
    assert key == data_key
    vb.article_path(tmp_path, v["file_id"]).write_bytes(raw)
    assert vb.read_article(tmp_path, key, v["file_id"]) == v["plaintext"].encode()

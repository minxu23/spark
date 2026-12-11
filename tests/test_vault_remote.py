"""保险箱手机任务（core/vault_remote：/api/v1/tasks 的 vault_put、vault_take、vault_init、vault_rekey）。

假笔记库用 tests/test_vault_server 的 lib（tmp_path，废纸篓和设置目录都在临时目录）；手机那一侧在测试里自己算：
加密、打包、指纹都不调 vault_remote 里的函数（独立核对）。
"""

import base64
import errno
import hashlib
import json
import os
import uuid

import pytest

from core import clips, layout, remote_tasks, vault_box, vault_events, vault_remote, vault_safe
from core.api_v1 import app as api_app
from tests.test_vault_server import (BODY_WORD, CLIP, FEED, IMG, PW, SHARED, TITLE, _create, _feed_lib,  # noqa: F401
                                     _visible_files, lib)

HOST = {"Host": "127.0.0.1:8760"}
V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}
FID = "0123456789abcdef"


@pytest.fixture(autouse=True)
def _own_jobs(monkeypatch):
    """提交的任务记在注册表的 organize 类：用自己的表，别留给别的测试文件。"""
    from core import organize_remote
    monkeypatch.setattr(organize_remote, "_JOBS", {})


@pytest.fixture
def v1():
    return api_app.create_app(api_app.LOCAL).test_client()


def _w():
    return {**HOST, **V, "Idempotency-Key": uuid.uuid4().hex}


def _op():
    return uuid.uuid4().hex[:12]


def submit(v1, kind, params):
    return v1.post("/tasks", json={"kind": kind, "params": params}, headers=_w())


def _result(r):
    assert r.status_code == 202, r.get_json()
    return r.get_json()["result"]


def _canon(v):
    return hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _key(root):
    return bytes(vault_safe.SESSION.key_copy(str(root)))


def _esha(root, fid):
    p = vault_box.article_path(str(root), fid)
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "0" * 64


def _vsha(root):
    return hashlib.sha256(vault_box.header_path(str(root)).read_bytes()).hexdigest()


def phone_put(root, key, rel, file_id=FID):
    """手机一侧：读文章和附属数据 → 打包 → 加密，并给出指纹（跟电脑端放进用同一个包格式）。"""
    g = vault_safe._gather(str(root), rel, str(root / rel))
    item = {"format": vault_safe.PACKAGE_FORMAT, "version": 1, "kind": vault_safe.kind_of(rel), "path": rel,
            "title": TITLE, "date": "", "source": "", "url": "", "added_at": "2026-12-05T10:00:00+0000",
            "files": g["files"], "records": {"feed_row": g["feed_row"], "tags": g["tag_doc"], "excerpts": g["excerpts"]}}
    blob = vault_box.encrypt(key, file_id, vault_safe.pack(item))
    hashes = {"article": hashlib.sha256((root / rel).read_bytes()).hexdigest(),
              "attachments": {f["path"]: hashlib.sha256(base64.b64decode(f["data"])).hexdigest() for f in g["files"][1:]},
              "feed_row": _canon(g["feed_row"]) if g["feed_row"] else None,
              "tags": _canon(g["tag_doc"]) if g["tag_doc"] is not None else None,
              "excerpts": _canon(g["excerpts"]) if g["excerpts"] else None}
    return {"op_id": _op(), "file_id": file_id, "rel": rel, "blob": base64.b64encode(blob).decode(), "hashes": hashes,
            "vault_sha256": _vsha(root)}, item


@pytest.fixture
def env(lib, v1):
    _create()
    return lib["root"], _key(lib["root"]), v1


# ---------------------------------------------------------------- vault_put

def test_放进_密文逐字节是手机给的_原文和附属数据照电脑端的办法处理(env, lib):
    root, key, v1 = env
    body, item = phone_put(root, key, CLIP)
    original = (root / CLIP).read_bytes()
    res = _result(submit(v1, "vault_put", body))
    assert res["status"] == "applied" and res["file_id"] == FID and res["duplicate"] is False
    assert (root / "Spark/保险箱" / f"{FID}.spark-enc").read_bytes() == base64.b64decode(body["blob"])
    assert not (root / CLIP).exists()
    assert os.listdir(lib["trash"]).count("20261109_clip.md") == 1
    assert (lib["trash"] / "20261109_clip.md").read_bytes() == original
    assert (root / f"Spark/剪藏/attachments/{SHARED}").exists(), "别的文章还引用的附件留着"
    assert not (root / f"Spark/剪藏/attachments/{IMG}").exists()
    assert TITLE not in (root / "Spark/摘录.md").read_text(encoding="utf-8")
    for p, b in _visible_files(root):
        assert TITLE.encode() not in b and BODY_WORD.encode() not in b, p
    assert vault_safe.read_item(str(root), key, FID)["path"] == CLIP    # 电脑解得开手机加的密文
    assert clips.deleted_shas(str(root), CLIP), "墓碑记上了"


def test_放进_信息文章_处理记录那一行去掉标题(env, lib):
    root, key, v1 = env
    folder, row = _feed_lib(root)
    body, _ = phone_put(root, key, FEED)
    assert body["hashes"]["feed_row"] and body["hashes"]["tags"]
    assert _result(submit(v1, "vault_put", body))["status"] == "applied"
    m = json.loads((folder / ".manifest.json").read_text())
    assert m["entries"]["g1"]["deleted"] is True and TITLE not in json.dumps(m, ensure_ascii=False)


@pytest.mark.parametrize("what", ["article", "attachment", "attachment_gone", "excerpt", "tag", "feed_row"])
def test_放进_指纹跟电脑上现状对不上_拒收_什么都没动(env, what):
    root, key, v1 = env
    if what == "feed_row":
        folder, row = _feed_lib(root)
        rel = FEED
    else:
        rel = CLIP
    body, _ = phone_put(root, key, rel)   # 手机拿到的是旧版本；之后电脑上又改了
    if what == "article":
        (root / rel).write_bytes((root / rel).read_bytes() + "\n新写的一行\n".encode())
    elif what == "attachment":
        (root / f"Spark/剪藏/attachments/{IMG}").write_bytes(b"changed")
    elif what == "attachment_gone":
        (root / f"Spark/剪藏/attachments/{IMG}").unlink()
    elif what == "excerpt":
        p = root / "Spark/摘录.md"
        p.write_text(p.read_text(encoding="utf-8").replace("> " + BODY_WORD, "> 改过的摘录"), encoding="utf-8")
    elif what == "tag":
        from core import tags
        tags.update(str(root), lambda idx: idx["docs"].__setitem__(layout.spark_rel(rel), ["新标签"]))
    elif what == "feed_row":
        mp = folder / ".manifest.json"
        m = json.loads(mp.read_text())
        m["entries"]["g1"]["rank"] = 9
        mp.write_text(json.dumps(m, ensure_ascii=False))
    snapshot = {p: b for p, b in _visible_files(root)}
    r = submit(v1, "vault_put", body)
    want = vault_remote.ATTACH_MESSAGE if what == "attachment_gone" else "电脑上的这篇比手机上的新，同步后再放"
    assert r.status_code == 400 and r.get_json()["error"]["message"] == want, r.get_json()
    assert {p: b for p, b in _visible_files(root)} == snapshot
    assert vault_box.list_ids(root) == []
    assert vault_remote.get_record(body["op_id"]) is None, "被拒收的不记，同步后用同一个 op_id 还能再交"


def test_放进_blob和参数不合规_400(env, monkeypatch):
    root, key, v1 = env
    good, _ = phone_put(root, key, CLIP)
    blob = base64.b64decode(good["blob"])
    cases = [
        ({"blob": "不是base64!!"}, "base64"),
        ({"blob": base64.b64encode(b"NOTMAGIC" + blob[7:]).decode()}, "SPKENC1"),
        ({"blob": base64.b64encode(blob[:20]).decode()}, "SPKENC1"),
        ({"file_id": "ABCDEF0123456789"}, "file_id"),
        ({"file_id": "../../etc/passwd"}, "file_id"),
        ({"rel": "Spark/剪藏/../../x.md"}, "rel"),
        ({"rel": "Spark/剪藏/../保险箱/x.md"}, "rel"),
        ({"rel": "Spark/保险箱/.vault.json"}, "保险箱"),
        ({"rel": "/etc/x.md"}, "rel"),
        ({"rel": "Spark/会议/某会/x.md"}, "只有剪藏"),
        ({"hashes": {"article": "x"}}, "hashes"),
        ({"hashes": dict(good["hashes"], article="zz")}, "hashes.article"),
        ({"op_id": "nothex"}, "op_id"),
    ]
    for patch, why in cases:
        r = submit(v1, "vault_put", {**good, **patch})
        assert r.status_code == 400 and why in r.get_json()["error"]["message"], (patch, r.get_json())
    assert (root / CLIP).is_file() and vault_box.list_ids(root) == []
    monkeypatch.setattr(vault_remote, "MAX_BLOB_BYTES", 100)
    r = submit(v1, "vault_put", good)
    assert r.status_code == 400 and "MB" in r.get_json()["error"]["message"]


def test_放进_没建保险箱_拒收(lib, v1):
    body = {"op_id": _op(), "file_id": FID, "rel": CLIP, "blob": base64.b64encode(vault_box.MAGIC + bytes(40)).decode(),
            "hashes": {"article": "0" * 64, "attachments": {}, "feed_row": None, "tags": None, "excerpts": None},
            "vault_sha256": "0" * 64}
    r = submit(v1, "vault_put", body)
    assert r.status_code == 400 and r.get_json()["error"]["message"] == "还没有建保险箱"


def test_放进_同一个op_id只执行一次(env):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    first = _result(submit(v1, "vault_put", body))
    again = _result(submit(v1, "vault_put", body))
    assert first["duplicate"] is False and again["duplicate"] is True and again["status"] == "applied"
    assert vault_box.list_ids(root) == [FID]


def test_放进_回包没送到_换个op_id重交按成功算(env, lib):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    _result(submit(v1, "vault_put", body))
    again = _result(submit(v1, "vault_put", dict(body, op_id=_op())))
    assert again["status"] == "applied" and again["duplicate"] is False   # 原文已不在：补做收尾，不再回 noop
    other = dict(body, op_id=_op(), blob=base64.b64encode(vault_box.MAGIC + bytes(60)).decode())
    r = submit(v1, "vault_put", other)
    assert r.status_code == 400 and "已经有另一篇" in r.get_json()["error"]["message"]


def test_放进_写文件出错回503_修好以后同一个op_id能再交(env, lib, monkeypatch):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    real = remote_tasks._to_trash
    monkeypatch.setattr(remote_tasks, "_to_trash", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EIO, "boom")))
    r = submit(v1, "vault_put", body)
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "store_unavailable", r.get_json()
    assert (root / CLIP).is_file() and vault_box.list_ids(root) == [], "撤回了：原文在，密文没留"
    monkeypatch.setattr(remote_tasks, "_to_trash", real)
    assert _result(submit(v1, "vault_put", body))["status"] == "applied"
    assert not (root / CLIP).exists()


def test_放进_撤回时放回失败_密文留着_回503_重交按成功算(env, lib, monkeypatch):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    real = remote_tasks._to_trash
    calls = []

    def flaky(full, kind="remove"):
        calls.append(full)
        if len(calls) == 2:
            raise OSError(errno.EIO, "boom")
        return real(full, kind)
    monkeypatch.setattr(remote_tasks, "_to_trash", flaky)
    monkeypatch.setattr(vault_safe, "_put_back", lambda d, f: (_ for _ in ()).throw(OSError(errno.EIO, "pb")))
    r = submit(v1, "vault_put", body)
    assert r.status_code == 503 and "废纸篓" in r.get_json()["error"]["message"]
    assert vault_box.list_ids(root) == [FID] and not (root / CLIP).exists()
    monkeypatch.setattr(remote_tasks, "_to_trash", real)
    assert _result(submit(v1, "vault_put", body))["status"] == "applied"   # 补跑 _finish_put，不是 noop
    assert clips.deleted_shas(str(root), CLIP), "墓碑补上了"


def test_放进_事件发vault_put(env):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    with vault_events.record() as rec:
        _result(submit(v1, "vault_put", body))
    assert set(rec) == {("vault_put", "new"), ("vault_put", "remove"), ("vault_put", "edit")} or \
        {("vault_put", "new"), ("vault_put", "remove")} <= set(rec)
    assert all(s == "vault_put" for s, _k in rec)


# ---------------------------------------------------------------- vault_take

def _put_by_server(root, key, rel=CLIP):
    from tests.test_reader import _client
    r = _client().post("/read/api/vault/put", json={"path": rel[len("Spark/"):]})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["id"]


def test_取出_照手机交来的包写回_密文进废纸篓(env, lib):
    root, key, v1 = env
    original = (root / CLIP).read_bytes()
    att = (root / f"Spark/剪藏/attachments/{IMG}").read_bytes()
    fid = _put_by_server(root, key)
    item = vault_safe.read_item(str(root), key, fid)    # 手机解密后的包
    res = _result(submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": _esha(root, fid)}))
    assert res["status"] == "applied" and res["path"] == CLIP
    assert (root / CLIP).read_bytes() == original
    assert (root / f"Spark/剪藏/attachments/{IMG}").read_bytes() == att
    assert "摘录" in (root / "Spark/摘录.md").read_text(encoding="utf-8") and TITLE in (root / "Spark/摘录.md").read_text(encoding="utf-8")
    assert vault_box.list_ids(root) == [] and f"{fid}.spark-enc" in os.listdir(lib["trash"])
    assert not clips.deleted_shas(str(root), CLIP)


def test_取出_信息文章_处理记录整行放回(env):
    root, key, v1 = env
    folder, row = _feed_lib(root)
    data = (root / FEED).read_bytes()
    fid = _put_by_server(root, key, FEED)
    item = vault_safe.read_item(str(root), key, fid)
    assert _result(submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": _esha(root, fid)}))["status"] == "applied"
    assert (root / FEED).read_bytes() == data
    assert json.loads((folder / ".manifest.json").read_text())["entries"]["g1"] == row


def test_取出_电脑上没有密文_照样写回_只记警告(env):
    root, key, v1 = env
    fid = _put_by_server(root, key)
    item = vault_safe.read_item(str(root), key, fid)
    (root / "Spark/保险箱" / f"{fid}.spark-enc").unlink()
    res = _result(submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": _esha(root, fid)}))
    assert res["status"] == "applied" and any("没有保险箱里这篇的密文" in w for w in res["warnings"])
    assert (root / CLIP).is_file()


def _b(data):
    return base64.b64encode(data).decode()


def _bad_items(item):
    import copy
    out = {}
    x = copy.deepcopy(item); x["files"][0]["sha256"] = "0" * 64; out["文章 sha 不对"] = x
    x = copy.deepcopy(item); x["files"][1]["data"] = _b(b"tampered"); out["附件内容被改"] = x
    x = copy.deepcopy(item); del x["files"][0]["sha256"]; out["没带 sha256"] = x
    x = copy.deepcopy(item); x["path"] = x["files"][0]["path"] = "Spark/剪藏/../../逃出去.md"; out["路径穿越"] = x
    x = copy.deepcopy(item); x["path"] = x["files"][0]["path"] = "Spark/保险箱/x.md"; out["指向保险箱"] = x
    x = copy.deepcopy(item); x["files"][1]["path"] = "Spark/剪藏/attachments/../../../x.jpg"; out["附件路径穿越"] = x
    x = copy.deepcopy(item); x["files"][1]["path"] = "Spark/论文/attachments/a.jpg"; out["附件不在自己文件夹"] = x
    x = copy.deepcopy(item); x["format"] = "别的"; out["格式不对"] = x
    x = copy.deepcopy(item); x["version"] = 99; out["版本太高"] = x
    x = copy.deepcopy(item); x["records"]["tags"] = "不是列表"; out["records.tags"] = x
    x = copy.deepcopy(item); x["records"]["excerpts"] = [1, 2]; out["records.excerpts"] = x
    x = copy.deepcopy(item); x["records"]["feed_row"] = {"id": 1}; out["records.feed_row"] = x
    x = copy.deepcopy(item); x["kind"] = "paper"; out["kind 对不上"] = x
    return out


def test_取出_包不合规_400_什么都没写(env, lib):
    root, key, v1 = env
    fid = _put_by_server(root, key)
    item = vault_safe.read_item(str(root), key, fid)
    snapshot = {p: b for p, b in _visible_files(root)}
    for why, bad in _bad_items(item).items():
        r = submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": bad, "enc_sha256": _esha(root, fid)})
        assert r.status_code == 400, (why, r.get_json())
    assert r.get_json()["error"]["code"] == "invalid_request"
    assert {p: b for p, b in _visible_files(root)} == snapshot
    assert not (lib["root"].parent / "逃出去.md").exists()
    assert vault_box.list_ids(root) == [fid]
    r = submit(v1, "vault_take", {"op_id": _op(), "file_id": "xx", "item": item, "enc_sha256": _esha(root, fid)})
    assert r.status_code == 400 and "file_id" in r.get_json()["error"]["message"]


def test_取出_原路径被占_加后缀_同一个op_id只执行一次(env):
    root, key, v1 = env
    fid = _put_by_server(root, key)
    item = vault_safe.read_item(str(root), key, fid)
    (root / CLIP).write_text("占位", encoding="utf-8")
    p = {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": _esha(root, fid)}
    res = _result(submit(v1, "vault_take", p))
    assert res["path"] == "Spark/剪藏/20261109_clip 2.md"
    again = _result(submit(v1, "vault_take", p))
    assert again["duplicate"] is True and again["path"] == res["path"]
    assert not (root / "Spark/剪藏/20261109_clip 3.md").exists()


def test_取出_写回失败_回503_保险箱那份没动(env, monkeypatch):
    root, key, v1 = env
    fid = _put_by_server(root, key)
    item = vault_safe.read_item(str(root), key, fid)
    real = vault_safe._write_new
    n = []

    def flaky(p, d):
        n.append(p)
        if len(n) == 2:
            raise OSError(errno.ENOSPC, "full")
        return real(p, d)
    monkeypatch.setattr(vault_safe, "_write_new", flaky)
    r = submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": _esha(root, fid)})
    assert r.status_code == 503, r.get_json()
    assert not (root / CLIP).exists() and vault_box.list_ids(root) == [fid]


def test_取出_事件发vault_take(env):
    root, key, v1 = env
    fid = _put_by_server(root, key)
    item = vault_safe.read_item(str(root), key, fid)
    with vault_events.record() as rec:
        _result(submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": _esha(root, fid)}))
    assert ("vault_take", "new") in rec and all(s == "vault_take" for s, _k in rec)


# ---------------------------------------------------------------- vault_init、vault_rekey

def _header_text(tmp_path, password, name="phone"):
    """手机一侧建的保险箱头（原文）。"""
    d = tmp_path / name
    vault_box.create(d, password, iterations=1000, allow_weak_kdf=True)
    return vault_box.header_path(d).read_text(encoding="utf-8")


def test_初始化_没有才写_逐字节照手机给的(lib, v1, tmp_path):
    root = lib["root"]
    text = _header_text(tmp_path, "手机密码")
    res = _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": text}))
    assert res["status"] == "applied"
    path = root / "Spark/保险箱/.vault.json"
    assert path.read_text(encoding="utf-8") == text and res["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert vault_safe.SESSION.unlock(str(root), "手机密码") is None
    r = submit(v1, "vault_init", {"op_id": _op(), "vault_json": _header_text(tmp_path, "另一个", "phone2")})
    assert r.status_code == 400 and "已经有保险箱" in r.get_json()["error"]["message"]
    assert path.read_text(encoding="utf-8") == text


def test_初始化_对象写法_电脑按自己的排版写(lib, v1, tmp_path):
    text = _header_text(tmp_path, "pw")
    res = _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": json.loads(text)}))
    path = lib["root"] / "Spark/保险箱/.vault.json"
    assert json.loads(path.read_text()) == json.loads(text) and res["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_初始化_保险箱头不合规_拒收(lib, v1, tmp_path, monkeypatch):
    good = json.loads(_header_text(tmp_path, "pw"))
    import copy
    bads = []
    x = copy.deepcopy(good); x["version"] = 2; bads.append(x)
    x = copy.deepcopy(good); x["kdf"]["algorithm"] = "md5"; bads.append(x)
    x = copy.deepcopy(good); x["kdf"]["iterations"] = 99999999999; bads.append(x)
    x = copy.deepcopy(good); x["kdf"]["salt"] = "###"; bads.append(x)
    x = copy.deepcopy(good); x["wrapped_key"]["tag"] = base64.b64encode(b"short").decode(); bads.append(x)
    bads += ["不是 JSON", "[1, 2]", 5, None]
    for b in bads:
        r = submit(v1, "vault_init", {"op_id": _op(), "vault_json": b})
        assert r.status_code == 400, (b, r.get_json())
    monkeypatch.setattr(vault_safe, "TEST_KDF_ITERATIONS", None)   # 正式环境：1000 次太弱，拒收
    r = submit(v1, "vault_init", {"op_id": _op(), "vault_json": good})
    assert r.status_code == 400 and "迭代次数" in r.get_json()["error"]["message"]
    assert not vault_box.exists(lib["root"])


def test_换密码_sha256相符才替换(lib, v1, tmp_path):
    root = lib["root"]
    old_text = _header_text(tmp_path, "旧密码")
    _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": old_text}))
    old_sha = hashlib.sha256(old_text.encode()).hexdigest()
    d = tmp_path / "phone"
    vault_box.change_password(d, "旧密码", "新密码", allow_weak_kdf=True)
    new_text = vault_box.header_path(d).read_text(encoding="utf-8")
    r = submit(v1, "vault_rekey", {"op_id": _op(), "old_sha256": "0" * 64, "vault_json": new_text})
    assert r.status_code == 400 and "不一样" in r.get_json()["error"]["message"]
    assert (root / "Spark/保险箱/.vault.json").read_text(encoding="utf-8") == old_text
    res = _result(submit(v1, "vault_rekey", {"op_id": _op(), "old_sha256": old_sha, "vault_json": new_text}))
    assert res["status"] == "applied" and (root / "Spark/保险箱/.vault.json").read_text(encoding="utf-8") == new_text
    with pytest.raises(vault_box.WrongPassword):
        vault_box.unlock(root, "旧密码", allow_weak_kdf=True)
    vault_box.unlock(root, "新密码", allow_weak_kdf=True)
    again = submit(v1, "vault_rekey", {"op_id": _op(), "old_sha256": old_sha, "vault_json": old_text})
    assert again.status_code == 400, "旧 sha 已经不是现在的：不能把头换回去"


def test_换密码_没有保险箱_拒收(lib, v1, tmp_path):
    r = submit(v1, "vault_rekey", {"op_id": _op(), "old_sha256": "0" * 64, "vault_json": _header_text(tmp_path, "x")})
    assert r.status_code == 400 and "还没有保险箱" in r.get_json()["error"]["message"]


def test_建库换密码_事件发vault的edit(lib, v1, tmp_path):
    with vault_events.record() as rec:
        _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": _header_text(tmp_path, "x")}))
    assert rec == [("vault", "edit")]


# ---------------------------------------------------------------- 只走直连、参数白名单、请求体上限

def test_保险箱任务不能经GitHub或发件箱进来(lib, v1):
    for kind in vault_remote.TYPES:
        with pytest.raises(remote_tasks.TaskError):
            remote_tasks.parse_task({"type": kind})
    r = v1.post("/sync/item", json={"type": "vault_take", "path": "Spark/剪藏/x.md"}, headers=_w())
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "unknown_type"
    from core.api_v1 import sync as sync_api, tasks
    assert not set(vault_remote.TYPES) & set(sync_api.ITEM_TYPES)
    assert set(vault_remote.TYPES) <= set(tasks.submit_kinds())


def test_参数白名单_多余的键回400(lib, v1):
    r = submit(v1, "vault_init", {"op_id": _op(), "vault_json": {}, "path": "x"})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "unknown_param"
    r = submit(v1, "vault_take", {"op_id": _op(), "file_id": FID, "item": {}, "backend": "x"})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "unknown_param"


def test_请求体上限_保险箱的放宽_别的任务仍按1MB(lib, v1):
    big = "x" * (2 * 1024 * 1024)
    r = submit(v1, "organize_undo", {"op_id": _op(), "pad": big})
    assert r.status_code in (400, 413)
    r = submit(v1, "organize_undo", {"op_id": _op()})
    assert r.status_code == 202
    r = submit(v1, "vault_init", {"op_id": _op(), "vault_json": big})   # 保险箱的请求体放行到服务端自己的核对，不是 413
    assert r.status_code == 400 and r.get_json()["error"]["code"] in ("invalid_request", "unknown_param")
    assert "太大" in r.get_json()["error"]["message"]


def test_取出_上次写回了但记录没记上_再交按成功算_不写第二份(env, monkeypatch):
    root, key, v1 = env
    fid = _put_by_server(root, key)
    item = vault_safe.read_item(str(root), key, fid)
    monkeypatch.setattr(vault_remote, "_put_record", lambda rec: False)
    first = _result(submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": _esha(root, fid)}))
    assert first["status"] == "applied"
    again = _result(submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": _esha(root, fid)}))
    assert again["status"] == "noop" and again["path"] == CLIP
    assert not (root / "Spark/剪藏/20261109_clip 2.md").exists()


# ---------------------------------------------------------------- 定稿修改（复核后）

def test_放进_手机的保险箱头跟电脑的不是同一个_400_原文不动(env):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    snapshot = {p: b for p, b in _visible_files(root)}
    r = submit(v1, "vault_put", dict(body, vault_sha256="1" * 64))
    assert r.status_code == 400 and r.get_json()["error"]["message"] == "手机和电脑的保险箱不是同一个，同步后再放"
    assert (root / CLIP).is_file() and {p: b for p, b in _visible_files(root)} == snapshot
    assert vault_box.list_ids(root) == []
    bad = {k: v for k, v in body.items() if k != "vault_sha256"}
    assert submit(v1, "vault_put", bad).status_code == 400


def test_放进_手机少报一张图_拒收_原文原图都不动(env):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    assert body["hashes"]["attachments"]
    body["hashes"]["attachments"] = {}
    snapshot = {p: b for p, b in _visible_files(root)}
    r = submit(v1, "vault_put", body)
    assert r.status_code == 400 and r.get_json()["error"]["message"] == "手机上这篇的图片不全，同步后再放"
    assert (root / CLIP).is_file() and (root / f"Spark/剪藏/attachments/{IMG}").is_file()
    assert {p: b for p, b in _visible_files(root)} == snapshot and vault_box.list_ids(root) == []


def test_放进_手机多报一张图_也拒收(env):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    body["hashes"]["attachments"]["Spark/剪藏/attachments/多的.jpg"] = "2" * 64
    r = submit(v1, "vault_put", body)
    assert r.status_code == 400 and r.get_json()["error"]["message"] == "手机上这篇的图片不全，同步后再放"
    assert (root / CLIP).is_file()


def test_放进_密文已在_原文还在_hashes对得上_照常提交不重写密文(env):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    enc = vault_box.article_path(str(root), FID)
    enc.parent.mkdir(parents=True, exist_ok=True)
    enc.write_bytes(base64.b64decode(body["blob"]))
    mtime = enc.stat().st_mtime_ns
    res = _result(submit(v1, "vault_put", body))
    assert res["status"] == "applied" and not (root / CLIP).exists()
    assert enc.stat().st_mtime_ns == mtime and enc.read_bytes() == base64.b64decode(body["blob"])
    assert clips.deleted_shas(str(root), CLIP)


def test_放进_密文已在_原文不在_补做收尾_跑两次结果相同(env, lib):
    from core import tags
    root, key, v1 = env
    folder, row = _feed_lib(root)
    body, _ = phone_put(root, key, FEED)
    # 模拟做了一半：密文写了，原文进了废纸篓，其余没动
    enc = vault_box.article_path(str(root), FID)
    enc.parent.mkdir(parents=True, exist_ok=True)
    enc.write_bytes(base64.b64decode(body["blob"]))
    (root / FEED).unlink()
    assert "g1" in json.loads((folder / ".manifest.json").read_text())["entries"]
    assert layout.spark_rel(FEED) in tags.load(str(root))["docs"]
    first = _result(submit(v1, "vault_put", body))
    assert first["status"] == "applied"
    m1 = json.loads((folder / ".manifest.json").read_text())["entries"]["g1"]
    assert m1["deleted"] is True and TITLE not in json.dumps(m1, ensure_ascii=False)
    assert layout.spark_rel(FEED) not in tags.load(str(root))["docs"]
    assert clips.deleted_shas(str(root), FEED)
    snapshot = {p: b for p, b in _visible_files(root)}
    second = _result(submit(v1, "vault_put", dict(body, op_id=_op())))
    assert second["status"] == "applied" and not second["warnings"]
    assert {p: b for p, b in _visible_files(root)} == snapshot
    assert json.loads((folder / ".manifest.json").read_text())["entries"]["g1"].get("deleted") is True


def test_放进_密文已在_原文不在_仍在原处的附件移进废纸篓_别处还引用的留着(env, lib):
    root, key, v1 = env
    body, _ = phone_put(root, key, CLIP)
    enc = vault_box.article_path(str(root), FID)
    enc.parent.mkdir(parents=True, exist_ok=True)
    enc.write_bytes(base64.b64decode(body["blob"]))
    (root / CLIP).unlink()
    _result(submit(v1, "vault_put", body))
    assert not (root / f"Spark/剪藏/attachments/{IMG}").exists()
    assert (root / f"Spark/剪藏/attachments/{SHARED}").exists()
    assert IMG in os.listdir(lib["trash"])
    assert TITLE not in (root / "Spark/摘录.md").read_text(encoding="utf-8"), "摘录补去掉了"
    assert clips.deleted_shas(str(root), CLIP)


def test_取出_电脑上的密文跟手机解的不是同一份_400(env):
    root, key, v1 = env
    fid = _put_by_server(root, key)
    item = vault_safe.read_item(str(root), key, fid)
    snapshot = {p: b for p, b in _visible_files(root)}
    r = submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item, "enc_sha256": "3" * 64})
    assert r.status_code == 400 and r.get_json()["error"]["message"] == "电脑上的这篇已经更新过，同步后再取出"
    assert {p: b for p, b in _visible_files(root)} == snapshot and vault_box.list_ids(root) == [fid]
    r = submit(v1, "vault_take", {"op_id": _op(), "file_id": fid, "item": item})
    assert r.status_code == 400   # 没带 enc_sha256


def test_换密码_旧头先复制进废纸篓_再替换(lib, v1, tmp_path):
    root = lib["root"]
    old_text = _header_text(tmp_path, "旧密码")
    _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": old_text}))
    d = tmp_path / "phone"
    vault_box.change_password(d, "旧密码", "新密码", allow_weak_kdf=True)
    new_text = vault_box.header_path(d).read_text(encoding="utf-8")
    _result(submit(v1, "vault_rekey", {"op_id": _op(), "old_sha256": hashlib.sha256(old_text.encode()).hexdigest(),
                                       "vault_json": new_text}))
    backups = [n for n in os.listdir(lib["trash"]) if n.startswith("vault-头 ") and n.endswith(".json")]
    assert len(backups) == 1 and (lib["trash"] / backups[0]).read_text(encoding="utf-8") == old_text


def test_换密码_废纸篓复制失败_回503_不替换(lib, v1, tmp_path, monkeypatch):
    import shutil
    root = lib["root"]
    old_text = _header_text(tmp_path, "旧密码")
    _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": old_text}))
    d = tmp_path / "phone"
    vault_box.change_password(d, "旧密码", "新密码", allow_weak_kdf=True)
    new_text = vault_box.header_path(d).read_text(encoding="utf-8")
    monkeypatch.setattr(shutil, "copy2", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EIO, "boom")))
    r = submit(v1, "vault_rekey", {"op_id": _op(), "old_sha256": hashlib.sha256(old_text.encode()).hexdigest(),
                                   "vault_json": new_text})
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "store_unavailable"
    assert (root / "Spark/保险箱/.vault.json").read_text(encoding="utf-8") == old_text


def test_换密码_头已经是新头_回noop_不再备份(lib, v1, tmp_path):
    root = lib["root"]
    old_text = _header_text(tmp_path, "旧密码")
    _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": old_text}))
    d = tmp_path / "phone"
    vault_box.change_password(d, "旧密码", "新密码", allow_weak_kdf=True)
    new_text = vault_box.header_path(d).read_text(encoding="utf-8")
    p = {"old_sha256": hashlib.sha256(old_text.encode()).hexdigest(), "vault_json": new_text}
    assert _result(submit(v1, "vault_rekey", dict(p, op_id=_op())))["status"] == "applied"
    again = _result(submit(v1, "vault_rekey", dict(p, op_id=_op())))
    assert again["status"] == "noop" and again["sha256"] == hashlib.sha256(new_text.encode()).hexdigest()
    assert len([n for n in os.listdir(lib["trash"]) if n.startswith("vault-头 ")]) == 1


def test_初始化_已有同样逐字节的头回noop_不一样拒收(lib, v1, tmp_path):
    text = _header_text(tmp_path, "pw")
    assert _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": text}))["status"] == "applied"
    again = _result(submit(v1, "vault_init", {"op_id": _op(), "vault_json": text}))
    assert again["status"] == "noop" and again["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    r = submit(v1, "vault_init", {"op_id": _op(), "vault_json": _header_text(tmp_path, "别的", "p2")})
    assert r.status_code == 400


def test_大小上限统一36MB():
    assert vault_safe.MAX_PACKAGE_BYTES == 36 * 1024 * 1024
    assert vault_remote.MAX_BLOB_BYTES == vault_safe.MAX_PACKAGE_BYTES + 35
    assert vault_box.NONCE_LEN + vault_box.TAG_LEN + len(vault_box.MAGIC) == 35
    with pytest.raises(vault_safe.VaultUserError, match="这篇连图片超过 36 MB，放不进保险箱"):
        vault_safe.pack_checked({"x": "a" * (vault_safe.MAX_PACKAGE_BYTES + 1)})
    assert len(vault_safe.pack_checked({"x": "a"})) > 0


def test_模型改写后超过上限_取出路径用同一个pack上限(monkeypatch):
    monkeypatch.setattr(vault_safe, "MAX_PACKAGE_BYTES", 50)
    with pytest.raises(vault_safe.VaultUserError):
        vault_safe.pack_checked({"files": ["x" * 100]})


def test_密码长度_原文和NFC码点数都不超过1024(lib):
    from core import vault
    e = "e\u0301" * 600      # NFC 后 600 码点，原文 1200
    assert len(e) == 1200 and len(__import__("unicodedata").normalize("NFC", e)) == 600
    with pytest.raises(vault_safe.VaultUserError, match="太长"):
        vault_safe._check_password_arg(e)
    vault_safe._check_password_arg("a" * 1024)
    with pytest.raises(vault_safe.VaultUserError, match="太长"):
        vault_safe._check_password_arg("a" * 1025)
    root = str(lib["root"])
    vault_safe.SESSION.lock()
    with pytest.raises(vault_safe.VaultUserError, match="太长"):
        vault_safe.SESSION.create(root, e) if not vault_box.exists(root) else None
        vault_safe.SESSION.unlock(root, e)
    with pytest.raises(vault_safe.VaultUserError, match="太长"):
        vault_safe.SESSION.change_password(root, e, "新密码")
    with pytest.raises(vault_safe.VaultUserError, match="太长"):
        vault_safe.SESSION.change_password(root, "旧", e)



def test_放进_这篇有旁路备注_拒收_备注和原文都不动(env):
    """审核 B3：手机的包里没有 records.remark，放进去会让明文备注留在 .remarks.json。临时办法：电脑上放。"""
    from core import remarks
    root, key, v1 = env
    folder, row = _feed_lib(root)
    body, _ = phone_put(root, key, FEED)
    remarks.update_side(lambda d: d["items"].update({"g1": {"folder": "信息/某订阅", "note": "秘密备注", "at": 1}}), str(root))
    snapshot = {p: b for p, b in _visible_files(root)}
    r = submit(v1, "vault_put", body)
    assert r.status_code == 400 and "先在电脑上放进保险箱" in r.get_json()["error"]["message"], r.get_json()
    assert remarks.read_side(str(root))["items"]["g1"]["note"] == "秘密备注"
    assert (root / FEED).exists() and vault_box.list_ids(root) == []
    assert {p: b for p, b in _visible_files(root) if not str(p).endswith(".remarks.json")} == \
        {p: b for p, b in snapshot.items() if not str(p).endswith(".remarks.json")}

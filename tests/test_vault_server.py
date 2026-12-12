"""保险箱第 2 步：服务端（core/vault_safe、apps/read 的 /api/vault/*、各处排除 Spark/保险箱/）。

全用 tmp_path 的假笔记库；迭代次数用 TEST_KDF_ITERATIONS 调小；废纸篓指到 tmp_path/trash。
"""

import errno
import json
import os
import subprocess
import time
import unicodedata

import pytest

from core import clips, layout, remote_tasks, vault_box, vault_safe
from tests.test_reader import _client

PW = "correct horse battery"
TITLE = "机密标题ZQX"           # 文件头里的标题：放进以后笔记库里（除了废纸篓）一处都不能有
BODY_WORD = "正文暗号KJV"
PLANT = "埋进保险箱的词PLW"      # 排除点测试：故意放进 Spark/保险箱/ 的 .md 里
CLIP = "Spark/剪藏/20261109_clip.md"
FEED = "Spark/信息/某订阅/20261129_feed.md"
IMG = "0123456789abcdef.jpg"
SHARED = "fedcba9876543210.png"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = tmp_path / "lib"
    (root / "Spark" / "剪藏" / "attachments").mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(root))
    trash = tmp_path / "trash"
    monkeypatch.setattr(remote_tasks, "trash_dir", lambda: str(trash))
    monkeypatch.setattr(vault_safe, "TEST_KDF_ITERATIONS", 1000)
    clock = Clock()
    monkeypatch.setattr(vault_safe, "SESSION", vault_safe.Session(clock))
    att = root / "Spark" / "剪藏" / "attachments"
    (att / IMG).write_bytes(b"\xff\xd8\xffJPEGDATA" + bytes(range(256)))
    (att / SHARED).write_bytes(b"\x89PNG shared")
    clip = root / CLIP
    clip.write_bytes((
        f'---\ntitle: "{TITLE}"\nsource: "S"\nurl: "https://example.com/a"\nclipped: 2026-11-09\ntags: ["保密"]\n---\n\n'
        f"# {TITLE}\n\n- 来源：S\n\n## 摘要\n\n旧摘要\n\n## 正文\n\n{BODY_WORD}，==划线的句子==。\r\n\n"
        f"![](attachments/{IMG})\n\n![](attachments/{SHARED})\n\n[阅读原文](https://example.com/a)\n").encode("utf-8"))
    other = root / "Spark" / "剪藏" / "20261101_other.md"
    other.write_text(f'---\ntitle: "别的"\n---\n\n# 别的\n\n![](attachments/{SHARED})\n', encoding="utf-8")
    (root / "Spark" / "摘录.md").write_text(
        "# 摘录\n\n读的时候摘下来的段落，新的在上面。每条带出处，点链接回到原文。\n\n"
        "## 2026-11-20 10:00 · 别的\n\n> 别的句子\n\n出处：[[Spark/剪藏/20261101_other|别的]]\n\n"
        f"## 2026-11-10 09:00 · {TITLE}\n\n> {BODY_WORD}\n\n出处：[[Spark/剪藏/20261109_clip|{TITLE}]]\n\n"
        "## 2026-11-01 08:00 · 别的\n\n> 更早的\n\n出处：[[Spark/剪藏/20261101_other|别的]]\n", encoding="utf-8")
    clips.rebuild_index(str(root), clips.CLIPS_DIR)
    return {"root": root, "trash": trash, "clock": clock}


def _create(c=None):
    c = c or _client()
    r = c.post("/read/api/vault/create", json={"password": PW})
    assert r.status_code == 200, r.get_json()
    return c


def _visible_files(root):
    """笔记库里（不含废纸篓、索引）全部文件的字节。"""
    for d, _dirs, names in os.walk(root):
        for n in names:
            p = os.path.join(d, n)
            with open(p, "rb") as f:
                yield p, f.read()


# ---------------------------------------------------------------- 锁、解锁、自动锁、退避

def test_建库_重复建拒绝_状态(lib):
    c = _client()
    s = c.get("/read/api/vault/status").get_json()
    assert s["exists"] is False and s["locked"] is True
    _create(c)
    s = c.get("/read/api/vault/status")
    assert s.get_json()["exists"] is True and s.get_json()["locked"] is False
    assert s.headers["Cache-Control"] == "no-store"
    r = c.post("/read/api/vault/create", json={"password": "another one"})
    assert r.status_code == 409 and r.get_json()["error"] == "保险箱已经建过了"
    assert (lib["root"] / "Spark/保险箱/.vault.json").is_file()


def test_解锁_锁_改密码(lib):
    c = _create()
    assert c.post("/read/api/vault/lock").get_json()["locked"] is True
    assert c.get("/read/api/vault/items").status_code == 423
    r = c.post("/read/api/vault/unlock", json={"password": "错的"})
    assert r.status_code == 403 and r.get_json()["error"] == "密码不对"
    assert c.post("/read/api/vault/unlock", json={"password": PW}).status_code == 200
    assert c.get("/read/api/vault/items").get_json() == {"items": []}
    r = c.post("/read/api/vault/password", json={"old": "错的", "new": "new pass 2"})
    assert r.status_code == 403
    assert c.post("/read/api/vault/password", json={"old": PW, "new": "new pass 2"}).status_code == 200
    c.post("/read/api/vault/lock")
    assert c.post("/read/api/vault/unlock", json={"password": PW}).status_code == 403
    assert c.post("/read/api/vault/unlock", json={"password": "new pass 2"}).status_code == 200


def test_十分钟没操作自动锁_status不续命(lib):
    c = _create()
    lib["clock"].t += 500
    assert c.get("/read/api/vault/items").status_code == 200   # 算一次操作，重新计时
    lib["clock"].t += 599
    assert c.get("/read/api/vault/status").get_json()["locked"] is False
    lib["clock"].t += 1   # 轮询 status 不续命：从上次操作起满 600 秒
    assert c.get("/read/api/vault/status").get_json()["locked"] is True
    assert c.get("/read/api/vault/items").status_code == 423


def test_输错5次退避30秒_逐次加倍_上限10分钟(lib):
    c = _create()
    c.post("/read/api/vault/lock")
    for _ in range(4):
        assert c.post("/read/api/vault/unlock", json={"password": "x"}).status_code == 403
    r = c.post("/read/api/vault/unlock", json={"password": "x"})
    assert r.status_code == 403 and r.get_json()["retry_after"] == 30
    r = c.post("/read/api/vault/unlock", json={"password": PW})   # 等待期内对的也不试
    assert r.status_code == 429 and "秒后再试" in r.get_json()["error"]
    lib["clock"].t += 30
    assert c.post("/read/api/vault/unlock", json={"password": "x"}).get_json()["retry_after"] == 60
    s = vault_safe.SESSION
    for want in (120, 240, 480, 600, 600):
        lib["clock"].t += 1000
        with pytest.raises(vault_safe.VaultUserError) as e:
            s.unlock(str(lib["root"]), "x")
        assert e.value.extra["retry_after"] == want
    lib["clock"].t += 600
    s.unlock(str(lib["root"]), PW)   # 对了清零
    s.lock()
    with pytest.raises(vault_safe.VaultUserError) as e:
        s.unlock(str(lib["root"]), "x")
    assert "retry_after" not in e.value.extra


def test_密码不进回包和日志(lib, capsys):
    c = _create()
    c.post("/read/api/vault/lock")
    secret = "密码不能出现XYZ123"
    bodies = [c.post("/read/api/vault/unlock", json={"password": secret}).get_data(as_text=True),
              c.post("/read/api/vault/password", json={"old": secret, "new": secret + "2"}).get_data(as_text=True)]
    out = capsys.readouterr()
    assert all(secret not in b for b in bodies)
    assert secret not in out.out and secret not in out.err
    assert PW not in (lib["root"] / "Spark/保险箱/.vault.json").read_text()


def test_磁盘不支持硬链接_给能看懂的报错(lib, monkeypatch):
    def no_link(*a, **k):
        raise OSError(errno.ENOTSUP, "Operation not supported")
    monkeypatch.setattr(os, "link", no_link)
    r = _client().post("/read/api/vault/create", json={"password": PW})
    assert r.status_code == 500 and r.get_json()["error"].startswith("笔记库所在的磁盘不支持保险箱需要的写入方式")
    assert not (lib["root"] / "Spark/保险箱/.vault.json").exists()
    monkeypatch.undo()   # 先正常建好
    monkeypatch.setenv("SPARK_VAULT", str(lib["root"]))
    monkeypatch.setattr(remote_tasks, "trash_dir", lambda: str(lib["trash"]))
    monkeypatch.setattr(vault_safe, "TEST_KDF_ITERATIONS", 1000)
    monkeypatch.setattr(vault_safe, "SESSION", vault_safe.Session(lib["clock"]))
    c = _create()
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EPERM, "nope")))
    r = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]})
    assert r.status_code == 500 and r.get_json()["error"].startswith("笔记库所在的磁盘不支持")
    assert (lib["root"] / CLIP).is_file() and vault_box.list_ids(lib["root"]) == []


# ---------------------------------------------------------------- 放进、取出

def test_放进_原文进废纸篓_笔记库里没有明文_取出逐字节还原(lib):
    root = lib["root"]
    c = _create()
    before = {p: (root / p).read_bytes() for p in (CLIP, f"Spark/剪藏/attachments/{IMG}")}
    excerpts_before = (root / "Spark/摘录.md").read_bytes()
    r = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]})
    assert r.status_code == 200, r.get_json()
    out = r.get_json()
    fid = out["id"]
    assert out["title"] == TITLE and out["warnings"] == []
    assert r.headers["Cache-Control"] == "no-store"
    # 原文和只有它用的图进了废纸篓；别的文档也用的图留着
    assert not (root / CLIP).exists() and not (root / f"Spark/剪藏/attachments/{IMG}").exists()
    assert (root / f"Spark/剪藏/attachments/{SHARED}").exists()
    assert sorted(os.listdir(lib["trash"])) == sorted(["20261109_clip.md", IMG])
    assert (root / f"Spark/保险箱/{fid}.spark-enc").is_file()
    # 笔记库里（不算废纸篓）找不到标题和正文：索引、摘录、索引.md 都去掉了
    for p, data in _visible_files(root):
        assert TITLE.encode() not in data and BODY_WORD.encode() not in data, p
    # 墓碑：手机晚到的存不再建回来
    assert clips.deleted_shas(str(root), CLIP)
    # 列表
    items = c.get("/read/api/vault/items").get_json()["items"]
    assert [(i["id"], i["title"], i["date"], i["source"], i["kind"]) for i in items] == \
        [(fid, TITLE, "2026-11-09", "S", "clip")]
    assert items[0]["lacks_summary"] is False   # 这篇有「## 摘要」：Mac 菜单叫「重写摘要」
    # 阅读页和图片
    page = c.get(f"/read/vault/{fid}/")
    assert page.status_code == 200 and page.headers["Cache-Control"] == "no-store"
    html = page.get_data(as_text=True)
    assert TITLE in html and BODY_WORD in html and f'src="attachments/{IMG}"' in html
    assert 'data-notes="false"' in html
    img = c.get(f"/read/vault/{fid}/attachments/{IMG}")
    assert img.status_code == 200 and img.data == before[f"Spark/剪藏/attachments/{IMG}"]
    assert img.headers["Cache-Control"] == "no-store"
    item = c.get(f"/read/api/vault/item?id={fid}").get_json()
    assert item["markdown"].encode("utf-8") == before[CLIP] and item["attachments"] == [IMG, SHARED]
    # 取出
    r = c.post("/read/api/vault/take", json={"id": fid})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["path"] == CLIP
    for p, data in before.items():
        assert (root / p).read_bytes() == data, p
    assert (root / "Spark/摘录.md").read_bytes() == excerpts_before
    assert vault_box.list_ids(root) == [] and f"{fid}.spark-enc" in os.listdir(lib["trash"])
    assert not clips.deleted_shas(str(root), CLIP)
    assert TITLE in (root / "Spark/剪藏/索引.md").read_text()


def test_取出时原路径被占_加后缀(lib):
    root = lib["root"]
    c = _create()
    data = (root / CLIP).read_bytes()
    fid = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).get_json()["id"]
    (root / CLIP).write_text("后来又存了一篇同名的", encoding="utf-8")
    out = c.post("/read/api/vault/take", json={"id": fid}).get_json()
    assert out["path"] == "Spark/剪藏/20261109_clip 2.md"
    assert (root / out["path"]).read_bytes() == data
    assert (root / CLIP).read_text(encoding="utf-8") == "后来又存了一篇同名的"


def test_取出时写回内容核对不一致_报错_新写的文件删掉_密文原样(lib, monkeypatch):
    root = lib["root"]
    c = _create()
    fid = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).get_json()["id"]
    enc = root / f"Spark/保险箱/{fid}.spark-enc"
    enc_before = enc.read_bytes()
    trash_before = sorted(os.listdir(lib["trash"]))
    real_write = vault_safe._write_new
    written = []

    def bad_write(path, data):
        real_write(path, data + b"X")   # 多写一个字节：读回就和原文对不上
        written.append(path)

    monkeypatch.setattr(vault_safe, "_write_new", bad_write)
    key = vault_safe.SESSION.key_copy(str(root))
    with pytest.raises(vault_safe.VaultUserError) as ei:
        vault_safe.take_out(str(root), bytes(key), fid)
    assert "保险箱里那份没动" in ei.value.message
    assert written and not any(os.path.exists(p) for p in written)
    assert not (root / CLIP).exists()
    assert enc.read_bytes() == enc_before
    assert sorted(os.listdir(lib["trash"])) == trash_before


def test_密码长度_NFC之后变长也拒(lib):
    # U+0958 的 NFC 是 2 个码点（且不再合成）：600 个原文 600 码点，NFC 后 1200
    pw = "\u0958" * 600
    assert len(pw) <= 1024 and len(unicodedata.normalize("NFC", pw)) > 1024
    with pytest.raises(vault_safe.VaultUserError) as ei:
        vault_safe.SESSION.create(str(lib["root"]), pw)
    assert ei.value.message == "密码太长"
    assert not vault_box.exists(lib["root"]) if hasattr(vault_box, "exists") else True
    r = _client().post("/read/api/vault/create", json={"password": pw})
    assert r.status_code == 400 and r.get_json()["error"] == "密码太长"
    # 边界：NFC 后正好 1024（512 个）过了长度检查。新密码只收英文，所以用解锁接口看：还没建保险箱，回 404 而不是 400
    r = _client().post("/read/api/vault/unlock", json={"password": "\u0958" * 512})
    assert r.status_code == 404


def _feed_lib(root):
    folder = root / "Spark/信息/某订阅"
    folder.mkdir(parents=True)
    (folder / "20261129_feed.md").write_text(
        f'---\ntitle: "{TITLE}"\nsource: "某订阅"\nurl: "https://feed.example/a"\npublished: 2026-11-29\n---\n\n'
        f"# {TITLE}\n\n## 摘要\n\n订阅的摘要\n\n## 正文\n\n{BODY_WORD}\n", encoding="utf-8")
    row = {"rank": 1, "ok": True, "relative_path": "20261129_feed.md",
           "entry": {"id": "g1", "title": TITLE, "url": "https://feed.example/a", "publish_date": "20261129"},
           "summary": {"tldr": f"{TITLE} 的一句话", "body": BODY_WORD}}
    (folder / ".manifest.json").write_text(json.dumps({"content_type": "track", "entries": {"g1": row}},
                                                       ensure_ascii=False), encoding="utf-8")
    (root / "Spark/.tags.json").write_text(json.dumps(
        {"version": 1, "aliases": {}, "kinds": {}, "docs": {"信息/某订阅/20261129_feed.md": ["保密标签"]},
         "sources": {}}, ensure_ascii=False), encoding="utf-8")
    return folder, row


def test_信息文章_处理记录那一行去掉标题_取出整行放回(lib):
    root = lib["root"]
    folder, row = _feed_lib(root)
    c = _create()
    data = (root / FEED).read_bytes()
    out = c.post("/read/api/vault/put", json={"path": FEED[len("Spark/"):]}).get_json()
    assert out.get("id"), out
    m = json.loads((folder / ".manifest.json").read_text())
    r = m["entries"]["g1"]
    assert r["deleted"] is True and r["ok"] is False and r["no_content"] is True and r["error"] == "放进了保险箱"
    assert TITLE not in json.dumps(m, ensure_ascii=False) and r["entry"]["id"] == "g1"
    assert "保密标签" not in (root / "Spark/.tags.json").read_text()
    from apps.summit import tracking
    assert tracking.find_new({"folder": str(folder)}, [{"id": "g1", "url": "https://feed.example/a",
                                                        "title": TITLE}]) == [], "放进以后不会再当新内容抓回来"
    for p, b in _visible_files(root):
        if p.endswith(("20261109_clip.md", "摘录.md", "索引.md")):
            continue   # 剪藏那篇还在库里（夹具里同一个标题）
        assert TITLE.encode() not in b, p
    c.post("/read/api/vault/take", json={"id": out["id"]})
    assert (root / FEED).read_bytes() == data
    assert json.loads((folder / ".manifest.json").read_text())["entries"]["g1"] == row
    assert json.loads((root / "Spark/.tags.json").read_text())["docs"]["信息/某订阅/20261129_feed.md"] == ["保密标签"]


@pytest.mark.parametrize("fail_at", [1, 2])
def test_放进中途失败_回滚_原文不动_密文删掉(lib, monkeypatch, fail_at):
    root = lib["root"]
    c = _create()
    before = {p: (root / p).read_bytes() for p in (CLIP, f"Spark/剪藏/attachments/{IMG}", "Spark/摘录.md",
                                                   "Spark/剪藏/索引.md")}
    real = remote_tasks._to_trash
    calls = []

    def flaky(full, kind="remove"):
        calls.append(full)
        if len(calls) == fail_at:
            raise OSError(errno.EIO, "boom")
        return real(full, kind)
    monkeypatch.setattr(remote_tasks, "_to_trash", flaky)
    r = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]})
    assert r.status_code == 500 and r.get_json()["error"] == "移进废纸篓失败，已经撤回，原文没动"
    for p, data in before.items():
        assert (root / p).read_bytes() == data, p
    assert vault_box.list_ids(root) == []
    assert not lib["trash"].exists() or os.listdir(lib["trash"]) == []
    assert not clips.deleted_shas(str(root), CLIP)


def test_加密写入核对失败_原文不动(lib, monkeypatch):
    root = lib["root"]
    c = _create()
    monkeypatch.setattr(vault_box, "write_article",
                        lambda *a, **k: (_ for _ in ()).throw(vault_box.VaultCorrupt("x")))
    r = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]})
    assert r.status_code == 500 and "原文没动" in r.get_json()["error"]
    assert (root / CLIP).is_file() and vault_box.list_ids(root) == []


def test_锁着时不给标题(lib):
    c = _create()
    fid = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).get_json()["id"]
    c.post("/read/api/vault/lock")
    for url in ("/read/api/vault/items", f"/read/api/vault/item?id={fid}", f"/read/vault/{fid}/",
                f"/read/vault/{fid}/attachments/{IMG}"):
        r = c.get(url)
        body = json.dumps(r.get_json(), ensure_ascii=False) if r.is_json else r.get_data(as_text=True)
        assert r.status_code == 423, url
        assert TITLE not in body and BODY_WORD not in body and "保险箱已锁" in body, url
        assert r.headers["Cache-Control"] == "no-store"
    s = c.get("/read/api/vault/status").get_json()
    assert s == {"exists": True, "locked": True, "count": 1, "idle_lock_seconds": 600}
    for path, body in (("/read/api/vault/take", {"id": fid}), ("/read/api/vault/delete", {"id": fid}),
                       ("/read/api/vault/put", {"path": "剪藏/20261101_other.md"}),
                       ("/read/api/vault/model", {"id": fid, "action": "translate", "confirm": True})):
        assert c.post(path, json=body).status_code == 423, path


def test_删除只在解锁后_密文进废纸篓(lib):
    c = _create()
    fid = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).get_json()["id"]
    assert c.post("/read/api/vault/delete", json={"id": fid}).get_json() == {"ok": True}
    assert vault_box.list_ids(lib["root"]) == [] and f"{fid}.spark-enc" in os.listdir(lib["trash"])


# ---------------------------------------------------------------- 模型动作

def test_模型动作要确认_结果写回密文_不落明文(lib, monkeypatch):
    from core import clip_capture
    from tests.test_clip_capture import _fake_model
    root = lib["root"]
    monkeypatch.setattr(clip_capture, "_JOBS", {}, raising=False)
    prompts = []
    monkeypatch.setattr(clip_capture, "_ask", lambda: _fake_model(prompts))
    c = _create()
    fid = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).get_json()["id"]
    r = c.post("/read/api/vault/model", json={"id": fid, "action": "resummarize"})
    assert r.status_code == 400 and r.get_json()["need_confirm"] is True
    assert r.get_json()["error"] == vault_safe.CONFIRM_MESSAGE and prompts == []
    r = c.post("/read/api/vault/model", json={"id": fid, "action": "resummarize", "confirm": True})
    assert r.status_code == 202, r.get_json()
    job = r.get_json()
    for _ in range(300):
        job = c.get(f"/read/api/clips/{job['id']}").get_json()
        if job["done"]:
            break
        time.sleep(.01)
    assert job["done"] and not job["error"], job
    assert prompts and not (root / CLIP).exists()
    md = c.get(f"/read/api/vault/item?id={fid}").get_json()["markdown"]
    assert "新的一句话" in md and "旧摘要" not in md and BODY_WORD in md
    for p, data in _visible_files(root):
        assert "新的一句话".encode() not in data, p
    # 中文正文：不用翻译
    r = c.post("/read/api/vault/model", json={"id": fid, "action": "translate", "confirm": True})
    assert r.status_code == 400 and r.get_json()["error"] == "这篇不用翻译"


def test_保险箱重写摘要_缺摘要不用高质量模型不提档_有摘要才用(monkeypatch):
    """model_text 同 clip_capture._fill_one：文件里没有「## 摘要」就按补摘要走（逐条的模型、不提档）。"""
    from core import clip_compose
    seen = []

    def ask(prompt, max_tokens=4000, timeout=600, images=None):
        seen.append(("逐条", clip_compose.summary_level(len(prompt))))
        return "TLDR: 新的一句话\nTAGS: 标签\n- 要点"

    def quality(prompt, max_tokens=4000, timeout=600, images=None):
        seen.append(("高质量", 0))
        return "TLDR: 新的一句话\nTAGS: 标签\n- 要点"
    ask.quality = quality
    body = "字" * clip_compose.GUIDE_MIN_CHARS
    head = '---\ntitle: "A"\nsource: "S"\nurl: "https://example.com/a"\n---\n\n# A\n\n'
    none = head + "## 正文\n\n" + body + "\n"
    has = head + "## 摘要\n\n旧\n\n## 正文\n\n" + body + "\n"
    out, _ = vault_safe.model_text("/x", "Spark/剪藏/20261109_a.md", none, "resummarize", ask)
    assert [k for k, _ in seen] == ["逐条"] and "新的一句话" in out
    seen.clear()
    out, _ = vault_safe.model_text("/x", "Spark/剪藏/20261109_a.md", has, "resummarize", ask)
    assert [k for k, _ in seen] == ["高质量"] and "新的一句话" in out


# ---------------------------------------------------------------- 排除点

@pytest.fixture
def planted(lib):
    """在 Spark/保险箱/ 里故意放几篇 .md（正常不会有），看各处是不是真的跳过。"""
    root = lib["root"]
    d = root / "Spark/保险箱"
    (d / "speech").mkdir(parents=True)
    text = f'---\ntitle: "{PLANT}"\n---\n\n# {PLANT}\n\n{PLANT}，==划线==。\n\n> 中文对照\n'
    (d / "planted.md").write_text(text, encoding="utf-8")
    (d / "speech" / "x.md").write_text("# x\n\n## 演讲稿\n\nEnglish only paragraph here.\n", encoding="utf-8")
    return root


def test_排除_全文索引(planted):
    from core import search_index
    rels = [r for r, _f, _s in search_index.walk_markdown(str(planted))]
    assert rels and not any(layout.is_vault_path(r) for r in rels)
    idx = search_index.get_index(vault=str(planted))
    idx.refresh()
    assert idx.search_docs(PLANT) == [] and idx.search_docs(BODY_WORD), "别的照常能搜到"
    search_index.note_changed(str(planted / "Spark/保险箱/planted.md"))
    idx.maybe_refresh()
    assert idx.search_docs(PLANT) == []
    r = _client().get(f"/read/api/search?q={PLANT}")
    assert "planted" not in json.dumps(r.get_json(), ensure_ascii=False)


def test_排除_阅读页_搜索兜底_计数(planted):
    from apps.read import server as reader
    c = _client()
    assert c.get("/read/f/保险箱/").status_code == 404
    assert c.get("/read/f/保险箱/planted.md").status_code == 404
    assert not any("保险箱" in p for p in reader._search_files())
    assert reader._count_md(str(planted / "Spark"))[0] == 4   # clip、other、摘录、索引；保险箱里的两篇不算


def test_排除_相关推荐_划线汇总_标签_标签整理_综述(planted):
    from core import annotations, related_store, tag_organize, tags
    stamp = related_store.stamp(str(planted))
    assert not any("保险箱" in r[0] for r in stamp[1])
    assert not any(layout.is_vault_path(r) for r, _t, _n in annotations.annotated_docs(str(planted)))
    assert annotations.annotated_docs(str(planted)), "剪藏里的划线照常列"
    assert not any(layout.is_vault_rel(i["path"]) for i in tags.all_items(str(planted)))
    entries = tag_organize._entries(str(planted), tags.load(str(planted)))
    assert entries and not any(layout.is_vault_rel(e["path"]) for e in entries)
    assert not any(layout.is_vault_rel(p) for p in related_store.build(str(planted))["docs"])


def test_排除_讨论_补摘要翻译_笔记洞察_补译(planted, monkeypatch):
    from apps.insight import vault as insight_vault
    from apps.summit import fill_translations
    from core import clip_capture, discuss, search_index
    search_index.get_index(vault=str(planted)).refresh()
    assert not any(layout.is_vault_path(p) for p in discuss._rows(str(planted)))
    with pytest.raises(remote_tasks.TaskError):
        clip_capture.start_fill({"paths": ["Spark/保险箱/planted.md"]})
    assert not clips.is_note_path("Spark/保险箱/planted.md") and clips.is_note_path(CLIP)   # 复盘、综合小结挑篇
    notes = insight_vault.scan(str(planted), use_cache=False)
    assert notes and not any("保险箱" in n["path"] for n in notes)
    with pytest.raises(ValueError):
        insight_vault.read_note(str(planted), "Spark/保险箱/planted.md")
    assert not any("保险箱" in p for p, _n in fill_translations.scan(str(planted / "Spark")))


def test_GitHub同步和数据线同步照常带上密文(lib, tmp_path):
    from core import cable_sync, github_sync
    root = lib["root"]
    c = _create()
    fid = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).get_json()["id"]
    synced = {r for r, _f, _s in cable_sync.sync_files(str(root))}
    assert {"Spark/保险箱/.vault.json", f"Spark/保险箱/{fid}.spark-enc"} <= synced
    repo = tmp_path / "gitcheck"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("\n".join(github_sync.EXCLUDE) + "\n", encoding="utf-8")
    for rel in ("Spark/保险箱/.vault.json", f"Spark/保险箱/{fid}.spark-enc", "Spark/剪藏/attachments/x.pdf"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_bytes(b"x")
    def ignored(rel):
        return subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", rel]).returncode == 0
    assert not ignored("Spark/保险箱/.vault.json") and not ignored(f"Spark/保险箱/{fid}.spark-enc")


def test_保险箱不当节目_不当订阅(lib):
    from core import catalog
    root = lib["root"]
    (root / "Spark/保险箱").mkdir(parents=True, exist_ok=True)
    assert catalog.place(str(root / "Spark/保险箱"), str(root / "Spark")) is None
    assert not any(r.startswith("保险箱") for r, _p in catalog.folders(str(root / "Spark")))
    assert "保险箱" in layout.RESERVED_NAMES and layout.layer_of("保险箱/x") == "other"


def test_放进前已建好的索引_放进后搜不到(lib):
    from core import discuss, search_index
    root = lib["root"]
    idx = search_index.get_index(vault=str(root))
    idx.refresh()
    assert any(d["path"] == CLIP for d in idx.search_docs(BODY_WORD))
    c = _create()
    assert c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).status_code == 200
    r = c.get(f"/read/api/search?q={BODY_WORD}")
    assert "20261109_clip" not in json.dumps(r.get_json(), ensure_ascii=False)
    assert not any(d["path"] == CLIP for d in idx.search_docs(BODY_WORD))
    assert CLIP not in discuss._rows(str(root))


def test_打包后太大_不放(lib, monkeypatch):
    root = lib["root"]
    c = _create()
    size = (root / CLIP).stat().st_size + (root / f"Spark/剪藏/attachments/{IMG}").stat().st_size
    monkeypatch.setattr(vault_safe, "MAX_PACKAGE_BYTES", size + 100)   # 原始字节没超，打包（base64）后超了
    r = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]})
    assert r.status_code == 400 and "这篇连图片超过 36 MB，放不进保险箱" in r.get_json()["error"]
    assert (root / CLIP).is_file() and vault_box.list_ids(root) == []


def test_信息文章放进后_处理记录合格_列表不报错(lib):
    from core import manifest as core_manifest, tags
    root = lib["root"]
    folder, _row = _feed_lib(root)
    c = _create()
    assert c.post("/read/api/vault/put", json={"path": FEED[len("Spark/"):]}).status_code == 200
    m = core_manifest.load(str(folder))
    assert core_manifest.problems(m, str(folder)) == []
    row = m["entries"]["g1"]
    assert row["entry"]["title"] == "" and row["summary"] == {} and row["deleted_path"] == ""
    items = c.get("/read/api/items").get_json()
    assert not any("20261129_feed" in json.dumps(i, ensure_ascii=False) for i in items.get("items", []))
    assert not any(i["path"].endswith("20261129_feed.md") for i in tags.all_items(str(root)))


def test_接口意外出错回中文JSON(lib, monkeypatch):
    c = _create()
    fid = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).get_json()["id"]
    monkeypatch.setattr(vault_box, "read_article", lambda *a: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    r = c.get(f"/read/api/vault/item?id={fid}")
    assert r.status_code == 500 and r.get_json()["error"].startswith("读写笔记库出错")


def test_放进时_提到这篇的折叠综述移走_相关推荐排重算(lib, monkeypatch):
    from core import related_store
    root = lib["root"]
    d = root / "Spark/.fold-digests"
    d.mkdir(parents=True)
    (d / "0123456789ab.json").write_text(json.dumps(
        {"rule_id": "0123456789ab", "members": ["剪藏/20261109_clip.md", "剪藏/20261101_other.md"],
         "summary": [f"{TITLE} 讲了什么"], "blurbs": {}}, ensure_ascii=False), encoding="utf-8")
    (d / "ba9876543210.json").write_text(json.dumps(
        {"rule_id": "ba9876543210", "members": ["剪藏/20261101_other.md"], "summary": ["别的"]}), encoding="utf-8")
    kicked = []
    monkeypatch.setattr(related_store, "refresh_async", lambda root="": kicked.append(root))
    c = _create()
    assert c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).status_code == 200
    assert sorted(os.listdir(d)) == ["ba9876543210.json"] and "0123456789ab.json" in os.listdir(lib["trash"])
    assert kicked


# ---------------------------------------------------------------- 审查修正：回滚、改写顺序、索引残留、事件

def _flaky_trash(monkeypatch, fail_on):
    real = remote_tasks._to_trash
    calls = []

    def flaky(full, kind="remove"):
        calls.append(full)
        if len(calls) in fail_on:
            raise OSError(errno.EIO, "boom")
        return real(full, kind)
    monkeypatch.setattr(remote_tasks, "_to_trash", flaky)
    return calls


def test_回滚时放回也失败_密文保留_报错写明原文在废纸篓(lib, monkeypatch):
    root = lib["root"]
    c = _create()
    _flaky_trash(monkeypatch, {2})   # 第 2 次（图片）移不走 → 回滚；回滚里放回原文又失败
    monkeypatch.setattr(vault_safe, "_put_back", lambda d, f: (_ for _ in ()).throw(OSError(errno.EIO, "pb")))
    r = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]})
    body = r.get_json()
    assert r.status_code == 500
    assert "没能从废纸篓放回" in body["error"] and "20261109_clip.md" in body["error"], body
    assert "原文没动" not in body["error"], "原文已经不在原处，不能说没动"
    assert body["in_trash"] == ["20261109_clip.md"]
    assert not (root / CLIP).exists() and os.listdir(lib["trash"]) == ["20261109_clip.md"]
    ids = vault_box.list_ids(root)
    assert len(ids) == 1, "密文要留着：废纸篓里的明文是唯一另一份"
    c.post("/read/api/vault/lock")
    assert c.post("/read/api/vault/unlock", json={"password": PW}).status_code == 200
    item = c.get(f"/read/api/vault/item?id={ids[0]}").get_json()
    assert BODY_WORD in item["markdown"]


def test_信息文章放进中途失败_处理记录整行回到原样(lib, monkeypatch):
    """处理记录的改写在移进废纸篓之前、纳入回滚：移原文失败，处理记录那一行（含标题）回到原样。"""
    root = lib["root"]
    folder, _row = _feed_lib(root)
    c = _create()
    manifest_before = json.loads((folder / ".manifest.json").read_text())
    article_before = (folder / "20261129_feed.md").read_bytes()
    _flaky_trash(monkeypatch, {1})
    r = c.post("/read/api/vault/put", json={"path": FEED[len("Spark/"):]})
    assert r.status_code == 500 and r.get_json()["error"] == "移进废纸篓失败，已经撤回，原文没动", r.get_json()
    assert json.loads((folder / ".manifest.json").read_text()) == manifest_before
    assert TITLE in (folder / ".manifest.json").read_text()
    assert (folder / "20261129_feed.md").read_bytes() == article_before
    assert vault_box.list_ids(root) == []
    assert not lib["trash"].exists() or os.listdir(lib["trash"]) == []


def test_处理记录改写失败_整个放进撤销(lib, monkeypatch):
    from core import manifest as core_manifest
    root = lib["root"]
    folder, _row = _feed_lib(root)
    c = _create()
    before = (folder / ".manifest.json").read_bytes()
    real = core_manifest.update

    def bad(folder_, fn, **kw):
        if kw.get("ledger"):
            raise OSError(errno.EIO, "x")
        return real(folder_, fn, **kw)
    monkeypatch.setattr(core_manifest, "update", bad)
    r = c.post("/read/api/vault/put", json={"path": FEED[len("Spark/"):]})
    assert r.status_code == 500 and r.get_json()["error"] == "处理记录里那一行没改成，已经撤回，原文没动"
    assert (folder / ".manifest.json").read_bytes() == before and (root / FEED).is_file()
    assert vault_box.list_ids(root) == []


def test_摘录改写失败_整个放进撤销(lib, monkeypatch):
    from core import atomic
    root = lib["root"]
    c = _create()
    before = (root / "Spark/摘录.md").read_bytes()
    real = atomic.write_text

    def bad(p, t, *a, **k):
        if str(p).endswith("摘录.md"):
            raise OSError(errno.EIO, "x")
        return real(p, t, *a, **k)
    monkeypatch.setattr(atomic, "write_text", bad)
    r = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]})
    assert r.status_code == 500 and r.get_json()["error"] == "摘录没去掉，已经撤回，原文没动"
    assert (root / "Spark/摘录.md").read_bytes() == before and (root / CLIP).is_file()
    assert vault_box.list_ids(root) == []


def test_摘录去掉之后移进废纸篓失败_摘录写回原样(lib, monkeypatch):
    root = lib["root"]
    c = _create()
    before = (root / "Spark/摘录.md").read_bytes()
    _flaky_trash(monkeypatch, {1})
    r = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]})
    assert r.status_code == 500
    assert (root / "Spark/摘录.md").read_bytes() == before


def test_索引连接都开了secure_delete(lib):
    from core import search_index
    idx = search_index.get_index(vault=str(lib["root"]))
    idx.refresh()
    conn = idx._connect()
    try:
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    finally:
        conn.close()
    reader = idx._reader()   # 读连接、写连接都从 _connect 来
    try:
        assert reader.execute("PRAGMA secure_delete").fetchone()[0] == 1
    finally:
        reader.close()
    with idx._lock:
        assert idx._open_writer().execute("PRAGMA secure_delete").fetchone()[0] == 1


def test_放进后索引文件里找不到标题和正文(lib):
    """放进时立刻去索引行，后台再清（合并段、截断 WAL）：索引文件（含 -wal）里没有这篇的字节。"""
    from core import search_index
    root = lib["root"]
    idx = search_index.get_index(vault=str(root))
    idx.refresh()
    db = idx.db_path

    def blob():
        out = b""
        for suffix in ("", "-wal"):
            if os.path.exists(db + suffix):
                with open(db + suffix, "rb") as f:
                    out += f.read()
        return out
    assert BODY_WORD.encode() in blob(), "前提：放进前索引里有这篇的正文"
    c = _create()
    threads = []
    real = search_index.forget_now

    def spy(full, vault="", also=()):
        n, t = real(full, vault=vault, also=also)
        threads.append(t)
        return n, t
    import unittest.mock as mock
    with mock.patch.object(search_index, "forget_now", spy):
        assert c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).status_code == 200
    # 立刻：行已经去掉（不等下一次搜索）
    assert not any(d["path"] == CLIP for d in idx.search_docs(BODY_WORD))
    for t in threads:
        if t is not None:
            t.join(10)
    data = blob()
    assert BODY_WORD.encode() not in data and TITLE.encode() not in data and "旧摘要".encode() not in data


def test_forget_now拿不到写锁不等_返回负一(lib):
    from core import search_index
    root = lib["root"]
    idx = search_index.get_index(vault=str(root))
    idx.refresh()
    with idx._lock:
        got = []
        t = __import__("threading").Thread(target=lambda: got.append(idx.forget_now(str(root / CLIP), timeout=0.1)))
        t.start()
        t.join(5)
    assert got == [-1]


def _flush_events():
    from core import vault_events
    vault_events.flush()


def test_事件_建库_放进_取出_日志无拒收_下游收到(lib, monkeypatch, caplog):
    import logging
    from core import vault_events
    root = lib["root"]
    got = []
    vault_events.start(thread=False)
    try:
        vault_events.subscribe("t_all", lambda kinds, sources: got.append((set(kinds), sources)))
        with caplog.at_level(logging.WARNING, logger="core.vault_events"):
            with vault_events.record() as rec:
                c = _create()
                fid = c.post("/read/api/vault/put", json={"path": CLIP[len("Spark/"):]}).get_json()["id"]
                _flush_events()
                c.post("/read/api/vault/take", json={"id": fid})
                _flush_events()
        assert not [r for r in caplog.records if "来源名或 kind 不对" in r.getMessage()], caplog.text
        assert ("vault", "edit") in rec
        assert {("vault_put", "new"), ("vault_put", "remove"), ("vault_take", "new"), ("vault_take", "edit")} <= set(rec)
        assert got and any("vault_put" in s for _k, s in got) and any("vault_take" in s for _k, s in got)
    finally:
        vault_events.unsubscribe("t_all")
        vault_events.stop()


def test_事件的下游_补标签和推荐重算拿到保险箱路径会跳过(lib):
    from core import related_store, tags
    root = lib["root"]
    d = root / "Spark/保险箱"
    d.mkdir(parents=True)
    (d / "planted.md").write_text(f"# {PLANT}\n\n{PLANT}\n", encoding="utf-8")
    assert not any(layout.is_vault_rel(i["path"]) for i in tags.all_items(str(root)))
    assert not any(layout.is_vault_rel(p) for p in related_store.build(str(root))["docs"])


@pytest.mark.parametrize("pw", ["correct horse 电池", "ｐａｓｓｗｏｒｄ", "café pass", "pass🔑word", "tab\tpass", "line\npass", "del\x7fpass"])
def test_新密码只收英文字符_建保险箱(lib, pw):
    with pytest.raises(vault_safe.VaultUserError) as ei:
        vault_safe.SESSION.create(str(lib["root"]), pw)
    assert ei.value.message == vault_safe.NEW_PASSWORD_ASCII_ERROR
    assert not (lib["root"] / "Spark/保险箱/.vault.json").exists()
    r = _client().post("/read/api/vault/create", json={"password": pw})
    assert r.status_code == 400 and r.get_json()["error"] == vault_safe.NEW_PASSWORD_ASCII_ERROR
    assert pw not in r.get_data(as_text=True)


def test_新密码只收英文字符_边界(lib):
    # 0x20（空格）到 0x7E（~）都收
    pw = "".join(chr(c) for c in range(0x20, 0x7F))
    assert _client().post("/read/api/vault/create", json={"password": pw}).status_code == 200


def test_改密码_新密码含中文拒_旧密码照旧(lib):
    c = _create()
    r = c.post("/read/api/vault/password", json={"old": PW, "new": "新密码"})
    assert r.status_code == 400 and r.get_json()["error"] == vault_safe.NEW_PASSWORD_ASCII_ERROR
    c.post("/read/api/vault/lock")
    assert c.post("/read/api/vault/unlock", json={"password": PW}).status_code == 200


def test_以前设的中文密码照样能解锁和改成英文(lib):
    # 以前（规则收紧前）设的含中文密码：直接用底层建，再走服务端解锁、改密码
    root = lib["root"]
    old = "correct horse 电池"
    vault_box.create(root, old, iterations=1000, allow_weak_kdf=True)
    c = _client()
    assert c.post("/read/api/vault/unlock", json={"password": old}).status_code == 200
    assert c.post("/read/api/vault/password", json={"old": old, "new": "now ascii"}).status_code == 200
    c.post("/read/api/vault/lock")
    assert c.post("/read/api/vault/unlock", json={"password": "now ascii"}).status_code == 200

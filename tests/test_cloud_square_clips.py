"""Spark Cloud v0.3 第 c 批：剪藏推荐进广场、Python 去笔记（temp/cloud-分类订阅和广场-spec.md 4.2–4.5、8 节）。

核对：去笔记对表（tests/fixtures/strip_notes_cases.json，Swift 读同一个文件）；服务端拒收带笔记的；文件头白名单；
同一篇两人推荐只有一份；原链接是公共文章时推荐落到那篇；图片的头、sha、上限、缺图；草稿只有本人能动；
24 小时清草稿；最后一人撤回进 public/trash/；没昵称 403；限速 429；被隐藏 409；唯一索引冲突不回 500。
数据根目录、数据库、公共库都在 tmp_path 里。不联网，不碰 ~/.spark 和真实笔记库。
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import annotations  # noqa: E402
from cloud.accounts import recommend, service  # noqa: E402
from cloud.public import square_clips as store  # noqa: E402
from tests.test_cloud_api_catalog import DOMAIN, PW, _write  # noqa: E402
from tests.test_cloud_recommend import _code, _conn, _delete, _post, _square, world  # noqa: E402,F401

CASES = json.loads((ROOT / "tests/fixtures/strip_notes_cases.json").read_text(encoding="utf-8"))["cases"]
PNG = b"\x89PNG\r\n\x1a\n" + b"png-body" * 10
JPG = b"\xff\xd8\xff\xe0" + b"jpg-body" * 10
GIF = b"GIF89a" + b"gif"
IMG1 = "0123456789abcdef.png"
IMG2 = "fedcba9876543210.jpg"
URL = "https://example.com/post/1"


# ---------------------------------------------------------------- 去笔记对表

@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_去笔记_逐条对表(case):
    got = annotations.strip_notes(case["input"])
    assert got == case["expected"]
    if case.get("server_rejects"):
        assert annotations.notes_left(got) == ["raw_line"]   # 代码块里行首的读后感、批注脚注：服务端从严拒收
    else:
        assert annotations.notes_left(got) == []             # 去完的一定过服务端检查
    assert annotations.strip_notes(got) == got               # 再去一次不变


def test_用例表至少有规格列的四类():
    names = " ".join(c["name"] for c in CASES)
    for want in ("代码块", "行内代码", "粗体和链接", "段中和段尾", "读后感一节后面还有批注脚注定义",
                 "泄露一", "泄露二", "泄露三", "泄露四", "泄露五", "~~~"):
        assert want in names


def test_加了笔记再去掉_跟原文逐字一样():
    original = ("---\ntitle: \"文章\"\nsource: \"例子网\"\nurl: \"https://example.com/a\"\n---\n\n# 文章\n\n"
                "## 正文\n\n第一段有 **重点** 和 [链接](https://example.com/b)，还有 `a == b`。\n\n"
                "第二段写完。\n\n[阅读原文](https://example.com/a)\n")
    text = original
    for phrase in ("**重点** 和 [链接](https://example.com/b)", "第二段写完"):
        i = text.index(phrase)
        text = annotations.add_mark(text, i, i + len(phrase))
    text = text.replace("==第二段写完==", "==第二段写完==[^note-1]").rstrip("\n") + "\n\n[^note-1]: 一条\n"
    text = annotations.with_reflection(text, "读后的想法")
    text = annotations.with_star(text, True)
    assert annotations.has_notes(text)
    assert annotations.strip_notes(text) == original


def test_个人版has_notes不变():
    assert annotations.has_notes("x ==a== y")
    assert annotations.has_notes("`==a==`")                 # 个人版不跳过代码，行为照旧
    assert not annotations.has_notes("普通正文")


# ---------------------------------------------------------------- 接口的样例

def _clip(url=URL, body="正文第一段。\n", images=(), extra_front="", title="剪藏一"):
    refs = "".join(f"\n![图](attachments/{n})\n" for n in images)
    return (f"---\ntitle: \"{title}\"\nsource: \"例子网\"\nurl: \"{url}\"\npublished: 2026-11-30\n{extra_front}---\n\n"
            f"# {title}\n\n- 来源：例子网\n\n## 正文\n\n{body}{refs}\n[阅读原文]({url})\n")


def _meta(name, data):
    return {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _create(w, who, md, images=(), note="好文"):
    return w["c"].call("POST", "/api/v1/square/clips", token=w["tok"][who],
                       body={"markdown": md, "note": note, "images": list(images)})


def _put(w, who, did, name, data):
    return w["c"].c.open(f"/api/v1/square/clips/{did}/images/{name}", method="PUT", data=data,
                         headers={"Host": DOMAIN, "Authorization": f"Bearer {w['tok'][who]}"},
                         environ_base={"REMOTE_ADDR": "127.0.0.1"})


def _publish(w, who, did):
    return w["c"].call("POST", f"/api/v1/square/clips/{did}/publish", token=w["tok"][who])


def _share(w, who, md, files=None, note="好文"):
    files = files or {}
    r = _create(w, who, md, [_meta(n, d) for n, d in files.items()], note)
    assert r.status_code == 200, r.get_json()
    out = r.get_json()
    for n in out["need"]:
        assert _put(w, who, out["id"], n, files[n]).status_code == 200
    p = _publish(w, who, out["id"])
    assert p.status_code == 200, p.get_json()
    return out, p.get_json()


def _square_dir(w):
    return pathlib.Path(w["lib"].vault_root) / "Spark" / "广场"


def _md_files(w):
    d = _square_dir(w)
    return sorted(p for p in d.rglob("*.md")) if d.exists() else []


def _row(w, did):
    conn = _conn(w)
    try:
        return dict(conn.execute("SELECT * FROM square_items WHERE id = ?", (did,)).fetchone())
    finally:
        conn.close()


# ---------------------------------------------------------------- 三步走通

def test_建草稿_传图_发布_出现在广场(w):
    md = _clip(images=(IMG1, IMG2), extra_front="starred: true\nlater: true\ntags: [\"x\"]\nnote: \"私人\"\n")
    r = _create(w, "A", md, [_meta(IMG1, PNG), _meta(IMG2, JPG)])
    assert r.status_code == 200
    out = r.get_json()
    assert out["existing"] is False and sorted(out["need"]) == sorted([IMG1, IMG2])
    assert out["path"].startswith("Spark/广场/")
    assert _square(w, "A").get_json()["items"] == []              # 草稿不出现
    assert _put(w, "A", out["id"], IMG1, PNG).get_json() == {"name": IMG1, "sha256": hashlib.sha256(PNG).hexdigest()}
    miss = _publish(w, "A", out["id"])
    assert miss.status_code == 409 and _code(miss) == "images_missing" and miss.get_json()["need"] == [IMG2]
    assert _put(w, "A", out["id"], IMG2, JPG).status_code == 200
    p = _publish(w, "A", out["id"])
    assert p.status_code == 200
    body = p.get_json()
    assert body["rec_count"] == 1
    path = body["path"]
    assert path.startswith("Spark/广场/") and path.endswith("_剪藏一.md")
    full = pathlib.Path(w["lib"].vault_root) / path
    text = full.read_text(encoding="utf-8")
    for gone in ("starred", "later", "tags", "note:", "私人", "shared_by", w["ids"]["A"]):
        assert gone not in text
    assert (full.parent / "attachments" / IMG1).read_bytes() == PNG
    assert (full.parent / "attachments" / IMG2).read_bytes() == JPG
    assert not (pathlib.Path(w["lib"].tmp_dir) / "square" / out["id"]).exists()
    items = _square(w, "B").get_json()["items"]
    assert [(i["path"], i["kind"], i["rec_count"], i["source"]) for i in items] == [(path, "clip", 1, URL)]
    # 再发布一次结果一样
    again = _publish(w, "A", out["id"])
    assert again.status_code == 200 and again.get_json() == body
    # 公共库下载得到
    got = w["c"].call("GET", "/api/v1/public/file", token=w["tok"]["B"], query={"path": path})
    assert got.status_code == 200


def test_同一个原链接两人推荐_一份文件_rec_count是2(w):
    _, first = _share(w, "A", _clip())
    r = _create(w, "B", _clip(url=URL + "?utm_source=x", title="另一个标题"))
    out = r.get_json()
    assert out["existing"] is True and out["need"] == [] and out["path"] == first["path"]
    p = _publish(w, "B", out["id"])
    assert p.get_json() == {"path": first["path"], "rec_count": 2}
    assert len(_md_files(w)) == 1
    assert _row(w, out["id"])["status"] == "removed"


def test_原链接是公共文章_不存文件_推荐落到那篇(w):
    art = pathlib.Path(w["lib"].vault_root) / "Spark/信息/订阅一/20261105_文章一.md"
    _write(art, "---\ntitle: \"文章一\"\nurl: \"https://example.com/news/1\"\n---\n\n# 文章一\n")
    r = _create(w, "A", _clip(url="https://EXAMPLE.com:443/news/1#top"))
    out = r.get_json()
    assert out["existing"] is True and out["path"] == "Spark/信息/订阅一/20261105_文章一.md"
    p = _publish(w, "A", out["id"])
    assert p.get_json() == {"path": out["path"], "rec_count": 1}
    assert _md_files(w) == []


# ---------------------------------------------------------------- 服务端检查

@pytest.mark.parametrize("body", ["有 ==划线== 的。\n", "批注号[^note-1]。\n\n[^note-1]: x\n",
                                  "正文。\n\n## 读后感\n\n想法\n"])
def test_还有笔记_400_has_notes(w, body):
    r = _create(w, "A", _clip(body=body))
    assert r.status_code == 400 and _code(r) == "has_notes"
    assert _slots(w, "A") == 0


LEAKS = [c for c in CASES if c["name"].startswith("泄露")]


@pytest.mark.parametrize("case", LEAKS, ids=[c["name"] for c in LEAKS])
def test_泄露用例_没去笔记就上传_400(w, case):
    r = _create(w, "A", _clip(body=case["input"]))
    assert r.status_code == 400 and _code(r) == "has_notes"
    assert _create(w, "A", _clip(body=case["expected"])).status_code == 200


@pytest.mark.parametrize("body", ["```\n## 读后感\n```\n", "```md\n[^note-1]: 示例\n```\n"])
def test_代码块里行首的读后感和批注脚注_也拒(w, body):
    r = _create(w, "A", _clip(body=body))
    assert r.status_code == 400 and _code(r) == "has_notes"


def test_正文开头还有备注行_400(w):
    md = _clip().replace("- 来源：例子网\n", "- 来源：例子网\n- 备注：私人的话\n")
    r = _create(w, "A", md)
    assert r.status_code == 400 and _code(r) == "has_notes"


def test_CRLF的占位剪藏也认得(w):
    md = _clip(extra_front="stub: true\n").replace("\n", "\r\n")
    assert _code(_create(w, "A", md)) == "bad_request"
    ok = _create(w, "A", _clip().replace("\n", "\r\n"))
    assert ok.status_code == 200


def test_代码里的等号不算笔记(w):
    r = _create(w, "A", _clip(body="比较 `a == b`。\n\n```\nx ==y==\n```\n"))
    assert r.status_code == 200


def test_没有原链接_400_no_source(w):
    md = "---\ntitle: 手写的\nsource: 自己\n---\n\n# 手写的\n\n正文\n"
    r = _create(w, "A", md)
    assert r.status_code == 400 and _code(r) == "no_source"


def test_占位剪藏和空正文不收(w):
    assert _code(_create(w, "A", _clip(extra_front="stub: true\n"))) == "bad_request"
    assert _code(_create(w, "A", "---\ntitle: x\nurl: https://example.com/e\n---\n\n")) == "bad_request"


def test_正文超过2MB_413(w):
    r = _create(w, "A", _clip(body="字" * (700 * 1024)))
    assert r.status_code == 413 and _code(r) == "too_large"


# ---------------------------------------------------------------- 图片

def test_图片头不对_400_type_mismatch(w):
    out = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, JPG)]).get_json()
    r = _put(w, "A", out["id"], IMG1, JPG)
    assert r.status_code == 400 and _code(r) == "type_mismatch"


def test_图片sha不对_400_sha_mismatch(w):
    out = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    r = _put(w, "A", out["id"], IMG1, PNG + b"x")
    assert r.status_code == 400 and _code(r) == "sha_mismatch"
    assert _code(_publish(w, "A", out["id"])) == "images_missing"


def test_图片超限_413(w):
    names = [f"{i:016x}.png" for i in range(31)]
    r = _create(w, "A", _clip(images=names), [_meta(n, PNG) for n in names])
    assert r.status_code == 413
    big = {"name": IMG1, "sha256": "0" * 64, "size": 20 * 1024 * 1024 + 1}
    assert _create(w, "A", _clip(images=(IMG1,)), [big]).status_code == 413
    three = [f"{i:016x}.png" for i in range(3)]
    metas = [{"name": n, "sha256": "0" * 64, "size": 20 * 1024 * 1024} for n in three]
    assert _create(w, "A", _clip(images=three), metas).status_code == 413
    assert _slots(w, "A") == 0


def test_图片名不对或正文没引用_400(w):
    assert _create(w, "A", _clip(), [_meta("../x.png", PNG)]).status_code == 400
    assert _create(w, "A", _clip(), [_meta(IMG1, PNG)]).status_code == 400


def test_同月同名不同内容的图_改名不覆盖(w):
    _share(w, "A", _clip(images=(IMG1,)), {IMG1: PNG})
    other = PNG + b"other"
    _, p = _share(w, "B", _clip(url="https://example.com/post/2", title="剪藏二", images=(IMG1,)), {IMG1: other})
    full = pathlib.Path(w["lib"].vault_root) / p["path"]
    new = hashlib.sha256(other).hexdigest()[:16] + ".png"
    assert (full.parent / "attachments" / IMG1).read_bytes() == PNG
    assert (full.parent / "attachments" / new).read_bytes() == other
    assert f"attachments/{new}" in full.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 隔离、草稿

def test_B不能往A的草稿传图_也不能发布(w):
    out = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    r = _put(w, "B", out["id"], IMG1, PNG)
    assert r.status_code == 404 and _code(r) == "not_found"
    assert _put(w, "A", out["id"], IMG1, PNG).status_code == 200
    r = _publish(w, "B", out["id"])
    assert r.status_code == 404 and _code(r) == "not_found"
    assert _row(w, out["id"])["status"] == "draft"
    assert _md_files(w) == []
    missing = _publish(w, "B", "0" * 32)
    assert missing.get_data() == r.get_data()


def test_草稿24小时后被清掉(w):
    out = _create(w, "A", _clip()).get_json()
    d = pathlib.Path(w["lib"].tmp_dir) / "square" / out["id"]
    assert d.is_dir()
    created = _row(w, out["id"])["created_at"]
    conn = _conn(w)
    try:
        assert store.purge_drafts(conn, w["lib"], now=created + 3600) == 0
        assert store.purge_drafts(conn, w["lib"], now=created + store.DRAFT_TTL + 1) == 1
    finally:
        conn.close()
    assert _row(w, out["id"])["status"] == "removed" and not d.exists()
    assert _publish(w, "A", out["id"]).status_code == 404


def test_清草稿不撞唯一索引(w):
    old = _create(w, "A", _clip()).get_json()
    _, pub = _share(w, "B", _clip())                    # 同一篇 B 先发布了：A 的草稿跟它同 link_key、同 path
    assert pub["path"] == old["path"]
    created = _row(w, old["id"])["created_at"]
    conn = _conn(w)
    try:
        assert store.purge_drafts(conn, w["lib"], now=created + store.DRAFT_TTL + 1) == 1
    finally:
        conn.close()
    assert _row(w, old["id"])["status"] == "removed"
    assert len(_md_files(w)) == 1


def test_worker每轮清草稿的入口(w, monkeypatch):
    from cloud.worker import scheduler
    called = []
    monkeypatch.setattr(store, "purge_drafts", lambda conn, lib: called.append(lib) or 2)
    worker = scheduler.Worker.__new__(scheduler.Worker)
    worker.lib, worker._log = w["lib"], lambda m: None
    assert worker.purge_square_drafts(None) == 2 and called
    monkeypatch.setattr(store, "purge_drafts", lambda conn, lib: 1 / 0)
    assert worker.purge_square_drafts(None) == 0


# ---------------------------------------------------------------- 撤回

def test_最后一个人撤回_副本进回收区_不删(w):
    _, pub = _share(w, "A", _clip(images=(IMG1,)), {IMG1: PNG})
    path = pub["path"]
    out = _create(w, "B", _clip()).get_json()
    _publish(w, "B", out["id"])
    full = pathlib.Path(w["lib"].vault_root) / path
    assert _delete(w, "A", path).get_json()["count"] == 1
    assert full.exists()
    r = _delete(w, "B", path)
    assert r.status_code == 200 and r.get_json()["count"] == 0
    assert not full.exists() and not (full.parent / "attachments" / IMG1).exists()
    trash = pathlib.Path(w["lib"].root) / "trash"
    moved = list(trash.rglob(full.name))
    assert len(moved) == 1 and "剪藏一" in moved[0].read_text(encoding="utf-8")
    assert list(trash.rglob(IMG1))[0].read_bytes() == PNG
    assert _square(w, "A").get_json()["items"] == []
    assert _code(_post(w, "A", path)) == "not_found"
    # 同一篇以后还能重新推荐，放成新的一份
    _, again = _share(w, "C", _clip())
    assert again["rec_count"] == 1 and (pathlib.Path(w["lib"].vault_root) / again["path"]).exists()


def test_撤回时别的剪藏还在用的图不挪(w):
    _, p1 = _share(w, "A", _clip(images=(IMG1,)), {IMG1: PNG})
    _share(w, "B", _clip(url="https://example.com/post/2", title="剪藏二", images=(IMG1,)), {IMG1: PNG})
    _delete(w, "A", p1["path"])
    att = (pathlib.Path(w["lib"].vault_root) / p1["path"]).parent / "attachments" / IMG1
    assert att.read_bytes() == PNG


# ---------------------------------------------------------------- 昵称、限速、隐藏、上限

def test_没昵称_403(w):
    conn = _conn(w)
    try:
        service.create_account(conn, "d@example.com", PW)
    finally:
        conn.close()
    tok = w["c"].token("d@example.com")
    r = w["c"].call("POST", "/api/v1/square/clips", token=tok, body={"markdown": _clip()})
    assert r.status_code == 403 and _code(r) == "nickname_required"


def test_第21次推荐_429(w):
    conn = _conn(w)
    try:
        for _ in range(20):
            recommend.reserve(conn, w["ids"]["A"])
    finally:
        conn.close()
    r = _create(w, "A", _clip())
    assert r.status_code == 429


def test_被隐藏的一篇_409_recommend_hidden(w):
    out, pub = _share(w, "A", _clip())
    conn = _conn(w)
    try:
        recommend.block_path(conn, pub["path"])
    finally:
        conn.close()
    r = _create(w, "B", _clip())
    assert r.status_code == 409 and _code(r) == "recommend_hidden"
    assert _code(_publish(w, "A", out["id"])) == "recommend_hidden"


def test_发布前查recommend_blocks(w):
    art = pathlib.Path(w["lib"].vault_root) / "Spark/信息/订阅一/20261105_文章一.md"
    _write(art, "---\nurl: \"https://example.com/news/1\"\n---\n\n# 文章一\n")
    out = _create(w, "A", _clip(url="https://example.com/news/1")).get_json()
    conn = _conn(w)
    try:
        recommend.block_path(conn, out["path"])
    finally:
        conn.close()
    r = _publish(w, "A", out["id"])
    assert r.status_code == 409 and _code(r) == "recommend_hidden"


def test_超过500条有效推荐_409(w):
    conn = _conn(w)
    try:
        with conn:
            for i in range(recommend.MAX_ACTIVE):
                conn.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at)"
                             " VALUES (?, ?, ?, '', 1, 1)", (f"{i:032x}", w["ids"]["A"], f"x/{i}"))
    finally:
        conn.close()
    r = _create(w, "A", _clip())
    assert r.status_code == 409 and _code(r) == "too_many_recommendations"
    assert _slots(w, "A") == 0


def test_唯一索引冲突回409_不回500_不留文件(w, monkeypatch):
    a = _create(w, "A", _clip()).get_json()
    b = _create(w, "B", _clip()).get_json()
    assert _publish(w, "A", a["id"]).status_code == 200
    monkeypatch.setattr(store, "_target", lambda conn, key, lookup: None)   # 模拟两边同时发布：B 没看到 A 的那一份
    r = _publish(w, "B", b["id"])
    assert r.status_code == 409 and _code(r) == "conflict"
    assert len(_md_files(w)) == 1
    assert _row(w, b["id"])["status"] == "draft"


def test_管理员能看到剪藏条目(w):
    _, pub = _share(w, "A", _clip())
    conn = _conn(w)
    try:
        assert pub["path"] in [x["path"] for x in recommend.square_summary(conn)]
    finally:
        conn.close()


def _slots(w, who):
    conn = _conn(w)
    try:
        return conn.execute("SELECT COUNT(*) FROM login_attempts WHERE key_hash = ?",
                            (recommend.limit_key(w["ids"][who]),)).fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def w(world):
    return world


# ---------------------------------------------------------------- 审查后加的

def test_每人最多3个没发布的草稿_429(w):
    for i in range(3):
        assert _create(w, "A", _clip(url=f"https://example.com/d/{i}")).status_code == 200
    r = _create(w, "A", _clip(url="https://example.com/d/9"))
    assert r.status_code == 429 and _code(r) == "too_many_drafts"
    assert _slots(w, "A") == 3
    assert _create(w, "B", _clip(url="https://example.com/d/9")).status_code == 200


def test_已有那一篇的草稿不收图(w):
    _share(w, "A", _clip(images=(IMG1,)), {IMG1: PNG})
    out = _create(w, "B", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    assert out["existing"] is True and out["need"] == []
    r = _put(w, "B", out["id"], IMG1, PNG)
    assert r.status_code == 409 and _code(r) == "conflict"


def test_发布时推荐被拒_整体回滚_文件回到草稿(w, monkeypatch):
    out = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    _put(w, "A", out["id"], IMG1, PNG)

    def boom(*a, **k):
        raise recommend.TooMany()
    monkeypatch.setattr(recommend, "post_in_transaction", boom)
    r = _publish(w, "A", out["id"])
    assert r.status_code == 409 and _code(r) == "too_many_recommendations"
    assert _row(w, out["id"])["status"] == "draft"
    assert _md_files(w) == [] and not list(_square_dir(w).rglob(IMG1))
    d = pathlib.Path(w["lib"].tmp_dir) / "square" / out["id"]
    assert (d / IMG1).read_bytes() == PNG and (d / "clip.md").exists()
    monkeypatch.undo()
    p = _publish(w, "A", out["id"])
    assert p.status_code == 200 and p.get_json()["rec_count"] == 1


def test_新副本不用被隐藏过或有推荐记录的path(w):
    out = _create(w, "A", _clip()).get_json()
    first = out["path"]
    conn = _conn(w)
    try:
        recommend.block_path(conn, first)
        with conn:
            conn.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at, withdrawn_at)"
                         " VALUES ('ab' || hex(randomblob(8)), ?, ?, '', 1, 1, 2)",
                         (w["ids"]["C"], first[:-3] + "_2.md"))
    finally:
        conn.close()
    p = _publish(w, "A", out["id"])
    assert p.status_code == 200 and p.get_json()["path"] == first[:-3] + "_3.md"


def test_隐藏的剪藏副本不能下载_恢复后能(w):
    _, pub = _share(w, "A", _clip())
    path = pub["path"]

    def visible():
        tree = w["c"].call("GET", "/api/v1/public/tree", token=w["tok"]["B"]).get_json()
        got = w["c"].call("GET", "/api/v1/public/file", token=w["tok"]["B"], query={"path": path})
        return path in [f["path"] for f in tree["files"]], got.status_code
    assert visible() == (True, 200)
    conn = _conn(w)
    try:
        recommend.block_path(conn, path)
        assert visible() == (False, 404)
        with pytest.raises(store.ClipError) as e:
            store.post_on_clip(conn, w["lib"], w["ids"]["C"], path, "")
        assert e.value.code == "recommend_hidden"
        recommend.unblock_path(conn, path)
        assert visible() == (True, 200)
    finally:
        conn.close()
    # 公共订阅文章被藏：只从广场去掉，照旧能下载
    conn = _conn(w)
    try:
        recommend.block_path(conn, "Spark/信息/订阅一/20261105_文章一.md")
    finally:
        conn.close()
    got = w["c"].call("GET", "/api/v1/public/file", token=w["tok"]["B"],
                      query={"path": "Spark/信息/订阅一/20261105_文章一.md"})
    assert got.status_code == 200


def test_图片改名只换一次_不连带改到已改过的引用(w):
    _share(w, "A", _clip(images=(IMG1,)), {IMG1: PNG})
    y, z = PNG + b"Y", PNG + b"Z"
    n2 = hashlib.sha256(y).hexdigest()[:16] + ".png"
    _, p = _share(w, "B", _clip(url="https://example.com/post/3", title="剪藏三", images=(IMG1, n2)), {IMG1: y, n2: z})
    full = pathlib.Path(w["lib"].vault_root) / p["path"]
    text = full.read_text(encoding="utf-8")
    refs = [ln.split("(attachments/")[1].rstrip(")") for ln in text.splitlines() if "(attachments/" in ln]
    att = full.parent / "attachments"
    assert len(refs) == 2 and len(set(refs)) == 2
    assert (att / refs[0]).read_bytes() == y and (att / refs[1]).read_bytes() == z
    assert (att / IMG1).read_bytes() == PNG


def test_隐藏副本的图片也藏_别的active副本还在用的照旧能看(w):
    _, p1 = _share(w, "A", _clip(images=(IMG1, IMG2)), {IMG1: PNG, IMG2: JPG})
    _share(w, "B", _clip(url="https://example.com/post/2", title="剪藏二", images=(IMG1,)), {IMG1: PNG})
    folder = p1["path"].rsplit("/", 1)[0]
    only, shared = f"{folder}/attachments/{IMG2}", f"{folder}/attachments/{IMG1}"

    def seen(path):
        tree = w["c"].call("GET", "/api/v1/public/tree", token=w["tok"]["C"]).get_json()
        got = w["c"].call("GET", "/api/v1/public/file", token=w["tok"]["C"], query={"path": path})
        return path in [f["path"] for f in tree["files"]], got.status_code
    assert seen(only) == (True, 200) and seen(shared) == (True, 200)
    conn = _conn(w)
    try:
        recommend.block_path(conn, p1["path"])
        assert seen(only) == (False, 404)
        assert seen(shared) == (True, 200)
        recommend.unblock_path(conn, p1["path"])
        assert seen(only) == (True, 200)
    finally:
        conn.close()


# ---------------------------------------------------------------- v0.3 整段审查后修（12-07）

ART_REL = "Spark/信息/订阅一/20261105_文章一.md"
ART_URL = "https://example.com/news/1"


def _article(w):
    _write(pathlib.Path(w["lib"].vault_root) / ART_REL,
           f"---\ntitle: \"文章一\"\nurl: \"{ART_URL}\"\n---\n\n# 文章一\n")


@pytest.mark.parametrize("how", ["发布后", "草稿过期清理后"])
def test_落到已有文章的剪藏_不影响那篇文章的推荐和再剪藏(w, how):
    """审查第 1 条：落到已有文章的草稿行写的是那篇文章的 path，发布或过期后是 removed。
    这种行不能让那篇文章变成「广场剪藏」：别人推荐它 200，再剪藏同一篇并发布也成功。"""
    _article(w)
    out = _create(w, "A", _clip(url=ART_URL)).get_json()
    assert out["existing"] is True and out["path"] == ART_REL
    if how == "发布后":
        assert _publish(w, "A", out["id"]).status_code == 200
    else:
        created = _row(w, out["id"])["created_at"]
        conn = _conn(w)
        try:
            assert store.purge_drafts(conn, w["lib"], now=created + store.DRAFT_TTL + 1) == 1
        finally:
            conn.close()
    assert _row(w, out["id"])["status"] == "removed" and _row(w, out["id"])["path"] == ART_REL
    r = w["c"].call("POST", "/api/v1/recommend", token=w["tok"]["B"], body={"path": ART_REL, "note": ""})
    assert r.status_code == 200, r.get_json()
    again = _create(w, "C", _clip(url=ART_URL)).get_json()
    assert again["existing"] is True and again["path"] == ART_REL
    p = _publish(w, "C", again["id"])
    assert p.status_code == 200, p.get_json()
    want = 3 if how == "发布后" else 2
    assert p.get_json() == {"path": ART_REL, "rec_count": want}
    assert _md_files(w) == []


def test_落到已有文章的草稿还没发布_也不影响那篇文章(w):
    _article(w)
    out = _create(w, "A", _clip(url=ART_URL)).get_json()
    assert _row(w, out["id"])["status"] == "draft"
    r = w["c"].call("POST", "/api/v1/recommend", token=w["tok"]["B"], body={"path": ART_REL, "note": ""})
    assert r.status_code == 200, r.get_json()


def test_撤到回收区的剪藏副本_仍然不能推荐(w):
    """修第 1 条以后：广场副本撤回进回收区（removed）还是推荐不了（404 或 409，不能 200）。"""
    _, pub = _share(w, "A", _clip())
    assert _delete(w, "A", pub["path"]).status_code == 200
    r = w["c"].call("POST", "/api/v1/recommend", token=w["tok"]["B"], body={"path": pub["path"], "note": ""})
    assert r.status_code in (404, 409)


def _fill_recommendations(w, who, n, also=()):
    conn = _conn(w)
    try:
        with conn:
            for i in range(n):
                conn.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at)"
                             " VALUES (?, ?, ?, '', 1, 1)", (f"{i:032x}", w["ids"][who], f"x/{i}"))
            for i, path in enumerate(also):
                conn.execute("INSERT INTO recommendations (id, account_id, path, note, first_at, updated_at)"
                             " VALUES (?, ?, ?, '', 1, 1)", (f"f{i:031x}", w["ids"][who], path))
    finally:
        conn.close()


def test_满500条但已推荐过那一篇_建草稿和发布都不409(w):
    """审查第 5 条：建草稿时先算 target 再预查。已推荐过那一篇的人满 500 条，再剪藏同一篇不该 409。"""
    _article(w)
    _fill_recommendations(w, "A", recommend.MAX_ACTIVE - 1, also=(ART_REL,))
    r = _create(w, "A", _clip(url=ART_URL))
    assert r.status_code == 200, r.get_json()
    out = r.get_json()
    assert out["existing"] is True and out["path"] == ART_REL
    p = _publish(w, "A", out["id"])
    assert p.status_code == 200, p.get_json()
    # 换一篇没推荐过的：照样 409，名额退回
    before = _slots(w, "A")
    r = _create(w, "A", _clip(url="https://example.com/other/2"))
    assert r.status_code == 409 and _code(r) == "too_many_recommendations"
    assert _slots(w, "A") == before


# ---------------------------------------------------------------- v0.3.1：重试复用草稿

def test_回包丢了重试_复用同一个草稿_不占名额_不429(w):
    md = _clip(images=(IMG1,))
    first = _create(w, "A", md, [_meta(IMG1, PNG)]).get_json()
    for _ in range(4):                          # 超过 3 个草稿的上限也不 429
        r = _create(w, "A", md, [_meta(IMG1, PNG)])
        assert r.status_code == 200, r.get_json()
        assert r.get_json() == first            # 同一个 id、同样的回包
        assert set(r.get_json()) == {"id", "path", "need", "existing"}   # 内部键 reused 不外漏
    assert _slots(w, "A") == 1
    conn = _conn(w)
    try:
        n = conn.execute("SELECT COUNT(*) FROM square_items WHERE created_by = ? AND status = 'draft'",
                         (w["ids"]["A"],)).fetchone()[0]
    finally:
        conn.close()
    assert n == 1
    assert _create(w, "A", _clip(url="https://example.com/other")).status_code == 200


def test_复用草稿_已传的图不重传_换了图清单和附言(w):
    out = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    assert out["need"] == [IMG1]
    assert _put(w, "A", out["id"], IMG1, PNG).status_code == 200
    again = _create(w, "A", _clip(images=(IMG1, IMG2)), [_meta(IMG1, PNG), _meta(IMG2, JPG)], note="改过").get_json()
    assert again["id"] == out["id"] and again["need"] == [IMG2]
    row = _row(w, out["id"])
    assert row["note"] == "改过"
    assert [i["name"] for i in json.loads(row["images"])] == [IMG1, IMG2]
    assert _put(w, "A", out["id"], IMG2, JPG).status_code == 200
    assert _publish(w, "A", out["id"]).status_code == 200


def _clock(monkeypatch, t):
    monkeypatch.setattr(store, "_now", lambda now=None: t if now is None else now)


def _draft_dir(w, did):
    return pathlib.Path(w["lib"].tmp_dir) / "square" / did


def test_复用草稿_不顺延过期(w, monkeypatch):
    out = _create(w, "A", _clip()).get_json()
    before = _row(w, out["id"])["created_at"]
    _clock(monkeypatch, before + 3600)
    assert _create(w, "A", _clip()).get_json()["id"] == out["id"]
    assert _row(w, out["id"])["created_at"] == before


def test_过期的草稿不复用(w, monkeypatch):
    out = _create(w, "A", _clip()).get_json()
    _clock(monkeypatch, _row(w, out["id"])["created_at"] + store.DRAFT_TTL + 1)
    again = _create(w, "A", _clip())
    assert again.status_code == 200 and again.get_json()["id"] != out["id"]


def test_草稿文件夹没了_不复用(w):
    import shutil
    out = _create(w, "A", _clip()).get_json()
    shutil.rmtree(_draft_dir(w, out["id"]))
    again = _create(w, "A", _clip()).get_json()
    assert again["id"] != out["id"] and _draft_dir(w, again["id"]).is_dir()


def test_复用时正文换成这次的(w):
    out = _create(w, "A", _clip(body="旧的正文。\n")).get_json()
    assert _create(w, "A", _clip(body="新的正文。\n")).get_json()["id"] == out["id"]
    text = (_draft_dir(w, out["id"]) / store.DRAFT_FILE).read_text(encoding="utf-8")
    assert "新的正文。" in text and "旧的正文。" not in text


def test_复用时删掉新清单里没有的旧图(w):
    out = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    assert _put(w, "A", out["id"], IMG1, PNG).status_code == 200
    d = _draft_dir(w, out["id"])
    assert (d / IMG1).exists()
    again = _create(w, "A", _clip(images=(IMG2,)), [_meta(IMG2, JPG)]).get_json()
    assert again["id"] == out["id"] and again["need"] == [IMG2]
    assert not (d / IMG1).exists() and (d / store.DRAFT_FILE).exists()


def test_复用时那一篇没了_去掉existing_要传图(w, monkeypatch):
    _share(w, "B", _clip(images=(IMG1,)), {IMG1: PNG})
    a = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    assert a["existing"] is True
    monkeypatch.setattr(store, "_target", lambda conn, key, lookup: None)
    again = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    assert again["id"] == a["id"] and again["existing"] is False and again["need"] == [IMG1]
    assert not (_draft_dir(w, a["id"]) / store.EXISTING_MARK).exists()
    assert _put(w, "A", a["id"], IMG1, PNG).status_code == 200


def test_别人的草稿和已发布的不复用(w):
    a = _create(w, "A", _clip()).get_json()
    b = _create(w, "B", _clip()).get_json()
    assert b["id"] != a["id"]
    assert _publish(w, "A", a["id"]).status_code == 200
    again = _create(w, "A", _clip()).get_json()
    assert again["id"] != a["id"] and again["existing"] is True


def test_名额满了重试同一篇_仍复用(w):
    out = _create(w, "A", _clip()).get_json()
    conn = _conn(w)
    try:
        for _ in range(19):
            recommend.reserve(conn, w["ids"]["A"])
    finally:
        conn.close()
    r = _create(w, "A", _clip())
    assert r.status_code == 200 and r.get_json() == out      # 回包里没有内部键 reused
    r = _create(w, "A", _clip(url="https://example.com/other"))
    assert r.status_code == 429


def test_复用时那一篇进了广场_改成existing不收图(w):
    a = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    assert a["existing"] is False
    _share(w, "B", _clip(images=(IMG1,)), {IMG1: PNG})
    again = _create(w, "A", _clip(images=(IMG1,)), [_meta(IMG1, PNG)]).get_json()
    assert again["id"] == a["id"] and again["existing"] is True and again["need"] == []
    assert _publish(w, "A", a["id"]).status_code == 200

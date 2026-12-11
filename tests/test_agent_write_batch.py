"""统一写盘 core/agent_ops/writer.write_batch：路径检查、锁和原子写、保留修改时间、指纹核对、记账只在 journal=True、不留多余文件。"""
import hashlib
import json
import os
import threading
import time

import pytest

from core import clips, tag_organize, vault_events
from core.agent_ops import writer


def _text(n):
    return f'---\ntitle: "T{n}"\nclipped: 2026-11-09\ntags: ["a"]\n---\n\n# T{n}\n\n## 正文\n\n字{n}\n'


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = tmp_path / "v"
    monkeypatch.setenv("SPARK_VAULT", str(root))
    monkeypatch.setenv("SPARK_SETTINGS", str(tmp_path / "s" / "settings.json"))
    d = root / "Spark" / "剪藏"
    d.mkdir(parents=True)
    for i in range(3):
        (d / f"2026110{i + 1}_a{i}.md").write_text(_text(i), encoding="utf-8")
    (root / "Spark" / "保险箱").mkdir()
    (root / "Spark" / "保险箱" / "x.md").write_text("secret", encoding="utf-8")
    (root / "Spark" / "剪藏" / ".hidden.md").write_text("h", encoding="utf-8")
    return str(root)


def _rel(i):
    return f"剪藏/2026110{i + 1}_a{i}.md"


def _read(root, rel):
    return open(os.path.join(root, "Spark", *rel.split("/")), encoding="utf-8").read()


def _listing(root):
    return sorted(os.path.relpath(os.path.join(d, f), root) for d, _s, fs in os.walk(root) for f in fs)


def test_写成功_返回done_内容变了(lib):
    got = writer.write_batch(lib, [{"path": _rel(0), "new": _text(0) + "加一行\n", "expect": writer.sha(_text(0))}])
    assert got["done"] == [{"path": _rel(0)}] and got["skipped"] == []
    assert _read(lib, _rel(0)).endswith("加一行\n")


def test_保留修改时间(lib):
    p = os.path.join(lib, "Spark", _rel(0))
    old = time.time() - 86400 * 20
    os.utime(p, (old, old))
    writer.write_batch(lib, [{"path": _rel(0), "new": "新\n" + _text(0)}])
    assert abs(os.stat(p).st_mtime - old) < 1


def test_指纹对不上的跳过_别的照写(lib):
    got = writer.write_batch(lib, [
        {"path": _rel(0), "new": "X", "expect": hashlib.sha256("别的".encode()).hexdigest()},
        {"path": _rel(1), "new": "Y", "expect": writer.sha(_text(1))}])
    assert [s["path"] for s in got["skipped"]] == [_rel(0)] and "又被改过" in got["skipped"][0]["reason"]
    assert _read(lib, _rel(0)) == _text(0) and _read(lib, _rel(1)) == "Y"


def test_路径检查_保险箱_点开头_不存在_跑出库(lib, tmp_path):
    out = tmp_path / "outside.md"
    out.write_text("o", encoding="utf-8")
    os.symlink(str(out), os.path.join(lib, "Spark", "剪藏", "link.md"))
    bad = ["保险箱/x.md", "剪藏/.hidden.md", "剪藏/没有.md", "剪藏/link.md", "../outside.md", ".remarks.json"]
    got = writer.write_batch(lib, [{"path": p, "new": "X"} for p in bad])
    assert got["done"] == [] and len(got["skipped"]) == len(bad)
    assert out.read_text(encoding="utf-8") == "o" and _read(lib, "保险箱/x.md") == "secret"


def test_超过一次上限拒绝(lib):
    with pytest.raises(writer.WriteError):
        writer.write_batch(lib, [{"path": _rel(0), "new": "X"}] * (writer.WRITE_MAX + 1))


def test_默认不记账(lib):
    writer.write_batch(lib, [{"path": _rel(0), "new": _text(0) + "x\n"}], journal=False)
    jp = os.path.join(lib, "Spark", "剪藏", ".renames.json")
    assert not os.path.exists(jp)
    assert not os.path.exists(tag_organize.rewrites_path())


def test_journal为真时记rewritten和标签改写账(lib):
    new = _text(0).replace('["a"]', '["a", "b"]')
    writer.write_batch(lib, [{"path": _rel(0), "new": new, "delta": {"add": ["b"], "remove": []}}], journal=True)
    rew = json.load(open(os.path.join(lib, "Spark", "剪藏", ".renames.json"), encoding="utf-8"))["rewritten"]
    assert f"Spark/{_rel(0)}" in rew
    docs = json.load(open(tag_organize.rewrites_path(), encoding="utf-8"))["docs"]
    assert docs[f"Spark/{_rel(0)}"][0]["add"] == ["b"]


def test_记账失败_一篇都不改(lib, monkeypatch):
    def boom(*a, **k):
        raise tag_organize.OrganizeError("记不上")
    monkeypatch.setattr(tag_organize, "_journal", boom)
    with pytest.raises(tag_organize.OrganizeError):
        writer.write_batch(lib, [{"path": _rel(0), "new": "X"}, {"path": _rel(1), "new": "Y"}], journal=True)
    assert _read(lib, _rel(0)) == _text(0) and _read(lib, _rel(1)) == _text(1)


def test_通知只发一次且按给的来源(lib):
    with vault_events.record() as rec:
        writer.write_batch(lib, [{"path": _rel(0), "new": "X"}, {"path": _rel(1), "new": "Y"}], source="remark_edit")
    assert rec == [("remark_edit", "edit")]
    with vault_events.record() as rec:
        writer.write_batch(lib, [{"path": "剪藏/没有.md", "new": "X"}], source="remark_edit")
    assert rec == []


def test_写完重写索引(lib):
    clips.rebuild_index(lib, "Spark/剪藏")
    writer.write_batch(lib, [{"path": _rel(0), "new": _text(0).replace("T0", "改了的标题")}])
    names = [c["title"] for c in clips.load_clips(lib, "Spark/剪藏")]
    assert "改了的标题" in names


def test_并发写不同文件_没有半截文件(lib):
    errs = []

    def work(i):
        try:
            for k in range(20):
                writer.write_batch(lib, [{"path": _rel(i), "new": _text(i) + f"第{k}次\n" * 200}])
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errs == []
    for i in range(3):
        text = _read(lib, _rel(i))
        assert text.startswith("---\n") and text.endswith("第19次\n") and text.count("第19次") == 200


def test_并发写同一个文件_最后是完整的一份(lib):
    def work(tag):
        for _ in range(15):
            writer.write_batch(lib, [{"path": _rel(0), "new": _text(0) + tag * 5000}])
    ts = [threading.Thread(target=work, args=(c,)) for c in "XY"]
    [t.start() for t in ts]
    [t.join() for t in ts]
    body = _read(lib, _rel(0))[len(_text(0)):]
    assert body in ("X" * 5000, "Y" * 5000)


def test_除被改文章外不生成新文件(lib):
    before = _listing(lib)
    writer.write_batch(lib, [{"path": _rel(0), "new": _text(0) + "x\n"}])
    new = set(_listing(lib)) - set(before)
    assert new <= {"Spark/剪藏/索引.md"}, new   # 剪藏文件夹的索引页是 clips.rebuild_index 照旧重写的（标签操作也一样）
    assert not any(".bak" in n or n.endswith("~") or ".tmp" in n for n in _listing(lib))

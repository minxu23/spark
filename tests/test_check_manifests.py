"""只读检查工具 tools/check_manifests.py：在临时目录树上跑，数对问题、按种类并起来、跳过点开头的文件夹，
跑完整棵树的文件清单和修改时间一点没变（不建锁文件，不写任何东西）。"""

import json
import os

from tools import check_manifests as cm


def _row(vid, **kw):
    row = {"rank": 1, "entry": {"id": vid, "title": "t", "publish_date": "20261101"}, "ok": True,
           "relative_path": "transcripts/a.md"}
    row.update(kw)
    return row


def _put(folder, data, raw=None):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
        f.write(raw if raw is not None else json.dumps(data, ensure_ascii=False))


def _tree(tmp_path):
    root = tmp_path / "Spark"
    good = root / "会议" / "好的"
    (good / "transcripts").mkdir(parents=True)
    (good / "transcripts" / "a.md").write_text("x", encoding="utf-8")
    _put(good, {"entries": {"a": _row("a")}, "content_type": "series"})
    bad = root / "播客" / "坏的"
    _put(bad, {"entries": {"a": _row("a", zzz=1, ok="yes"), "b": _row("b", rank="2")}, "qqq": 1})
    broken = root / "播客" / "读不出来"
    _put(broken, None, raw="{坏的")
    _put(root / ".cache" / "跳过", {"entries": {"a": _row("a", zzz=1)}})
    return root


def _snapshot(root):
    out = {}
    for here, dirs, files in os.walk(root):
        for name in dirs + files:
            p = os.path.join(here, name)
            out[os.path.relpath(p, root)] = os.stat(p).st_mtime_ns
    return out


def test_数对文件夹和行和问题种类(tmp_path):
    root = _tree(tmp_path)
    report = cm.scan(str(root))
    assert report["folders"] == 3
    assert report["rows"] == 3
    assert report["ok_rows"] == 2
    assert set(report["problem_folders"]) == {os.path.join("播客", "坏的"), os.path.join("播客", "读不出来")}
    kinds = {k["kind"]: k for k in report["problem_kinds"]}
    assert kinds["行里有定义里没有的字段：zzz"]["count"] == 1
    assert kinds["顶层有定义里没有的字段：qqq"]["count"] == 1
    assert kinds["ok 不是真假值"]["count"] == 1
    assert kinds["rank 不是整数"]["count"] == 1
    assert kinds["处理记录文件读不出来"]["examples"] == [os.path.join("播客", "读不出来")]
    assert report["top_keys"] == {"content_type": 1, "entries": 2, "qqq": 1}
    assert report["row_keys"]["zzz"] == 1
    assert report["entry_keys"]["publish_date"] == 3


def test_点开头的文件夹不进(tmp_path):
    root = _tree(tmp_path)
    found = cm.find_manifests(str(root))
    assert all(".cache" not in p for p in found)


def test_同一种问题不管值是什么都并成一种():
    a = cm.kind_of("条目 x1：publish_date 不是 YYYYMMDD：'2026-11-01'")
    b = cm.kind_of("条目 y2：publish_date 不是 YYYYMMDD：20261101")
    assert a == b == "publish_date 不是 YYYYMMDD"
    assert cm.kind_of("条目 a：entry.id 是 'z'，跟键对不上") == cm.kind_of("条目 b：entry.id 是 None，跟键对不上")


def test_例子最多三个(tmp_path):
    root = tmp_path / "Spark"
    for i in range(5):
        _put(root / f"f{i}", {"entries": {"a": _row("a", zzz=1)}})
    report = cm.scan(str(root))
    assert report["problem_kinds"][0]["count"] == 5
    assert len(report["problem_kinds"][0]["examples"]) == 3


def test_跑完整棵树一点没变(tmp_path, capsys):
    root = _tree(tmp_path)
    before = _snapshot(root)
    assert cm.main([str(root)]) == 0
    assert cm.main([str(root), "--json"]) == 0
    assert _snapshot(root) == before
    out = capsys.readouterr().out
    assert "按问题种类" in out
    assert '"problem_kinds"' in out


def test_工具不拿锁不建锁文件(tmp_path):
    """工具不拿锁：设置目录（锁文件放的地方）里也不会多出 locks/。"""
    root = _tree(tmp_path)
    cm.main([str(root)])
    settings_dir = os.path.dirname(os.environ["SPARK_SETTINGS_FILE"])
    assert not os.path.exists(os.path.join(settings_dir, "locks"))


def test_目录不存在返回2(tmp_path, capsys):
    assert cm.main([str(tmp_path / "没有")]) == 2

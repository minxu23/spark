"""tools/vault_layout_inventory.py：笔记库分层搬家的只读清点。全在临时笔记库上跑，核对它不写任何文件。"""

import json
import os

from tools import vault_layout_inventory as inv


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _show(spark, name, manifest, rows=None):
    m = dict(manifest)
    m["entries"] = rows or {}
    _write(os.path.join(spark, name, ".manifest.json"), json.dumps(m, ensure_ascii=False))
    _write(os.path.join(spark, name, f"{name}.md"), f"# {name}\n\n见 [第一期](speech/001_a.md)\n")
    _write(os.path.join(spark, name, "speech", "001_a.md"), f'---\n节目: "[[{name}]]"\n---\n')


def _row(eid, url):
    return {"entry": {"id": eid, "url": url}, "relative_path": f"transcripts/{eid}.md"}


def _vault(tmp_path):
    root = tmp_path / "vault"
    spark = str(root / "Spark")
    home = str(tmp_path / "home")
    _show(spark, "Some Summit 2026", {"content_type": "summit"})
    _show(spark, "Old Davos", {"event_dates": ["2026-01-20"]})
    _show(spark, "Dwarkesh", {"content_type": "series"})
    _show(spark, "a16z - Videos", {"content_type": "series"})
    _show(spark, "a16z", {"content_type": "series"}, {"x1": _row("x1", "https://a/1"), "x2": _row("x2", "https://a/2")})
    _write(os.path.join(spark, "信息跟进", "a16z", ".manifest.json"),
           json.dumps({"entries": {"x1": _row("x1", "https://a/1"), "y": _row("y", "https://a/2")}}))
    _write(os.path.join(spark, "信息跟进", "a16z", "a16z.md"), "# a16z\n")
    for d in ("剪藏", "论文", "笔记"):
        os.makedirs(os.path.join(spark, d), exist_ok=True)
    _write(os.path.join(spark, ".tags.json"), json.dumps({"docs": {"Dwarkesh/speech/001_a.md": ["x"],
                                                                   "剪藏/c.md": ["y"]}, "sources": {}}))
    _write(str(root / "output" / "r.md"),
           "[[Spark/Dwarkesh/speech/001_a]] 见 Spark/Dwarkesh/speech 和 [[a16z - Videos]]，"
           "[跨](../Spark/Dwarkesh/speech/001_a.md)\n")
    _write(os.path.join(home, "subscriptions.json"), json.dumps([
        {"id": "p", "kind": "podcast", "name": "a16z - Videos", "folder": os.path.join(spark, "a16z - Videos")},
        {"id": "t", "kind": "track", "name": "a16z", "folder": os.path.join(spark, "信息跟进", "a16z")},
        {"id": "u", "kind": "track", "name": "new", "folder": os.path.join(spark, "信息跟进", "new")},
    ]))
    _write(os.path.join(home, "reading-log.jsonl"),
           json.dumps({"show": "Spark/Dwarkesh", "entry": "e"}) + "\n" + json.dumps({"path": "Spark/剪藏/c.md"}) + "\n")
    return str(root), home


def _snapshot(root):
    out = {}
    for dp, _d, fns in os.walk(root):
        for fn in fns:
            p = os.path.join(dp, fn)
            st = os.stat(p)
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def test_map_and_counts(tmp_path):
    root, home = _vault(tmp_path)
    before = _snapshot(str(tmp_path))
    r = inv.inventory(root, home)
    assert _snapshot(str(tmp_path)) == before   # 只读
    moves = {m["from"]: m["to"] for m in r["moves"]}
    assert moves == {"Some Summit 2026": "会议/Some Summit 2026", "Old Davos": "会议/Old Davos",
                     "Dwarkesh": "播客/Dwarkesh", "a16z - Videos": "播客/a16z Podcast", "信息跟进": "信息"}
    assert r["trash"] == ["a16z"]
    assert r["problems"] == []
    assert r["duplicates"] == [{"folder": "a16z", "duplicate_of": "信息跟进/a16z", "rows": 2, "missing": []}]
    assert r["collisions"] == []   # 改名成 a16z Podcast，不跟 信息/a16z/a16z.md 同名
    subs = {c["id"]: c for c in r["subscriptions"]["changes"]}
    assert subs["p"]["to"] == "播客/a16z Podcast" and subs["t"]["to"] == "信息/a16z" and subs["u"]["exists"] is False
    c = r["links"]["counts"]
    # [[a16z - Videos]]：output 里一处、节目自己的整理稿文件头一处
    assert c["wiki_path"] == 1 and c["wiki_renamed_home"] == 2 and c["md_cross"] == 1
    assert c["text_spark_path"] == 3
    assert c["md_inside"] == 5   # 每个节目主页指向自己的 speech/
    assert r["indexes"][".tags.json docs"] == [1, 2]
    assert r["indexes"]["reading-log.jsonl"] == [1, 2]
    assert r["notes"] == ["Old Davos：处理记录没写 content_type，按 有 event_dates 算会议"]
    assert "播客/a16z Podcast" in inv.format_inventory(r)


def test_missing_trash_rows_and_collision_reported(tmp_path):
    root, home = _vault(tmp_path)
    spark = os.path.join(root, "Spark")
    _write(os.path.join(spark, "a16z", ".manifest.json"),
           json.dumps({"content_type": "series", "entries": {"z": _row("z", "https://a/9")}}))
    os.makedirs(os.path.join(spark, "播客", "Dwarkesh"))
    r = inv.inventory(root, home)
    assert r["duplicates"][0]["missing"] == ["z"]
    assert any("播客/Dwarkesh 已经有了" in p for p in r["problems"])
    assert inv.main(["--vault", root, "--spark-home", home]) == 1


def test_overview_collision_reported(tmp_path, monkeypatch):
    """改名后主页跟信息订阅的主页同名：报出来（[[名字]] 会有两个去处）。"""
    root, home = _vault(tmp_path)
    monkeypatch.setitem(inv.RENAMES, "a16z - Videos", "a16z")
    r = inv.inventory(root, home)
    assert r["collisions"] == ["播客/a16z/a16z.md 跟 信息/a16z/a16z.md 同名"]
    assert "a16z 要先进废纸篓" in " ".join(r["notes"])

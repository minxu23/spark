"""手机上信息文章在处理记录里的那一行（apps/mobile-ios/Spark/FeedRows.swift）：删掉、放回原处（含换了名字）、电脑没删成时换回。
用 swiftc 单独编出来，和电脑 core/feed_ledger（删掉、原名放回）、core/remote_tasks._revive_feed_row（换名字放回）的结果对照：
行里除了 updated_at（手机不写时刻）都一样。电脑没删成时手机把删之前那一行原样换回（数据线同步不一定重拷没变的处理记录）。"""
import json
import os
import shutil
import subprocess

import pytest

from core import feed_ledger

SRC = os.path.join(os.path.dirname(__file__), "..", "apps", "mobile-ios", "Spark", "FeedRows.swift")

MAIN = r"""
import Foundation
let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
let m = input["manifest"] as! [String: Any]
var out: [String: Any] = [:]
if let d = FeedRows.markDeleted(m, name: input["name"] as! String) {
    out["deleted"] = d.manifest
    out["id"] = d.id
    out["revived"] = FeedRows.revive(d.manifest, old: input["name"] as! String, new: input["name"] as! String)?.manifest ?? NSNull()
    out["renamed"] = FeedRows.revive(d.manifest, old: input["name"] as! String, new: input["newName"] as! String)?.manifest ?? NSNull()
    out["putBack"] = FeedRows.putBack(d.manifest, id: d.id, before: d.before) ?? NSNull()
    out["putBackOnOk"] = FeedRows.putBack(m, id: d.id, before: d.before) ?? NSNull()
} else {
    out["deleted"] = NSNull()
}
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
"""

MANIFEST = {"content_type": "track", "entries": {
    "e1": {"rank": 1, "entry": {"id": "e1", "title": "A"}, "ok": True, "error": None, "relative_path": "20261101_A.md",
           "summary": {"tldr": "一句", "body": ""}, "truncated": False},
    "e2": {"rank": 2, "entry": {"id": "e2", "title": "B"}, "ok": True, "error": None, "relative_path": "20261102_B.md"},
}}


@pytest.fixture(scope="module")
def swift(tmp_path_factory):
    if not shutil.which("swiftc"):
        pytest.skip("没有 swiftc")
    d = tmp_path_factory.mktemp("feed_rows")
    (d / "main.swift").write_text(MAIN, encoding="utf-8")
    exe = d / "probe"
    r = subprocess.run(["swiftc", "-o", str(exe), SRC, str(d / "main.swift")], capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr

    def run(manifest, name, new_name):
        p = subprocess.run([str(exe)], input=json.dumps({"manifest": manifest, "name": name, "newName": new_name}),
                           capture_output=True, text=True, timeout=30, check=True)
        return json.loads(p.stdout)
    return run


def _strip(m):
    for row in m["entries"].values():
        row.pop("updated_at", None)
    return m


def _ledger(tmp_path, manifest):
    folder = tmp_path / "AI Insider"
    folder.mkdir(exist_ok=True)
    (folder / ".manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return str(folder)


def _read(folder):
    return _strip(json.loads(open(os.path.join(folder, ".manifest.json"), encoding="utf-8").read()))


def test_删掉_原名放回和电脑一样(swift, tmp_path):
    got = swift(MANIFEST, "20261101_A.md", "20261101_A 2.md")
    folder = _ledger(tmp_path, MANIFEST)
    assert feed_ledger.mark_deleted(folder, "20261101_A.md")
    assert got["deleted"] == _read(folder) and got["id"] == "e1"
    row = got["deleted"]["entries"]["e1"]
    assert row["ok"] is False and row["no_content"] is True and row["deleted"] is True
    assert row["deleted_path"] == "20261101_A.md" and row["relative_path"] is None
    assert got["deleted"]["entries"]["e2"] == MANIFEST["entries"]["e2"], "别的行不动"
    assert feed_ledger.revive(folder, "20261101_A.md")
    assert got["revived"] == _read(folder)


def test_换名字放回和电脑一样(swift, tmp_path, monkeypatch):
    from core import remote_tasks as rt
    got = swift(MANIFEST, "20261101_A.md", "20261101_A 2.md")
    folder = _ledger(tmp_path, MANIFEST)
    feed_ledger.mark_deleted(folder, "20261101_A.md")
    full = os.path.join(folder, "20261101_A 2.md")
    assert rt._revive_feed_row(full, {"restored_from": "Spark/信息跟进/AI Insider/20261101_A.md"}) == ""
    assert got["renamed"] == _read(folder)
    assert got["renamed"]["entries"]["e1"]["relative_path"] == "20261101_A 2.md"


def test_电脑没删成时原样换回(swift):
    got = swift(MANIFEST, "20261101_A.md", "x.md")
    assert got["putBack"] == MANIFEST, "删之前那一行原样回来，别的不动"
    assert got["putBackOnOk"] is None, "同步来了电脑那份（那一行已经不是手机标的样子）：不动"


def test_没有这一行(swift):
    assert swift(MANIFEST, "没有.md", "x.md")["deleted"] is None
    assert swift({"entries": []}, "20261101_A.md", "x.md")["deleted"] is None


def test_手机上的接线():
    """Vault：换名字放回带 restored_from；电脑没删成时换回删之前那一行、删成了丢掉存着的；拒收了的放回不再一直补回处理记录"""
    vault = open(os.path.join(os.path.dirname(SRC), "Vault.swift"), encoding="utf-8").read()
    assert 'if target != item.path, PathRules.isFeedArticle(item.path) { spec.task["restored_from"] = item.path }' in vault
    assert "putBackFeedRow(p, restore: true)" in vault and "putBackFeedRow(p, restore: false)" in vault
    assert 'if files.contains(where: { ["conflict", "gone"].contains(pending["\\(folder)/\\($0)"]?.state ?? "") }) {' in vault
    assert "PathRules.isFeedArticle(path) }" in vault   # 信息文章也能「重新交给电脑」（电脑只在没有这个文件时建）

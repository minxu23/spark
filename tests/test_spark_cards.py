"""助手页 spark.js 的新卡片：纯逻辑部分用 node 跑（不需要浏览器、DOM）；DOM 部分只做文本检查。"""
import json
import os
import shutil
import subprocess

import pytest

JS = os.path.join(os.path.dirname(__file__), "..", "apps", "read", "static", "spark.js")
CSS = os.path.join(os.path.dirname(__file__), "..", "apps", "read", "static", "fold.css")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="没有 node")

PNG = "data:image/png;base64,iVBORw0KGgo="


def run(expr: str):
    code = f"const L = require({json.dumps(os.path.abspath(JS))}); console.log(JSON.stringify({expr}));"
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_语法():
    assert subprocess.run([NODE, "--check", JS], capture_output=True).returncode == 0


def test_node_里只加载纯逻辑不碰_dom():
    assert run("Object.keys(L).includes('shasFor')") is True


def test_只给勾了的篇带_sha():
    items = [{"path": "a.md", "sha": "s1"}, {"path": "b.md", "sha": "s2"}, {"path": "c.md"}]
    assert run(f"L.shasFor({json.dumps(items)}, ['a.md','c.md'])") == {"a.md": "s1"}


def test_每篇改前改后():
    rep = {"hits": [{"line": 3, "before": "苹果", "after": "梨"}], "more": "另有 2 处", "count": 3}
    got = run(f"L.changes({json.dumps(rep)})")
    assert got["rows"] == [{"before": "苹果", "after": "梨", "line": 3}] and got["more"] == "另有 2 处"
    ef = {"diff": [{"before": "title: a", "after": "title: b"}]}
    assert run(f"L.changes({json.dumps(ef)})")["rows"][0]["after"] == "title: b"
    assert run(f"L.itemNote('replace_text', {json.dumps(rep)})") == "3 处"
    assert run(f"L.itemNote('edit_front', {json.dumps(ef)})") == "1 行"


def test_超过_5_篇折叠():
    items = [{"path": str(i)} for i in range(8)]
    got = run(f"(r => [r.shown.length, r.rest.length])(L.split({json.dumps(items)}))")
    assert got == [5, 3]


def test_能不能执行():
    assert run("L.canApply({action:'set_icon', ok:true})") is True
    assert run("L.canApply({action:'set_note', same:true})") is False
    assert run("L.canApply({action:'replace_text', items:[]})") is False
    assert run("L.canApply({action:'replace_text', items:[{path:'a'}]})") is True
    assert run("L.canApply({action:'edit_front', ok:false, items:[{path:'a'}]})") is False


def test_文案():
    assert run("L.head({action:'rename_source', rel:'播客/某节目'})") == "改显示名：某节目"
    assert run("L.head({action:'set_icon', rel:'会议/某会'})") == "换图标：某会"
    assert run("L.describe({action:'set_note', summary:'备注：「（没有）」→「甲」'})").startswith("备注")
    assert "要改 1 篇" in run("L.describe({action:'replace_text', plain:'在「剪藏」里的 1 篇文章', items:[{}], skipped:[]})")
    assert run("L.done({changed:2}, {action:'replace_text', items:[]})") == "✓ 已替换 2 篇"
    assert "20 次" in run("L.UNDO_HINT")


def test_候选图只认_data_png_和三个_id():
    d = {"items": [{"id": "c1", "png": PNG}, {"id": "c2", "png": "https://x/y.png"}, {"id": "c9", "png": PNG},
                   {"id": "c3", "png": PNG}]}
    assert [c["id"] for c in run(f"L.candidates({json.dumps(d)})")] == ["c1", "c3"]
    assert run("L.candidates(null)") == []


def test_换一张候选的话和认来源():
    assert run("L.pickText('播客/某节目', {id:'c2'}, 1)") == "给「某节目」换图标，用第 2 张（c2）"
    raw = '{"action":"set_icon","rel":"会议/某会"}'
    assert run(f"L.iconRelFromRaw({json.dumps(raw)})") == "会议/某会"
    assert run("L.iconRelFromRaw('随便说说')") == ""


def test_dom_部分的接线():
    src = open(JS, encoding="utf-8").read()
    # 候选图取自 POST /api/icons/candidates，体 {rel}
    assert '"/api/icons/candidates", { rel }' in src
    # 执行逐篇预览时把预览的 sha 一起交上去
    assert "body.shas = L.shasFor(pv.items, paths)" in src
    # 应用、撤销后告诉 Mac 外壳重取来源
    assert src.count('{ type: "sources" }') >= 1 and 'type: L.isNew(pv.action) ? "sources"' in src or "L.isNew(pv.action) ? \"sources\"" in src
    assert "web/src" not in src
    css = open(CSS, encoding="utf-8").read()
    for cls in (".icon-cands", ".dl-old", ".dl-new"):
        assert cls in css


def test_关闭按钮_在Mac外壳里放出来并接上点击():
    """页面里的关闭按钮一直是 hidden，spark.js 要在有 sparkAgent 时放出来、点击发 close（之前漏了这段，浮层只能点工具栏关）。"""
    from pathlib import Path
    js = (Path(__file__).resolve().parent.parent / "apps/read/static/spark.js").read_text(encoding="utf-8")
    assert '$("spark-close")' in js
    assert "closeBtn.hidden = false" in js
    assert 'tellShell({ type: "close" })' in js

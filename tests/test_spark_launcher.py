"""合并后的单进程：落地页 + 两个 app 挂在各自前缀下。"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import spark


def _client():
    """打整个 WSGI 应用（含 DispatcherMiddleware），而不是只打 hub。"""
    from werkzeug.test import Client
    return Client(spark.application)


def test_落地页与接口():
    c = _client()
    assert c.get("/").status_code == 200
    assert c.get("/static/app.js").status_code == 200
    apps = c.get("/api/apps").get_json()
    assert {a["key"] for a in apps} == {"summit", "podcast", "track", "notes", "review"}
    assert [a["path"] for a in apps] == [
        "/summit/?mode=summit", "/insight/", "/summit/?mode=series", "/summit/?mode=track", "/review/",
    ]


def test_两个_app_都挂在自己的前缀下():
    c = _client()
    for prefix in ("/summit", "/insight", "/notes"):
        assert c.get(f"{prefix}/").status_code == 200, f"{prefix} 首页"
        assert c.get(f"{prefix}/api/env").status_code == 200, f"{prefix} 的 api"
        assert c.get(f"{prefix}/static/app.js").status_code == 200, f"{prefix} 的静态文件"


def test_不带斜杠会跳到带斜杠():
    """前端用的是相对路径，少了这一跳，api/env 会解析成 /api/env 打到落地页上。"""
    c = _client()
    for prefix in ("/summit", "/insight", "/notes"):
        r = c.get(prefix)
        assert r.status_code in (301, 308), f"{prefix} 应当重定向"
        assert r.headers["Location"].endswith(f"{prefix}/")


def test_两个_app_的模块没有互相顶掉():
    """都有顶层 pipeline.py / server.py；改成包之前，谁先 import 谁赢。"""
    from apps.insight import server as n
    from apps.summit import server as s
    assert s.pipeline is not n.pipeline
    assert s.app is not n.app


def test_前端不再有绝对路径():
    """挂到子路径下之后，任何以 / 开头的 api/static/deck 引用都会打偏。"""
    import re
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    bad = []
    for app in ("summit", "insight"):
        for name in ("app.js", "index.html"):
            p = os.path.join(root, "apps", app, "static", name)
            text = open(p, encoding="utf-8").read()
            for m in re.finditer(r"""["'`](/(?:api|static|deck)/)""", text):
                bad.append(f"{app}/{name}: {m.group(1)}")
    assert not bad, "这些引用会打到落地页上：" + ", ".join(bad)


def test_悬停配色的_key_和接口返回的一致():
    """CSS 靠 data-key 区分蓝/绿。哪天把 key 改了而 CSS 没跟着改，配色会悄无声息地失效。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    css = open(os.path.join(root, "static", "index.html"), encoding="utf-8").read()
    js = open(os.path.join(root, "static", "app.js"), encoding="utf-8").read()
    assert "el.dataset.key" in js, "卡片必须带 data-key，否则 CSS 选择器匹配不上"
    for a in spark.APPS:
        assert f'a.card[data-key="{a["key"]}"]:hover' in css, f'{a["key"]} 没有对应的悬停配色'


def test_三个页面都能拿到图标():
    """图标同时给 .app 和网页 favicon 用；文件丢了 .app 还能跑，网页会静默少个图标。"""
    c = _client()
    for path in ("/static/icon.png", "/summit/static/icon.png", "/insight/static/icon.png"):
        assert c.get(path).status_code == 200, path


def test_图标源文件都在():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("Spark.icns", "icon-512.png", "icon-64.png"):
        p = os.path.join(root, "assets", name)
        assert os.path.isfile(p) and os.path.getsize(p) > 0, p


def test_活动接口数出没结束的任务(monkeypatch):
    monkeypatch.setitem(spark.summit_server.JOBS, "a", {"done": False})
    monkeypatch.setitem(spark.summit_server.JOBS, "b", {"done": True})
    monkeypatch.setitem(spark.review_server.JOBS, "c", {"done": False})
    data = _client().get("/api/activity").get_json()
    assert data["jobs"] == 2
    assert data["syncing"] is False


def test_老路径notes_GET_照常可用():
    """洞察分析搬到 /insight 以后，/notes 是老路径（Mac App、web/ 还在用）：页面和 GET 接口原样返回，不跳转。"""
    c = _client()
    for path in ("/notes/", "/notes/api/env"):
        assert c.get(path).status_code == 200, path
    assert c.get("/notes/").get_data() == c.get("/insight/").get_data()
    assert c.get("/notes/api/env").get_json() == c.get("/insight/api/env").get_json()


def test_老路径notes_POST接口_照常可用_不转成GET(tmp_path):
    """/notes/api/... 的 POST 直接到洞察分析的 app：不经 301/302 转发，请求体照收。"""
    c = _client()
    body = {"path": str(tmp_path)}
    r = c.post("/notes/api/dir_plausible", json=body)
    assert r.status_code == 200
    assert "Location" not in r.headers
    assert set(r.get_json()) == {"plausible"}
    assert r.get_json() == c.post("/insight/api/dir_plausible", json=body).get_json()
    # 同一个接口用 GET 不接（405）：证明上面走的是 POST 路由
    assert c.get("/notes/api/dir_plausible").status_code == 405

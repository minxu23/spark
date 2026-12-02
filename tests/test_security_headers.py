"""五个 app 的安全响应头：每种响应该带什么，一处写死，改动时一眼看出变宽还是变严。"""

import pytest

import spark
from core import web_guard

_BASE = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
         "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'")
_FA = "; frame-ancestors 'none'"

# 演示页：自带内联脚本，只放宽这一种页面
_DECK = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
         "img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
_READER = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
           "img-src 'self' data: https:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
           "frame-ancestors 'none'")
_READER_DECK = _READER.replace("script-src 'self'", "script-src 'self' 'unsafe-inline'")
# 论文的 PDF 要被阅读页自己的 iframe 嵌进去，所以只有它允许同源嵌入
_READER_PDF = _READER.replace("frame-ancestors 'none'", "frame-ancestors 'self'")

# (名字, 路径, CSP)
CASES = [
    ("hub 页面", "/", _BASE + _FA),
    ("hub 静态文件", "/static/app.js", _BASE + _FA),
    ("summit 页面", "/summit/", _BASE + _FA),
    ("summit 静态文件", "/summit/static/app.js", _BASE + _FA),
    ("summit JSON 接口", "/summit/api/env", _BASE + _FA),
    ("notes 页面", "/insight/", _BASE + _FA),
    ("notes 静态文件", "/insight/static/app.js", _BASE + _FA),
    ("notes 演示页", "/insight/deck/nojob/x.html", _DECK),
    ("reader 页面", "/read/", _READER),
    ("reader 静态文件", "/read/static/reader.js", _READER),
    ("reader 演示页", "/read/r/x.deck.html", _READER_DECK),
    ("reader 主题样式", "/read/themes/t0123456789.css", _READER),
    ("reader 论文 PDF", "/read/api/paper_pdf?key=none", _READER_PDF),
    ("review 页面", "/review/", _BASE + _FA),
    ("review 静态文件", "/review/static/discuss.js", _BASE + _FA),
]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "vault"))
    (tmp_path / "vault" / "Spark").mkdir(parents=True)
    from werkzeug.test import Client
    return Client(spark.application)


@pytest.mark.parametrize("name,path,csp", CASES, ids=[c[0] for c in CASES])
def test_各类响应带的安全头(client, name, path, csp):
    r = client.get(path)
    assert r.headers.get("Content-Security-Policy") == csp
    # 演示页以前只有 CSP，没有下面两条；统一以后补上了，只会更严
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("Referrer-Policy") == "no-referrer"


def test_被拒绝的请求也带安全头(client):
    r = client.get("/review/api/list", headers={"Host": "evil.example"})
    assert r.status_code == 403
    assert r.headers.get("Content-Security-Policy") == _BASE + _FA
    assert r.headers.get("X-Content-Type-Options") == "nosniff"


def test_没传覆盖的app拿到默认值():
    from flask import Flask
    app = Flask(__name__)
    web_guard.install(app)

    @app.route("/p")
    def p():
        return "x"

    r = app.test_client().get("/p")
    assert r.headers["Content-Security-Policy"] == _BASE + _FA
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "no-referrer"


def test_覆盖里值为None就去掉那条指令_其余按名替换():
    csp = web_guard.build_csp({"img-src": "'self' https:", "connect-src": None})
    assert "connect-src" not in csp
    assert "img-src 'self' https:;" in csp
    assert csp.endswith("frame-ancestors 'none'")
    assert web_guard.build_csp() == _BASE + _FA


def test_路径覆盖只对匹配的路径生效():
    from flask import Flask
    app = Flask(__name__)
    web_guard.install(app, csp_for_path=lambda p: {"script-src": "'unsafe-inline'"} if p == "/a" else None)
    app.add_url_rule("/a", "a", lambda: "x")
    app.add_url_rule("/b", "b", lambda: "x")
    c = app.test_client()
    assert "script-src 'unsafe-inline';" in c.get("/a").headers["Content-Security-Policy"]
    assert c.get("/b").headers["Content-Security-Policy"] == _BASE + _FA

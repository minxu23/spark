"""M8：设置里的「公共服务器」校验，和设置页用的 /api/public-link 接口（后端；设置页界面本身未验证）。"""
from __future__ import annotations

import pytest

from core import public_link, settings
from tests.public_link_support import EMAIL_A, PW, URL, fast_hash, link, world  # noqa: F401


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(tmp_path / "settings.json"))
    return tmp_path


@pytest.mark.parametrize("raw,want", [
    ("https://spark.example.com", "https://spark.example.com"),
    ("https://spark.example.com/", "https://spark.example.com"),
    ("HTTPS://Spark.Example.com:8443", "https://spark.example.com:8443"),
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
    ("http://localhost:9000/", "http://localhost:9000"),
    ("", ""),
])
def test_地址合规(home, raw, want):
    assert settings.validate({"public_server": {"url": raw}})["public_server"]["url"] == want


@pytest.mark.parametrize("raw", [
    "http://spark.example.com", "http://127.0.0.1.evil.com", "ftp://x.example.com", "https://u:p@x.example.com",
    "https://x.example.com/api", "https://x.example.com?a=1", "spark.example.com", "https://", "https://a b.com",
    "http://localhost.evil.com", "javascript:alert(1)",
])
def test_地址不合规(home, raw):
    with pytest.raises(settings.SettingsError) as e:
        settings.validate({"public_server": {"url": raw}})
    assert "public_server.url" in e.value.errors


@pytest.mark.parametrize("raw", ["not-an-email", "a b@x.com", "a@", "@x.com", "中文@x.com"])
def test_邮箱不合规(home, raw):
    with pytest.raises(settings.SettingsError):
        settings.validate({"public_server": {"email": raw}})


def test_设置里不收密码字段(home):
    with pytest.raises(settings.SettingsError) as e:
        settings.save({"public_server": {"password": "x"}})
    assert "public_server.password" in e.value.errors


def test_默认值和没写时的开关(home):
    s = settings.load()["public_server"]
    assert s == {"url": "", "email": "", "count_highlights": True}
    assert settings.validate({})["public_server"]["count_highlights"] is True
    with pytest.raises(settings.SettingsError):
        settings.validate({"public_server": {"count_highlights": "yes"}})


def test_describe带上这组设置(home):
    d = settings.describe()
    assert d["settings"]["public_server"]["url"] == ""


# ---------------------------------------------------------------- hub 上的接口

@pytest.fixture
def client(link):
    from server import hub
    return hub.hub.test_client()


def _call(client, method, path, body=None):
    return client.open(path, method=method, json=body, base_url="http://127.0.0.1:8760")


def test_接口_没连时只有configured_false且不碰钥匙串(link, client, monkeypatch):
    class Boom:
        def __getattr__(self, n):
            raise AssertionError("碰了钥匙串")
    monkeypatch.setattr(public_link, "KEYCHAIN", Boom())
    r = _call(client, "GET", "/api/public-link")
    assert r.status_code == 200 and r.get_json() == {"configured": False}
    assert _call(client, "POST", "/api/public-link/sync").status_code == 400
    assert not (link.home / "public-link.json").exists()


def test_接口_连接_断开(link, client):
    r = _call(client, "POST", "/api/public-link/connect", {"url": URL, "email": EMAIL_A, "password": PW})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["configured"] is True and body["email"] == EMAIL_A
    assert PW not in r.get_data(as_text=True)
    assert link.kc.items == {link.account: PW}
    r = _call(client, "GET", "/api/public-link")
    assert PW not in r.get_data(as_text=True) and r.get_json()["configured"] is True
    r = _call(client, "POST", "/api/public-link/disconnect")
    assert r.get_json() == {"configured": False} and link.kc.items == {}


def test_接口_连接失败返回原因(link, client):
    r = _call(client, "POST", "/api/public-link/connect", {"url": URL, "email": EMAIL_A, "password": "中文密码"})
    assert r.status_code == 400 and "英文" in r.get_json()["error"]
    r = _call(client, "POST", "/api/public-link/connect", {"url": "http://example.com", "email": EMAIL_A, "password": PW})
    assert r.status_code == 400
    r = _call(client, "POST", "/api/public-link/connect", [1, 2])
    assert r.status_code == 400


def test_接口_计入开关(link, client):
    link.connect()
    r = _call(client, "POST", "/api/public-link/count", {"enabled": False})
    assert r.status_code == 200 and r.get_json()["count_highlights"] is False
    assert settings.get("public_server.count_highlights") is False
    assert _call(client, "POST", "/api/public-link/count", {"enabled": "no"}).status_code == 400


def test_接口_跨站请求被挡(link, client):
    r = client.open("/api/public-link/disconnect", method="POST", base_url="http://127.0.0.1:8760",
                    headers={"Origin": "http://evil.example.com"})
    assert r.status_code == 403


# ---------------------------------------------------------------- 订阅建议（设置页「建议订阅」）

SUG = {"kind": "podcast", "url": "https://feeds.example.com/show.xml", "title": "某播客", "reason": "我常听"}


def test_建议_没连时回400且不碰钥匙串(link, client, monkeypatch):
    class Boom:
        def __getattr__(self, n):
            raise AssertionError("碰了钥匙串")
    monkeypatch.setattr(public_link, "KEYCHAIN", Boom())
    assert _call(client, "GET", "/api/public-link/suggestions").status_code == 400
    assert _call(client, "POST", "/api/public-link/suggestions", SUG).status_code == 400
    assert _call(client, "DELETE", "/api/public-link/suggestions/x").status_code == 400


def test_建议_提交_列出_撤回(link, client):
    link.connect()
    r = _call(client, "POST", "/api/public-link/suggestions", SUG)
    assert r.status_code == 201 or r.status_code == 200, r.get_json()
    sid = r.get_json()["id"]
    items = _call(client, "GET", "/api/public-link/suggestions").get_json()["items"]
    assert [(x["id"], x["status"], x["title"]) for x in items] == [(sid, "pending", "某播客")]
    assert "url" not in items[0]                                   # 服务器不回链接
    # 同一个源再提：409，原因给人看
    r = _call(client, "POST", "/api/public-link/suggestions", SUG)
    assert r.status_code == 409 and r.get_json()["code"] == "duplicate"
    assert _call(client, "DELETE", f"/api/public-link/suggestions/{sid}").status_code == 200
    items = _call(client, "GET", "/api/public-link/suggestions").get_json()["items"]
    assert items[0]["status"] == "withdrawn"
    # 已撤回的再撤回：409
    r = _call(client, "DELETE", f"/api/public-link/suggestions/{sid}")
    assert r.status_code == 409 and r.get_json()["code"] == "already_decided"


@pytest.mark.parametrize("body,want", [
    ({**SUG, "kind": "video"}, "种类"),
    ({**SUG, "url": "  "}, "链接"),
    ({**SUG, "reason": "字" * 501}, "太长"),
])
def test_建议_本地先挡坏输入_不发请求(link, client, body, want):
    link.connect()
    before = len(link.requests_to("/suggestions"))
    r = _call(client, "POST", "/api/public-link/suggestions", body)
    assert r.status_code == 400 and want in r.get_json()["error"]
    assert len(link.requests_to("/suggestions")) == before


def test_建议_带令牌的链接服务器拒绝_原因原样给人看(link, client):
    link.connect()
    r = _call(client, "POST", "/api/public-link/suggestions", {**SUG, "url": "https://u:p@feeds.example.com/x.xml"})
    assert r.status_code == 400 and r.get_json()["error"]
    assert "p@feeds" not in r.get_data(as_text=True)


def test_建议_撤回别人的或不存在的回404(link, client):
    link.connect()
    assert _call(client, "DELETE", "/api/public-link/suggestions/nope").status_code == 404


def test_建议_设置页脚本有建议块且带语法():
    import pathlib
    js = pathlib.Path(__file__).resolve().parent.parent / "static" / "settings.js"
    text = js.read_text("utf-8")
    for needle in ("/api/public-link/suggestions", "psSuggest", "sg.hidden = !on", "撤回"):
        assert needle in text

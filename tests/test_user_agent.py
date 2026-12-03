"""对外请求的 User-Agent（2026-12-03 定）：默认一律 Spark/1.0，只有 mp.weixin.qq.com 用浏览器 UA。

请求全用替身拦下：不联网、不连 Ollama、不碰 ~/.spark 和真实笔记库。
"""
import json
import types
import urllib.error
import urllib.request
from unittest import mock

import pytest

from core import llm, model_catalog, remote_tasks, sources, user_agent
from core.services import covers as covers_service
from core.user_agent import BROWSER_UA, IPHONE_UA, SPARK_UA, user_agent_for
from apps.summit import asr_backends

WX = "https://mp.weixin.qq.com/s/AbCdEf"
# conftest 会把 _get_json 换成一律报错的替身；导入时先留住真的，下面再拦它里面的 urlopen
_REAL_GET_JSON = model_catalog._get_json


class _Resp:
    def __init__(self, body=b"{}", url=""):
        self._body = body
        self._url = url
        self.status = 200
        self.headers = {}

    def read(self, n=-1):
        return self._body

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _ua(req) -> str:
    return req.get_header("User-agent") or ""


# ---------------------------------------------------------------- 规则本身

def test_默认是_Spark_1_0():
    assert SPARK_UA == "Spark/1.0"
    for url in ("https://example.com/a", "http://weixin.qq.com/x", "https://qq.com/", "https://www.mp.weixin.qq.com/s/x",
                "https://sub.mp.weixin.qq.com/s/x", "", "不是网址", "ftp://mp.weixin.qq.com.cn/"):
        assert user_agent_for(url) == SPARK_UA, url


@pytest.mark.parametrize("url", [WX, "http://mp.weixin.qq.com/s?__biz=1", "https://MP.WeiXin.QQ.com/s/x",
                                 "https://mp.weixin.qq.com./s/x", "https://mp.weixin.qq.com:443/s/x"])
def test_公众号文章页用浏览器_UA(url):
    assert user_agent_for(url) == BROWSER_UA


@pytest.mark.parametrize("url", [
    "https://mp.weixin.qq.com.evil.com/s/x",
    "https://weixin.qq.com.evil/s/x",
    "https://mp.weixin.qq.com.evil/s/x",
    "https://evilmp.weixin.qq.com/s/x",
    "https://mp-weixin.qq.com/s/x",
    "https://evil.com/mp.weixin.qq.com",
    "https://evil.com/?u=https://mp.weixin.qq.com/s/x",
    "https://evil.com#mp.weixin.qq.com",
    "https://mp.weixin.qq.com@evil.com/s/x",
    "https://mp.weixin.qq.com:x@evil.com/s/x",
    "https://evil.com\\.mp.weixin.qq.com/",
    "https://mp.weixin.qq.com%2eevil.com/",
    "https://[::1]/mp.weixin.qq.com",
    "https://mp.weixin.qq.com../s/x",
    "https://mp%2eweixin.qq.com/s/x",
])
def test_伪造的主机不算例外(url):
    assert user_agent_for(url) == SPARK_UA


def test_UA_里没有身份信息():
    for ua in (SPARK_UA, BROWSER_UA, IPHONE_UA):
        low = ua.lower()
        assert "minxu" not in low and "github" not in low and "http" not in low and "@" not in low


# ---------------------------------------------------------------- 抓网页：sources._http_get

@pytest.fixture
def fake_opener(monkeypatch):
    seen = []

    def open_(req, timeout=None):
        seen.append(req)
        return _Resp(b"<html></html>", req.full_url)
    monkeypatch.setattr(sources, "_check_fetchable", lambda url: [("fake", ("203.0.113.1", 0))])
    monkeypatch.setattr(sources, "_opener", types.SimpleNamespace(open=open_))
    return seen


def test_抓网页默认带_Spark(fake_opener):
    sources.http_get("https://example.com/post")
    assert _ua(fake_opener[-1]) == SPARK_UA


def test_抓公众号文章带浏览器_UA(fake_opener):
    sources.http_get(WX)
    assert _ua(fake_opener[-1]) == BROWSER_UA


def test_抓伪造主机带_Spark(fake_opener):
    sources.http_get("https://mp.weixin.qq.com.evil.com/s/x")
    assert _ua(fake_opener[-1]) == SPARK_UA


def test_显式给的_UA_照用(fake_opener):
    sources.http_get("https://www.xiaohongshu.com/explore/1", user_agent=IPHONE_UA)
    assert _ua(fake_opener[-1]) == IPHONE_UA


def test_订阅源请求带_Spark_403_不换浏览器_UA(fake_opener, monkeypatch):
    def open_(req, timeout=None):
        fake_opener.append(req)
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)
    monkeypatch.setattr(sources, "_opener", types.SimpleNamespace(open=open_))
    with pytest.raises(RuntimeError):
        sources.fetch_rss_playlist("https://example.com/feed.xml")
    assert [_ua(r) for r in fake_opener] == [SPARK_UA]


# ---------------------------------------------------------------- 跳转以后按新主机重定

def _redirect(req, newurl, monkeypatch):
    monkeypatch.setattr(sources, "_check_fetchable", lambda url: [("fake", ("203.0.113.1", 0))])
    return sources._SafeRedirectHandler().redirect_request(req, None, 302, "Found", {}, newurl)


def _auto_req(url):
    req = urllib.request.Request(url, headers={"User-Agent": user_agent_for(url)})
    req._spark_auto_ua = True
    return req


def test_从别的站跳进公众号_换浏览器_UA(monkeypatch):
    new = _redirect(_auto_req("https://example.com/go"), WX, monkeypatch)
    assert _ua(new) == BROWSER_UA


def test_从公众号跳出去_换回_Spark(monkeypatch):
    new = _redirect(_auto_req(WX), "https://example.com/after", monkeypatch)
    assert _ua(new) == SPARK_UA
    # 再跳一次也照样按主机定
    assert _ua(_redirect(new, WX, monkeypatch)) == BROWSER_UA


def test_跳到伪造主机_仍是_Spark(monkeypatch):
    new = _redirect(_auto_req(WX), "https://mp.weixin.qq.com.evil.com/s/x", monkeypatch)
    assert _ua(new) == SPARK_UA


def test_显式_UA_跳转后不改(monkeypatch):
    req = urllib.request.Request("https://xhslink.com/a", headers={"User-Agent": IPHONE_UA})
    req._spark_auto_ua = False
    new = _redirect(req, "https://www.xiaohongshu.com/explore/1", monkeypatch)
    assert _ua(new) == IPHONE_UA


def test_http_get_的请求标了自动_UA(fake_opener):
    sources.http_get("https://example.com/a")
    sources.http_get("https://example.com/b", user_agent=IPHONE_UA)
    assert [r._spark_auto_ua for r in fake_opener] == [True, False]


# ---------------------------------------------------------------- 封面

def test_封面请求按网址取_UA(monkeypatch):
    seen = []

    class Opener:
        def open(self, req, timeout=None):
            seen.append(req)
            raise urllib.error.URLError("拦下，不联网")
    monkeypatch.setattr(covers_service, "ALLOW_PRIVATE_HOSTS", True)   # 跳过 DNS 解析，不联网
    monkeypatch.setattr(covers_service.urllib.request, "build_opener", lambda *a: Opener())
    for url in ("https://example.com/c.png", WX):
        with pytest.raises(Exception):
            covers_service.default_fetch(url, expect_image=True)
    assert [_ua(r) for r in seen] == [SPARK_UA, BROWSER_UA]


# ---------------------------------------------------------------- 模型：llm、模型列表

@pytest.fixture
def fake_urlopen(monkeypatch):
    seen = []

    def urlopen(req, timeout=None, context=None):
        seen.append(req)
        body = {"choices": [{"message": {"content": "ok"}}], "message": {"content": "ok"}, "models": [], "data": []}
        return _Resp(json.dumps(body).encode())
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return seen


def test_第三方兼容_API_带_Spark(fake_urlopen):
    llm._call_openai_compatible_api("hi", "k", "m", "https://api.example.com/v1")
    assert _ua(fake_urlopen[-1]) == SPARK_UA


def test_Ollama_请求带_Spark(fake_urlopen):
    llm._call_ollama_api("hi", "m", "http://127.0.0.1:1")
    llm.list_ollama_models("http://127.0.0.1:1")
    assert [_ua(r) for r in fake_urlopen] == [SPARK_UA, SPARK_UA]


def test_Anthropic_SDK_换成_Spark(monkeypatch):
    got = {}

    class Client:
        def __init__(self, **kw):
            got.update(kw)
            self.messages = types.SimpleNamespace(stream=self._stream)

        def _stream(self, **kw):
            from contextlib import contextmanager

            @contextmanager
            def m():
                yield types.SimpleNamespace(get_final_message=lambda: types.SimpleNamespace(
                    content=[types.SimpleNamespace(type="text", text="ok")]))
            return m()
    monkeypatch.setattr(llm, "_THINKING_OFF", {})
    monkeypatch.setitem(__import__("sys").modules, "anthropic", types.SimpleNamespace(Anthropic=Client))
    llm._call_anthropic_api("hi", "k", "claude-x")
    assert got["default_headers"] == {"User-Agent": SPARK_UA}


def test_模型列表请求带_Spark(fake_urlopen):
    _REAL_GET_JSON("https://api.example.com/v1/models", {"x-api-key": "k"})
    assert _ua(fake_urlopen[-1]) == SPARK_UA


# ---------------------------------------------------------------- 转写

def test_转写请求带_Spark(monkeypatch):
    seen = []

    def open_(req, timeout=None):
        seen.append(req)
        return _Resp(b'{"model": "m"}')
    monkeypatch.setattr(asr_backends._NO_REDIRECT_OPENER, "open", open_)
    asr_backends._http_json("https://asr.example.com/transcribe", method="POST", body=b"x",
                            headers={"Authorization": "Bearer k", "User-Agent": "Python-urllib/3"})
    cfg = types.SimpleNamespace(api_base="https://asr.example.com", api_key="k")
    asr_backends._server_model(cfg)
    assert [_ua(r) for r in seen] == [SPARK_UA, SPARK_UA]
    assert seen[0].get_header("Authorization") == "Bearer k", "别的请求头照旧"


# ---------------------------------------------------------------- 同步：GitHub

def test_GitHub_请求带_Spark():
    seen = []

    def opener(req, timeout=None):
        seen.append(req)
        return _Resp(b"{}")
    remote_tasks.GitHub("o/r", "t", opener=opener)._req("GET", "/repos/o/r")
    assert _ua(seen[-1]) == SPARK_UA


def test_UA_只在一处定():
    assert sources.SPARK_UA is user_agent.SPARK_UA
    from core import clips
    assert clips.IPHONE_UA is user_agent.IPHONE_UA
    assert not hasattr(sources, "_UA") and not hasattr(sources, "_FEED_UA")
    assert not hasattr(covers_service, "USER_AGENT")

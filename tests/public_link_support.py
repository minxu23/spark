"""M8 个人版连接的测试底座：把真的云端 Flask app（tests/test_cloud_api_catalog 的 world）接到个人版的 PublicClient 上。

请求不走网络：transport 把请求交给 app.test_client()，所以请求和响应的形状都是服务端代码真实的。
笔记库、设置文件、废纸篓、钥匙串全在 tmp_path 里或内存里，不碰真钥匙串、不碰 ~/.spark。
"""
from __future__ import annotations

import json
import types
import urllib.parse

import pytest

from cloud.accounts import passwords
from core import public_link, remote_tasks
from core.public_client import Response, TooLarge
from core.public_keychain import MemoryKeychain
from tests.test_cloud_api_catalog import DOMAIN, EMAIL_A, PW, world  # noqa: F401  (world 是 fixture)

URL = f"https://{DOMAIN}"


@pytest.fixture
def fast_hash(monkeypatch):
    monkeypatch.setattr(passwords, "CURRENT", passwords.Params(n=2 ** 10, r=8, p=1))


def make_transport(app, log=None):
    c = app.test_client()

    def transport(method, url, headers, body, sink=None, max_bytes=1 << 30):
        p = urllib.parse.urlsplit(url)
        target = p.path + (f"?{p.query}" if p.query else "")
        if log is not None:
            log.append((method, target, dict(headers), body))
        h = {"Host": DOMAIN, **headers}
        resp = c.open(target, method=method, data=body, headers=h, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        hdrs = {k.lower(): v for k, v in resp.headers}
        if sink is not None and resp.status_code == 200:
            if len(resp.data) > max_bytes:
                raise TooLarge("文件超过大小上限")
            with open(sink, "wb") as f:
                f.write(resp.data)
            return Response(200, hdrs, b"", len(resp.data))
        return Response(resp.status_code, hdrs, resp.data)
    return transport


class Link:
    """一个测试里用到的东西。"""

    def __init__(self, world, tmp_path, monkeypatch):
        self.world = world
        self.c = world["c"]
        self.vault = tmp_path / "vault"
        self.spark = self.vault / "Spark"
        self.spark.mkdir(parents=True)
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.trash = tmp_path / "trash"
        self.log: list = []
        self.kc = MemoryKeychain()
        world["app"].extensions["spark_source_limiter"] = types.SimpleNamespace(hit=lambda source: None)
        monkeypatch.setenv("SPARK_VAULT", str(self.vault))
        monkeypatch.setenv("SPARK_SETTINGS_FILE", str(self.home / "settings.json"))
        monkeypatch.setenv("SPARK_HOME", str(self.home))
        monkeypatch.setenv("SPARK_NO_BROWSER", "1")
        monkeypatch.setattr(remote_tasks, "trash_dir", lambda: str(self.trash))
        monkeypatch.setattr(public_link, "KEYCHAIN", self.kc)
        monkeypatch.setattr(public_link, "TRANSPORT", make_transport(world["app"], self.log))
        monkeypatch.setattr(public_link, "SLEEP", lambda s: None)
        monkeypatch.setattr(public_link, "start", lambda: False)          # 测试里直接调 run_once，不起线程
        monkeypatch.setitem(public_link._RT, "client", None)
        monkeypatch.setitem(public_link._RT, "client_key", None)
        monkeypatch.setitem(public_link._RT, "fails", 0)
        self.account = f"{EMAIL_A}@{DOMAIN}"

    def follow(self, *ids):
        for sid in ids:
            r = self.c.call("PUT", f"/api/v1/follows/{sid}", token=self.world["ta"])
            assert r.status_code == 200

    def connect(self, password=PW, email=EMAIL_A):
        out, code = public_link.connect(URL, email, password)
        assert code == 200, out
        return out

    def sync(self, manual=True):
        return public_link.run_once(manual=manual)

    def state(self):
        return json.loads((self.home / "public-link.json").read_text("utf-8"))

    def local(self, rel):
        return self.vault / rel

    def trashed(self):
        return sorted(p.name for p in self.trash.iterdir()) if self.trash.exists() else []

    def puts(self, path="/api/v1/public-notes/highlights"):
        return [x for x in self.log if x[0] == "PUT" and x[1] == path]

    def requests_to(self, fragment):
        return [x for x in self.log if fragment in x[1]]


@pytest.fixture
def link(world, tmp_path, monkeypatch, fast_hash):
    return Link(world, tmp_path, monkeypatch)

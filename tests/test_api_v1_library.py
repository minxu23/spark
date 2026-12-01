"""/ 的只读数据接口（D4）：订阅、标签索引、相关推荐。

笔记库、订阅文件、SPARK_HOME 都在临时目录里。不联网。
"""

import json
import os

import pytest
from werkzeug.test import Client

from core import cable_sync, related_store, subscriptions_store, tags
from core.api_v1 import app as api_app
from core.api_v1 import credentials, device

H = {"Host": "127.0.0.1:8760"}
HOME_DIR = os.path.expanduser("~")


@pytest.fixture
def vault_dir(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    (v / "Spark" / "剪藏").mkdir(parents=True)
    monkeypatch.setenv("SPARK_VAULT", str(v))
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(tmp_path / "subs.json"))
    return v


@pytest.fixture
def local(vault_dir):
    return api_app.create_app(api_app.LOCAL).test_client()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _seed(vault_dir):
    _write(vault_dir / "Spark" / "剪藏" / "a.md", "# a\n")
    _write(vault_dir / "Spark" / "剪藏" / "b.md", "# b\n")
    tags.update(str(vault_dir), lambda d: (d["aliases"].update({"ai": "AI"}),
                                           d["kinds"].update({"AI": "tech"}),
                                           d["docs"].update({"剪藏/a.md": ["AI"]}),
                                           d["sources"].update({"信息跟进/x": "新闻"})))
    related_store_data = {"version": 1, "docs": {
        "剪藏/a.md": [{"p": "剪藏/b.md", "r": "共同：AI"}, {"p": "剪藏/gone.md", "r": "共同：x"}]}}
    _write(vault_dir / "Spark" / ".related.json", related_store.dumps(related_store_data))


def _walk_strings(x):
    if isinstance(x, dict):
        for k, v in x.items():
            yield k
            yield from _walk_strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk_strings(v)
    elif isinstance(x, str):
        yield x


def _no_abs(resp, *extra):
    text = resp.get_data(as_text=True)
    assert HOME_DIR not in text
    for bad in extra:
        assert str(bad) not in text
    for s in _walk_strings(resp.get_json()):
        assert not s.startswith("/") and not s.startswith("~"), s


# ---------------------------------------------------------------- 订阅

def _add_subs(vault_dir, tmp_path):
    inside = vault_dir / "Spark" / "播客" / "节目甲"
    outside = tmp_path / "elsewhere" / "节目乙"
    a = subscriptions_store.add(url="https://example.com/a.xml", name="节目甲", category="",
                                output_dir=str(vault_dir), source_type="rss", kind="podcast")
    b = subscriptions_store.add(url="https://example.com/b.xml", name="节目乙", category="新闻",
                                output_dir=str(vault_dir), source_type="rss", kind="track")
    subscriptions_store.update(a["id"], {"folder": str(inside)})
    subscriptions_store.update(b["id"], {"folder": str(outside)})
    return inside, outside


def test_订阅_和导出函数给手机的一样_文件夹相对笔记库(local, vault_dir, tmp_path):
    inside, outside = _add_subs(vault_dir, tmp_path)
    r = local.get("/subscriptions", headers=H)
    assert r.status_code == 200
    got = r.get_json()["subscriptions"]
    assert got == cable_sync.export_subscriptions(str(vault_dir))
    by = {s["name"]: s for s in got}
    assert by["节目甲"]["folder"] == "Spark/播客/节目甲"
    assert by["节目乙"]["folder"] == ""      # 在笔记库外面的留空
    assert set(by["节目甲"]) >= {"id", "name", "url", "kind", "source_type", "category", "folder", "ignored_ids",
                                 "skip_shorts"}
    _no_abs(r, tmp_path, vault_dir)


def test_订阅_走导出函数(local, vault_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(cable_sync, "export_subscriptions", lambda root: calls.append(root) or [{"id": "s1"}])
    r = local.get("/subscriptions", headers=H)
    assert r.get_json() == {"subscriptions": [{"id": "s1"}]}
    assert calls == [str(vault_dir)]


def test_订阅_没有订阅是空列表(local):
    assert local.get("/subscriptions", headers=H).get_json() == {"subscriptions": []}


# ---------------------------------------------------------------- 标签

def test_标签_和tags_load一致且格式同文件(local, vault_dir, tmp_path):
    _seed(vault_dir)
    r = local.get("/tags", headers=H)
    body = r.get_json()
    idx = tags.load(str(vault_dir))
    assert body == {"version": 1, "aliases": idx["aliases"], "kinds": idx["kinds"], "docs": idx["docs"],
                    "sources": idx["sources"]}
    assert body["aliases"] == {"ai": "AI"} and body["docs"] == {"剪藏/a.md": ["AI"]}
    _no_abs(r, tmp_path)


def test_标签_没有文件是空表(local):
    assert local.get("/tags", headers=H).get_json() == {
        "version": 1, "aliases": {}, "kinds": {}, "docs": {}, "sources": {}}


def test_标签_坏文件是空表(local, vault_dir):
    _write(vault_dir / "Spark" / ".tags.json", "{not json")
    assert local.get("/tags", headers=H).get_json()["docs"] == {}


# ---------------------------------------------------------------- 相关推荐

def test_相关_整份和related_load一致(local, vault_dir):
    _seed(vault_dir)
    r = local.get("/related", headers=H)
    assert r.get_json() == related_store.load(str(vault_dir))


def test_相关_一篇的推荐_路径相对笔记库_缺的跳过(local, vault_dir, tmp_path):
    _seed(vault_dir)
    r = local.get("/related", query_string={"path": "Spark/剪藏/a.md"}, headers=H)
    assert r.status_code == 200
    assert r.get_json() == {"path": "Spark/剪藏/a.md",
                            "items": [{"path": "Spark/剪藏/b.md", "reason": "共同：AI"}]}
    _no_abs(r, tmp_path, vault_dir)


def test_相关_不是条目_不在Spark下_都是空列表(local, vault_dir):
    _seed(vault_dir)
    for p in ("Spark/剪藏/b.md", "Spark/剪藏/none.md", "其他/a.md", "Spark"):
        r = local.get("/related", query_string={"path": p}, headers=H)
        assert r.status_code == 200 and r.get_json()["items"] == [], p


def test_相关_没有文件是空列表(local):
    r = local.get("/related", query_string={"path": "Spark/剪藏/a.md"}, headers=H)
    assert r.status_code == 200 and r.get_json()["items"] == []
    assert local.get("/related", headers=H).get_json() == {"version": 1, "docs": {}}


@pytest.mark.parametrize("bad", ["../x.md", "Spark/../../etc/passwd", "/etc/passwd", "Spark/.tags.json",
                                 "C:/x", "~/x", "Spark\\a.md", "", "a//b"])
def test_相关_路径越界被拒(local, vault_dir, bad):
    _seed(vault_dir)
    r = local.get("/related", query_string={"path": bad}, headers=H)
    assert r.status_code == 400
    assert r.get_json()["error"]["code"] == "bad_path"


def test_相关_指向库外的符号链接被拒(local, vault_dir, tmp_path):
    _seed(vault_dir)
    out = tmp_path / "outside"
    out.mkdir()
    os.symlink(out, vault_dir / "Spark" / "link")
    r = local.get("/related", query_string={"path": "Spark/link/a.md"}, headers=H)
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "bad_path"


def test_相关_推荐里写了越界路径的那一条丢掉(local, vault_dir, tmp_path):
    _seed(vault_dir)
    _write(tmp_path / "secret.md", "x")
    data = {"version": 1, "docs": {"剪藏/a.md": [{"p": "../../secret.md", "r": "x"},
                                                 {"p": "剪藏/b.md", "r": "ok"}]}}
    _write(vault_dir / "Spark" / ".related.json", related_store.dumps(data))
    r = local.get("/related", query_string={"path": "Spark/剪藏/a.md"}, headers=H)
    assert r.get_json()["items"] == [{"path": "Spark/剪藏/b.md", "reason": "ok"}]


# ---------------------------------------------------------------- 设备入口

@pytest.fixture
def device_client(vault_dir, tmp_path, monkeypatch):
    home = tmp_path / "spark_home"
    home.mkdir()
    monkeypatch.setenv("SPARK_HOME", str(home))
    return Client(device.wsgi_app()), credentials.device_token()


@pytest.mark.parametrize("path", ["/api/v1/subscriptions", "/api/v1/tags", "/api/v1/related",
                                  "/api/v1/related?path=Spark/a.md"])
def test_设备入口_没有令牌401_有令牌200(device_client, path):
    c, tok = device_client
    r = c.get(path)
    assert r.status_code == 401 and r.get_json()["error"]["code"] == "unauthorized"
    assert c.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get(path, headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_没有写接口(local):
    for p in ("/subscriptions", "/tags", "/related"):
        r = local.post(p, headers={**H, "Idempotency-Key": "k" + p, api_app.CLIENT_VERSION_HEADER: "1"})
        assert r.status_code == 405


def test_全部响应不含本机绝对路径(local, vault_dir, tmp_path):
    _seed(vault_dir)
    _add_subs(vault_dir, tmp_path)
    for p in ("/subscriptions", "/tags", "/related",
              "/related?path=Spark/剪藏/a.md", "/related?path=../x"):
        r = local.get(p, headers=H)
        text = r.get_data(as_text=True)
        assert str(tmp_path) not in text and HOME_DIR not in text, p

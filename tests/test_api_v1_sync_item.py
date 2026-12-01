"""/api/v1/sync/item、/api/v1/sync/prefs（阶段 E2，约定见 docs/api-v1.md「一件发件箱任务」「阅读设置」）。

- 对照：同一件任务走数据线（发件箱 → check_device）和走 /sync/item，结果、笔记库要一样；
- track_item 重放：同一个幂等键原样重放、不再执行；换了键再交，tracking.save_item 自己认出「已经有了」，不重复记行；
- images：整件交给后台下图队列跑 save_images；
- save 的退路：X-Spark-Edit 放不下的大 images，PUT 回 400，同一件走 /sync/item 照收；
- 路径沙箱、类型白名单、鉴权、幂等键；
- 阅读设置谁后改用谁的，跟数据线是同一条规则；
- 幂等记录落盘：服务重启（重新 create_app）后用同一个键重放，返回同一个结果，冲突副本不存第二份。
笔记库、~/.spark、废纸篓、冲突副本都在临时目录里。不联网（下图换掉）。
"""

import hashlib
import json
import os
import re
import shutil
import time
import uuid

import pytest
from werkzeug.test import Client

# apps/summit2md 启动时登记「存一期节目」「存一篇信息文章」（core/services/item_save），同 tests/test_cable_sync.py
import apps.summit2md.server  # noqa: F401
from core import cable_sync as cs
from core import remote_tasks
from core.api_v1 import app as api_app
from core.api_v1 import credentials, device
from core.api_v1 import sync as sync_api

V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}
REVIEW_REL = "output/复盘/复盘_阅读_手机.md"
CLIP_REL = "Spark/剪藏/20261103_T.md"
CLIP = "---\ntitle: \"T\"\nurl: \"https://e.com/a\"\n---\n\n# T\n\n第一段。\n"


def sha(t) -> str:
    return hashlib.sha256(t.encode("utf-8") if isinstance(t, str) else t).hexdigest()


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)


@pytest.fixture
def env(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    _write(str(v / CLIP_REL), CLIP)
    _write(str(v / "Spark" / "某节目" / ".manifest.json"), "{\"entries\": {}}")
    _write(str(v / "output" / "报告.md"), "报告")
    monkeypatch.setenv("SPARK_VAULT", str(v))
    monkeypatch.setattr(remote_tasks, "note_conflicts_dir", lambda: str(tmp_path / "conflicts"))
    monkeypatch.setattr(remote_tasks, "trash_dir", lambda: str(tmp_path / "trash"))
    monkeypatch.setattr(remote_tasks.clips, "download_images", lambda images, root, **kw: (0, 0))
    monkeypatch.setitem(cs._CALL, "fn", None)
    monkeypatch.setitem(cs._BOOK, "book", None)
    return v


@pytest.fixture
def client(env):
    return Client(api_app.create_app(api_app.LOCAL))


def _h(key=None, **extra):
    h = dict(V)
    h["Idempotency-Key"] = key or uuid.uuid4().hex
    h.update(extra)
    return h


def item(c, task, key=None, headers=None):
    return c.post("/sync/item", data=json.dumps(task, ensure_ascii=False).encode("utf-8"),
                  headers=_h(key) | {"Content-Type": "application/json"} | (headers or {}))


def _err(r):
    return r.get_json()["error"]["code"]


def _track(eid="0123456789abcdef", name="20261103_一篇文章.md", folder="Spark/信息跟进/AI Insider", **over):
    t = {"type": "track_item", "folder": folder, "name": name, "content": "# 一篇文章\n\n## 小结\n",
         "entry": {"id": eid, "title": "一篇文章", "url": "https://a.example/1", "publish_date": "20261103"},
         "summary": {"tldr": "一句话", "body": "- 要点"}}
    t.update(over)
    return t


def _episode(**over):
    t = {"type": "episode_item", "folder": "Spark/某节目",
         "entry": {"id": "abc_DEF-123", "title": "第一期：芯片", "url": "https://www.youtube.com/watch?v=abc_DEF-123",
                   "duration": 3725, "publish_date": "20261103", "sub_kind": "auto"},
         "summary": {"tldr": "一句话", "body": "### 本期要点\n- 要点 [1:05]", "guests": ["甲"], "topics": ["芯片"]},
         "paragraphs": [[0, "大家好"], [65, "今天聊芯片"]], "lang": "zh"}
    t.update(over)
    return t


# 写进去的「收录时刻」是当时的钟，两种传输各跑一遍可能跨了一分钟：比之前换成占位
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:[+-]\d{2}:?\d{2}|Z)?"
                    r"|\d{4}年\d{1,2}月\d{1,2}日(?: \d{1,2}:\d{2})?")


def _snapshot(v):
    out = {}
    for dirpath, _dirs, files in os.walk(v):
        for name in files:
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, v)
            if rel.endswith(".manifest.json"):
                m = json.load(open(p, encoding="utf-8"))
                for row in (m.get("entries") or {}).values():   # 时刻、排名每次不同，只比内容
                    for k in ("updated_at", "created_at", "processed_at", "captured_at"):
                        row.pop(k, None)
                out[rel] = _STAMP.sub("<T>", json.dumps(m, sort_keys=True, ensure_ascii=False))
            else:
                data = open(p, "rb").read()
                try:
                    out[rel] = _STAMP.sub("<T>", data.decode("utf-8"))
                except UnicodeDecodeError:
                    out[rel] = data
    return out


# ---------------------------------------------------------------- 跟数据线对照

class _Tr:
    def __init__(self, outbox, group):
        self.outbox, self.group = outbox, group

    def push(self, local_dir, dest):
        pass

    def pull_outbox(self, local_dir):
        if os.path.isdir(self.outbox):
            shutil.copytree(self.outbox, local_dir, dirs_exist_ok=True)

    def pull_group_dir(self, name, local_dir):
        pass


def _cable(tmp, raw, n=[0]):
    n[0] += 1
    tr = _Tr(str(tmp / f"outbox{n[0]}"), str(tmp / f"group{n[0]}"))
    tid = f"t{n[0]:04d}"
    _write(os.path.join(tr.outbox, f"{tid}.sync.json"), json.dumps({"id": tid, "title": "x", "task": raw}, ensure_ascii=False))
    cs.check_device({"id": "dev-1", "udid": "dev-1", "name": "测试", "transport": "wired"}, transport=tr)
    r = cs._book().results()["tasks"][tid]
    return r["state"], r.get("kind")


def _api(c, raw):
    r = item(c, raw)
    if r.status_code == 200:
        return "done", None
    return "failed", {409: _err(r) if r.status_code == 409 else None, 410: "gone", 422: "rejected"}[r.status_code]


CASES = {
    "track_item": [_track()],
    "track_item_twice": [_track(), _track()],
    "track_item_bad_entry": [_track(entry={"id": "nope"})],
    "episode_item": [_episode()],
    "episode_item_then_speech": [_episode(), _episode(speech={"text": "整理稿正文", "mode": "zh"})],
    "purge_images_still_there": [{"type": "purge_images", "path": CLIP_REL, "images": ["Spark/剪藏/attachments/a.jpg"]}],
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_跟数据线对照_结果和笔记库一样(tmp_path, monkeypatch, name):
    results = {}
    snaps = {}
    for way in ("cable", "api"):
        base = tmp_path / way
        base.mkdir()
        v = base / "vault"
        _write(str(v / CLIP_REL), CLIP)
        _write(str(v / "Spark" / "剪藏" / "attachments" / "a.jpg"), b"\xff\xd8\xff")
        _write(str(v / "Spark" / "某节目" / ".manifest.json"), "{\"entries\": {}}")
        monkeypatch.setenv("SPARK_VAULT", str(v))
        monkeypatch.setenv("SPARK_HOME", str(base / "home"))
        monkeypatch.setattr(remote_tasks, "note_conflicts_dir", lambda b=base: str(b / "conflicts"))
        monkeypatch.setattr(remote_tasks, "trash_dir", lambda b=base: str(b / "trash"))
        monkeypatch.setitem(cs._CALL, "fn", None)
        monkeypatch.setitem(cs._BOOK, "book", None)
        c = Client(api_app.create_app(api_app.LOCAL))
        results[way] = [(_cable(base, raw) if way == "cable" else _api(c, raw)) for raw in CASES[name]]
        snaps[way] = _snapshot(str(v))
    assert results["cable"] == results["api"]
    assert snaps["cable"] == snaps["api"]


# ---------------------------------------------------------------- track_item 重放

def test_track_item_同键重放不再执行_换键也不重复记行(client, env, monkeypatch):
    calls = []
    real = remote_tasks.save_track_item
    monkeypatch.setattr(remote_tasks, "save_track_item", lambda t: calls.append(1) or real(t))
    r1 = item(client, _track(), key="k-track")
    assert r1.status_code == 200 and r1.get_json()["result"].startswith("存进了笔记库")
    r2 = item(client, _track(), key="k-track")
    assert r2.headers.get("Idempotency-Replayed") == "true" and r2.get_json() == r1.get_json()
    assert calls == [1]
    r3 = item(client, _track())   # 换了键（例如幂等记录过期后再交）：tracking.save_item 按条目 id 认出已经有了
    assert r3.status_code == 200 and r3.get_json()["result"].startswith("已经有了")
    folder = env / "Spark" / "信息跟进" / "AI Insider"
    m = json.load(open(folder / ".manifest.json", encoding="utf-8"))
    assert list(m["entries"]) == ["0123456789abcdef"]
    assert sorted(p.name for p in folder.iterdir() if p.suffix == ".md") == ["20261103_一篇文章.md"]


def test_track_item_重启后同键重放(env):
    """幂等记录落盘：重新 create_app（相当于服务重启）后同一个键原样重放。"""
    c1 = Client(api_app.create_app(api_app.LOCAL))
    r1 = item(c1, _track(), key="k-restart")
    assert r1.status_code == 200
    c2 = Client(api_app.create_app(api_app.LOCAL))
    r2 = item(c2, _track(), key="k-restart")
    assert r2.headers.get("Idempotency-Replayed") == "true" and r2.get_json() == r1.get_json()
    assert r2.get_json()["result"].startswith("存进了笔记库")


def test_没登记存这类内容的模块_回503不记结果(client, env, monkeypatch):
    from core.errors import NotRegistered
    from core.services import item_save

    def boom():
        raise NotRegistered("没登记")
    monkeypatch.setattr(item_save.TRACK_ITEM, "get", boom)
    r = item(client, _track(), key="k-503")
    assert (r.status_code, _err(r)) == (503, "item_unavailable")
    monkeypatch.undo()
    monkeypatch.setenv("SPARK_VAULT", str(env))
    r = item(client, _track(), key="k-503")   # 5xx 不记幂等结果：同一个键能真的再交
    assert r.status_code == 200 and r.headers.get("Idempotency-Replayed") is None


# ---------------------------------------------------------------- images

def test_images_交给后台下图队列跑save_images(client, env, monkeypatch):
    got = []
    monkeypatch.setattr(remote_tasks.clips, "download_images",
                        lambda images, root, **kw: (got.append(dict(images)) or (len(images), 0)))
    images = {"Spark/剪藏/attachments/0123456789abcdef.jpg": "https://img.example/a.jpg"}
    r = item(client, {"type": "images", "path": CLIP_REL, "images": images})
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()["images_pending"] == 1
    sync_api._IMAGES["queue"].join()
    assert got == [images]
    sources = json.load(open(env / "Spark" / "剪藏" / ".image-sources.json", encoding="utf-8"))
    assert "0123456789abcdef.jpg" in json.dumps(sources)


def test_images_文章不在了也算交完(client, env, monkeypatch):
    got = []
    monkeypatch.setattr(remote_tasks.clips, "download_images", lambda images, root, **kw: got.append(1) or (0, 0))
    r = item(client, {"type": "images", "path": "Spark/剪藏/没有这篇.md",
                      "images": {"Spark/剪藏/attachments/0123456789abcdef.jpg": "https://img.example/a.jpg"}})
    assert r.status_code == 200
    sync_api._IMAGES["queue"].join()
    assert got == []


# ---------------------------------------------------------------- save 的退路：X-Spark-Edit 放不下

def _big_images(n=80):
    return {f"Spark/剪藏/attachments/{i:016x}.jpg": f"https://img.example/{'x' * 900}/{i}.jpg" for i in range(n)}


def test_save_大images_PUT放不下_走sync_item照收(client, env):
    images = _big_images()
    edit = json.dumps({"replace": True, "images": images})
    assert len(edit) > sync_api.MAX_EDIT_HEADER
    body = (CLIP + "\n新的一段。\n").encode("utf-8")
    r = client.put("/sync/file", query_string={"path": CLIP_REL}, data=body,
                   headers=_h(**{"X-Content-SHA256": sha(body), "If-Match": f'"{sha(CLIP)}"', "X-Spark-Edit": edit}))
    assert (r.status_code, _err(r)) == (400, "bad_edit_header")
    r = item(client, {"type": "save", "path": CLIP_REL, "content": body.decode("utf-8"), "replace": True,
                      "base": sha(CLIP), "bases": [sha(CLIP)], "images": images})
    assert r.status_code == 200, r.get_data(as_text=True)
    out = r.get_json()
    assert out["applied_sha"] == remote_tasks.blob_sha(body) and out["images_pending"] == len(images)
    assert (env / CLIP_REL).read_bytes() == body
    sync_api._IMAGES["queue"].join()


def test_save_走sync_item_冲突跟PUT一样(client, env, tmp_path):
    body = CLIP + "\n手机改的。\n"
    r = item(client, {"type": "save", "path": CLIP_REL, "content": body, "replace": True,
                      "base": "0" * 64, "bases": ["0" * 64]}, key="k-conflict")
    assert (r.status_code, _err(r)) == (409, "conflict") and r.get_json()["conflict_copy"].startswith("note-conflicts/")
    r2 = item(client, {"type": "save", "path": CLIP_REL, "content": body, "replace": True,
                       "base": "0" * 64, "bases": ["0" * 64]}, key="k-conflict")
    assert r2.status_code == 409 and r2.headers.get("Idempotency-Replayed") == "true"
    assert len(list((tmp_path / "conflicts").iterdir())) == 1


# ---------------------------------------------------------------- 白名单、路径、鉴权、幂等键

@pytest.mark.parametrize("task,code", [
    ({"type": "link", "url": "https://a.example"}, "unknown_type"),
    ({"type": "delete", "path": CLIP_REL}, "unknown_type"),
    ({"type": "cleanup"}, "unknown_type"),
    ({"path": CLIP_REL}, "unknown_type"),
])
def test_类型白名单(client, env, task, code):
    r = item(client, task)
    assert (r.status_code, _err(r)) == (400, code)


def test_请求体不是对象(client, env):
    r = client.post("/sync/item", data=b"[1,2]", headers=_h() | {"Content-Type": "application/json"})
    assert (r.status_code, _err(r)) == (400, "bad_request")


@pytest.mark.parametrize("task", [
    _track(folder="/etc"),
    _track(folder="Spark/信息跟进/../../x"),
    _track(name="../../../x.md"),
    _track(folder="Spark/.obsidian/x"),
    _episode(folder="~/x"),
    {"type": "purge_images", "path": CLIP_REL, "images": ["Spark/剪藏/attachments/../../../../etc/a.jpg"]},
    {"type": "purge_images", "path": "../outside.md", "images": []},
    {"type": "images", "path": CLIP_REL, "images": {"/tmp/a.jpg": "https://x/a.jpg"}},
    {"type": "save", "path": "../x.md", "content": "x"},
    {"type": "save", "content": "x"},
])
def test_越界路径_回400_什么都不做(client, env, task):
    before = _snapshot(str(env))
    r = item(client, task)
    assert (r.status_code, _err(r)) == (400, "bad_path"), r.get_data(as_text=True)
    assert _snapshot(str(env)) == before


def test_符号链接指到库外_回400(client, env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, env / "Spark" / "信息跟进")
    r = item(client, _track())
    assert (r.status_code, _err(r)) == (400, "bad_path")
    assert os.listdir(outside) == []


def test_内容不合规_回422(client, env):
    r = item(client, _track(content=""))
    assert (r.status_code, _err(r)) == (422, "rejected")


def test_要幂等键和版本(client, env):
    body = json.dumps(_track()).encode()
    r = client.post("/sync/item", data=body, headers=V | {"Content-Type": "application/json"})
    assert (r.status_code, _err(r)) == (400, "idempotency_key_required")
    r = client.post("/sync/item", data=body, headers={"Idempotency-Key": "k", "Content-Type": "application/json"})
    assert (r.status_code, _err(r)) == (409, "client_too_old")
    r = client.put("/sync/prefs", data=b'{"prefs": {}, "at": 1}', headers=V | {"Content-Type": "application/json"})
    assert (r.status_code, _err(r)) == (400, "idempotency_key_required")


def test_同一个键换了内容_回422(client, env):
    assert item(client, _track(), key="k-same").status_code == 200
    r = item(client, _track(eid="fedcba9876543210"), key="k-same")
    assert (r.status_code, _err(r)) == (422, "idempotency_key_reused")


@pytest.mark.parametrize("method,path,body", [
    ("POST", "/api/v1/sync/item", json.dumps(_track())),
    ("GET", "/api/v1/sync/prefs", ""),
    ("PUT", "/api/v1/sync/prefs", '{"prefs": {"a": 1}, "at": 5}'),
])
def test_设备入口_没令牌401_什么都不做(env, method, path, body):
    tok = credentials.device_token()
    c = Client(device.wsgi_app())
    h = _h() | {"Content-Type": "application/json"}
    r = c.open(path, method=method, data=body.encode(), headers=h)
    assert (r.status_code, _err(r)) == (401, "unauthorized")
    r = c.open(path, method=method, data=body.encode(), headers=h | {"Authorization": "Bearer nope"})
    assert r.status_code == 401
    assert not (env / "Spark" / "信息跟进").exists()
    assert cs.load_prefs() is None
    r = c.open(path, method=method, data=body.encode(), headers=h | {"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200, r.get_data(as_text=True)


def test_请求体上限(client, env):
    big = _track(content="字" * 10)
    raw = json.dumps(big).encode()
    pad = b" " * (sync_api.MAX_ITEM_BYTES + 1 - len(raw))
    r = client.post("/sync/item", data=raw + pad, headers=_h() | {"Content-Type": "application/json"})
    assert (r.status_code, _err(r)) == (413, "payload_too_large")


# ---------------------------------------------------------------- 阅读设置

def test_阅读设置_谁后改用谁的_跟数据线同一条规则(client, env, tmp_path):
    assert client.get("/sync/prefs").get_json() == {"prefs": None, "at": 0}
    r = client.put("/sync/prefs", json={"prefs": {"font": 18}, "at": 100.5}, headers=_h())
    assert r.get_json() == {"ok": True, "kept": True, "prefs": {"font": 18}, "at": 100.5}
    r = client.put("/sync/prefs", json={"prefs": {"font": 12}, "at": 50}, headers=_h())   # 旧的不收
    assert r.get_json() == {"ok": True, "kept": False, "prefs": {"font": 18}, "at": 100.5}
    # 数据线拉来的更旧的一份也不收；更新的收
    folder = tmp_path / "pulled"
    _write(str(folder / cs.PREFS), json.dumps({"prefs": {"font": 9}, "at": 60}))
    assert cs._keep_prefs(str(folder)) is False
    _write(str(folder / cs.PREFS), json.dumps({"prefs": {"font": 20}, "at": 200}))
    assert cs._keep_prefs(str(folder)) is True
    assert client.get("/sync/prefs").get_json() == {"prefs": {"font": 20}, "at": 200.0}
    r = client.put("/sync/prefs", json={"prefs": {"font": 21}, "at": 200}, headers=_h())   # 一样新不换
    assert r.get_json()["kept"] is False


@pytest.mark.parametrize("body", ['{"prefs": [], "at": 1}', '{"prefs": {}, "at": "1"}', '{"prefs": {}, "at": true}',
                                  '{"prefs": {}}', "[]", "x",
                                  json.dumps({"prefs": {"k": "x" * 5000}, "at": 1})])
def test_阅读设置_格式不对回400(client, env, body):
    r = client.put("/sync/prefs", data=body.encode(), headers=_h() | {"Content-Type": "application/json"})
    assert (r.status_code, _err(r)) == (400, "bad_request")
    assert cs.load_prefs() is None


# ---------------------------------------------------------------- 幂等记录落盘：重启后重放

def test_重启后同键重放_冲突副本不存第二份(env, tmp_path):
    body = (CLIP + "\n手机改的。\n").encode("utf-8")
    h = _h("k-put-restart", **{"X-Content-SHA256": sha(body), "If-Match": f'"{"0" * 64}"',
                               "X-Spark-Edit": json.dumps({"replace": True})})
    c1 = Client(api_app.create_app(api_app.LOCAL))
    r1 = c1.put("/sync/file", query_string={"path": CLIP_REL}, data=body, headers=h)
    assert (r1.status_code, _err(r1)) == (409, "conflict")
    assert len(list((tmp_path / "conflicts").iterdir())) == 1
    time.sleep(0.01)
    c2 = Client(api_app.create_app(api_app.LOCAL))   # 相当于服务重启：新的进程里新的存储，同一个库文件
    r2 = c2.put("/sync/file", query_string={"path": CLIP_REL}, data=body, headers=h)
    assert r2.status_code == 409 and r2.headers.get("Idempotency-Replayed") == "true"
    assert r2.get_json() == r1.get_json()
    assert len(list((tmp_path / "conflicts").iterdir())) == 1


def test_两个入口的幂等键互不相干(env):
    tok = credentials.device_token()
    local = Client(api_app.create_app(api_app.LOCAL))
    dev = Client(device.wsgi_app())
    assert item(local, _track(), key="k-both").status_code == 200
    r = dev.post("/api/v1/sync/item", data=json.dumps(_track(eid="fedcba9876543210")).encode(),
                 headers=_h("k-both") | {"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
    assert r.status_code == 200 and r.headers.get("Idempotency-Replayed") is None


@pytest.mark.parametrize("body", ['{"prefs": {}, "at": NaN}', '{"prefs": {}, "at": Infinity}',
                                  '{"prefs": {}, "at": -Infinity}', '{"prefs": {"a": NaN}, "at": 1}'])
def test_阅读设置_NaN和Infinity回400(client, env, body):
    r = client.put("/sync/prefs", data=body.encode(), headers=_h() | {"Content-Type": "application/json"})
    assert (r.status_code, _err(r)) == (400, "bad_request")
    assert cs.load_prefs() is None


# ---------------------------------------------------------------- 锁内二次核对

def _swap_in_lock(monkeypatch, swap):
    """拿锁的那一刻做 swap（模拟锁外核对之后、锁内核对之前，路径的某一级被换掉）。"""
    import contextlib
    real = sync_api._vault_lock

    @contextlib.contextmanager
    def lock(root):
        swap()
        with real(root):
            yield
    monkeypatch.setattr(sync_api, "_vault_lock", lock)


def test_锁内二次核对_换成指到库外的符号链接_拒(client, env, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    folder = env / "Spark" / "信息跟进"
    folder.mkdir(parents=True)   # 锁外核对时是笔记库里的普通文件夹

    def swap():
        folder.rmdir()
        os.symlink(outside, folder)
    _swap_in_lock(monkeypatch, swap)
    r = item(client, _track())
    assert (r.status_code, _err(r)) == (400, "bad_path")
    assert os.listdir(outside) == []


def test_锁内二次核对_换成库内另一处的符号链接_也拒(client, env, monkeypatch):
    other = env / "Spark" / "别处"
    other.mkdir(parents=True)
    folder = env / "Spark" / "信息跟进"
    folder.mkdir(parents=True)

    def swap():
        folder.rmdir()
        os.symlink(other, folder)
    _swap_in_lock(monkeypatch, swap)
    r = item(client, _track())
    assert (r.status_code, _err(r)) == (400, "bad_path")
    assert os.listdir(other) == []


def test_锁内二次核对_purge_images的图片路径被换_拒(client, env, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.jpg").write_bytes(b"\xff\xd8\xff")
    att = env / "Spark" / "剪藏" / "attachments"
    att.mkdir(parents=True)
    (env / CLIP_REL).unlink()   # 文章已经不在了：没拦住的话会去挪图片

    def swap():
        att.rmdir()
        os.symlink(outside, att)
    _swap_in_lock(monkeypatch, swap)
    r = item(client, {"type": "purge_images", "path": CLIP_REL, "images": ["Spark/剪藏/attachments/a.jpg"]})
    assert (r.status_code, _err(r)) == (400, "bad_path")
    assert (outside / "a.jpg").exists()

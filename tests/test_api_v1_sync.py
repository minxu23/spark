"""/api/v1/sync/ 同步接口（docs/电脑端演进方案.md D3；约定见 docs/api-v1.md）。

- 对照用例：数据线同步（core/cable_sync，发件箱 → check_device）和接口各跑一遍同一批用例（way 参数），
  结果（done / failed + kind）、笔记库、冲突副本、废纸篓都要一样；
- 接口自己的：并发编辑产生冲突副本；大文件流式上传、哈希不对时什么都不留；大小上限；每个接口的路径越界；
  设备入口没令牌 401；幂等重放；删除进废纸篓；「笔记库变了」通知。

笔记库、~/.spark、废纸篓、冲突副本都在临时目录里。不联网（下图换掉）。
"""

import base64
import hashlib
import io
import json
import os
import shutil
import threading
import uuid

import pytest
from werkzeug.test import Client

from core import cable_sync as cs
from core import clips, readlog, remote_tasks, sync_lock, vault_events
from core.api_v1 import app as api_app
from core.api_v1 import credentials, device
from core.api_v1 import sync as sync_api

V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}
T0 = 1_795_000_000_000

CLIP = """---
title: "T"
source: "S"
url: "https://e.com/a"
published: 2026-11-03
clipped: 2026-11-05
---

# T

- 来源：S
- 发布时间：2026年11月03日
- 收录时间：2026年11月05日

## 正文

第一段。
"""
REL = "Spark/剪藏/20261103_T.md"
NOTE_REL = "Spark/节目/transcripts/20261103_一.md"
NOTE = "# 一\n\n- 时长：约 1:00\n- 发布时间：2026年11月03日\n\n## 文字记录\n\n正文\n"
REVIEW_REL = "output/复盘/复盘_阅读_手机.md"
JOT_REL = "Spark/笔记/20261120 一条.md"


def sha(t) -> str:
    return hashlib.sha256(t.encode("utf-8") if isinstance(t, str) else t).hexdigest()


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)


@pytest.fixture
def env(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    _write(str(v / REL), CLIP)
    _write(str(v / NOTE_REL), NOTE)
    _write(str(v / "Spark" / "节目" / ".manifest.json"), "{}")
    _write(str(v / "Spark" / "节目" / ".cache" / "a.json"), "缓存")
    _write(str(v / "Spark" / "节目" / "logs" / "t.log"), "日志")
    _write(str(v / "Spark" / "节目" / "logs" / "说明.md"), "日志目录里的")
    _write(str(v / "Spark" / ".DS_Store"), "")
    _write(str(v / "Spark" / ".organization-backups" / "旧.md"), "备份")
    _write(str(v / "output" / "报告.md"), "报告")
    _write(str(v / "我的日记.md"), "私人")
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


def _conflicts(tmp_path):
    d = tmp_path / "conflicts"
    return sorted(d.iterdir()) if d.exists() else []


# ---------------------------------------------------------------- 请求小工具

def _headers(key=None, **extra):
    h = dict(V)
    h["Idempotency-Key"] = key or uuid.uuid4().hex
    h.update({k.replace("_", "-"): v for k, v in extra.items() if v is not None})
    return h


def _if_match(bases):
    return ", ".join(f'"{b}"' for b in bases) if bases else None


def put(c, rel, content, bases=(), edit=None, key=None, digest=None, headers=None):
    data = content.encode("utf-8") if isinstance(content, str) else content
    h = _headers(key, **{"X-Content-SHA256": digest or sha(data), "If-Match": _if_match(bases),
                         "X-Spark-Edit": json.dumps(edit) if edit is not None else None})
    h.update(headers or {})
    return c.put("/sync/file", query_string={"path": rel}, data=data, headers=h)


def delete(c, rel, bases=(), edit=None, key=None):
    h = _headers(key, **{"If-Match": _if_match(bases), "X-Spark-Edit": json.dumps(edit) if edit else None})
    return c.delete("/sync/file", query_string={"path": rel}, headers=h)


def attach(c, rel, data, key=None, digest=None):
    h = _headers(key, **{"X-Content-SHA256": digest or sha(data)})
    return c.post("/sync/attachment", query_string={"path": rel}, data=data, headers=h)


def _err(resp):
    return resp.get_json()["error"]["code"]


# ---------------------------------------------------------------- 两种传输：数据线、接口

class _Tr:
    def __init__(self, phone, outbox, group):
        self.phone, self.outbox, self.group = phone, outbox, group

    def push(self, local_dir, dest):
        shutil.copytree(local_dir, os.path.join(self.phone, dest), dirs_exist_ok=True)

    def pull_outbox(self, local_dir):
        if os.path.isdir(self.outbox):
            shutil.copytree(self.outbox, local_dir, dirs_exist_ok=True)

    def pull_group_dir(self, name, local_dir):
        src = os.path.join(self.group, name)
        if os.path.isdir(src):
            shutil.copytree(src, local_dir, dirs_exist_ok=True)

    def list_group_files(self, name):
        folder = os.path.join(self.group, name)
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    def pull_group_file(self, name, local_path):
        shutil.copyfile(os.path.join(self.group, name), local_path)


DEVICE = {"id": "dev-1", "udid": "dev-1", "name": "测试 iPhone", "transport": "wired"}


class CableWay:
    """手机任务放进发件箱，check_device 就地做；结果从任务记录里读。"""

    name = "cable"

    def __init__(self, tmp):
        self.tmp, self.n = tmp, 0

    def _tr(self):
        self.n += 1
        return _Tr(str(self.tmp / "phone"), str(self.tmp / f"outbox{self.n}"), str(self.tmp / f"group{self.n}"))

    def run(self, raw):
        tr = self._tr()
        tid = f"t{self.n:04d}"
        _write(os.path.join(tr.outbox, f"{tid}.sync.json"),
               json.dumps({"id": tid, "title": "x", "task": raw}, ensure_ascii=False))
        cs.check_device(DEVICE, transport=tr)
        r = cs._book().results()["tasks"][tid]
        return r["state"], r.get("kind")

    def readlog(self, lines):
        tr = self._tr()
        _write(os.path.join(tr.group, cs.READLOG, "phone.jsonl"), "\n".join(lines) + "\n")
        cs.check_device(DEVICE, transport=tr)

    def pdf(self, key, data):
        tr = self._tr()
        _write(os.path.join(tr.group, cs.PDF_OUTBOX, key.rsplit("/", 1)[1]), data)
        book = cs._book()
        cs.receive_pdfs(tr, book, os.environ["SPARK_VAULT"])
        return book.pdfs[key]["state"]


class ApiWay:
    """同一个任务换成接口请求：save → PUT（base、bases 进 If-Match，其余字段进 X-Spark-Edit），delete → DELETE。
    数据线的删除任务不比基准版本（parse_task 去掉 bases），所以对照时删除不带 If-Match。"""

    name = "api"

    def __init__(self, tmp):
        self.c = Client(api_app.create_app(api_app.LOCAL))

    def run(self, raw):
        raw = dict(raw)
        kind, path = raw.pop("type"), raw.pop("path")
        base, bases = raw.pop("base", None), raw.pop("bases", None) or []
        if kind == "save":
            content = raw.pop("content")
            ifm = ([base] if base else []) + [b for b in bases if b != base]
            r = put(self.c, path, content, ifm, edit=raw or None)
        else:
            r = delete(self.c, path, edit=raw or None)
        if r.status_code == 200:
            assert r.get_json()["ok"] is True
            return "done", None
        mapped = {409: _err(r) if r.status_code == 409 else None, 410: "gone", 422: "rejected"}
        assert r.status_code in mapped, (r.status_code, r.get_data(as_text=True))
        return "failed", mapped[r.status_code]

    def readlog(self, lines):
        body = ("\n".join(lines) + "\n").encode("utf-8")
        r = self.c.post("/sync/readlog", data=body, headers=_headers(**{"X-Content-SHA256": sha(body)}))
        assert r.status_code == 200, r.get_data(as_text=True)

    def pdf(self, key, data):
        r = attach(self.c, key, data)
        assert r.status_code in (200, 422), r.get_data(as_text=True)
        return "done" if r.status_code == 200 else "failed"


@pytest.fixture(params=[CableWay, ApiWay], ids=["cable", "api"])
def way(request, env, tmp_path):
    return request.param(tmp_path)


def save(path, content, bases=None, at=None, **extra):
    raw = {"type": "save", "path": path, "content": content, "replace": True} | extra
    if bases:
        raw["bases"] = list(bases)
        raw["base"] = bases[0]
    if at:
        raw["edited_at"] = at
    return raw


# ---------------------------------------------------------------- 对照：数据线和接口一样

def test_对照_第二次修改带bases_两次都收(way, env, tmp_path):
    e1 = CLIP.replace("第一段。", "第一段 ==一==。")
    e2 = e1.replace("==一==", "==一== ==二==")
    assert way.run(save(REL, e1, [sha(CLIP)], T0)) == ("done", None)
    assert way.run(save(REL, e2, [sha(CLIP), sha(e1)], T0 + 1000)) == ("done", None)
    assert (env / REL).read_text(encoding="utf-8") == e2
    n1 = NOTE.replace("正文", "正文 ==一==")
    assert way.run(save(NOTE_REL, n1, [sha(NOTE)], T0)) == ("done", None)
    assert (env / NOTE_REL).read_text(encoding="utf-8") == n1
    assert _conflicts(tmp_path) == []


def test_对照_手机钟慢但在现在这版上改_照收(way, env, tmp_path):
    a = CLIP.replace("第一段。", "第一段 ==A==。")
    way.run(save(REL, a, [sha(CLIP)], T0 + 3_600_000))
    b = a.replace("==A==", "==A== ==B==")
    assert way.run(save(REL, b, [sha(a)], T0)) == ("done", None)
    assert (env / REL).read_text(encoding="utf-8") == b


def test_对照_两边都改过_冲突副本_电脑上的不动(way, env, tmp_path):
    mac = CLIP.replace("第一段。", "第一段（电脑上改的）。")
    (env / REL).write_text(mac, encoding="utf-8")
    phone = CLIP.replace("第一段。", "第一段 ==手机==。")
    assert way.run(save(REL, phone, [sha(CLIP)], T0)) == ("failed", "conflict")
    assert (env / REL).read_text(encoding="utf-8") == mac
    kept = _conflicts(tmp_path)
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == phone


def test_对照_晚到的祖先_算做过(way, env, tmp_path):
    e1 = CLIP.replace("第一段。", "第一段 ==一==。")
    e2 = e1.replace("==一==", "==一== ==二==")
    way.run(save(REL, e2, [sha(CLIP), sha(e1)], T0 + 1000))
    assert way.run(save(REL, e1, [sha(CLIP)], T0)) == ("done", None)
    assert (env / REL).read_text(encoding="utf-8") == e2
    assert _conflicts(tmp_path) == []


def test_对照_先改后删_再来带base的修改算gone(way, env, tmp_path):
    e1 = CLIP.replace("第一段。", "第一段 ==一==。")
    assert way.run(save(REL, e1, [sha(CLIP)], T0)) == ("done", None)
    assert way.run({"type": "delete", "path": REL, "edited_at": T0 + 10}) == ("done", None)
    assert not (env / REL).exists()
    assert (tmp_path / "trash" / "20261103_T.md").read_text(encoding="utf-8") == e1
    assert way.run(save(REL, e1.replace("==一==", "==旧=="), [sha(CLIP)], T0 + 99)) == ("failed", "gone")
    assert not (env / REL).exists()


def test_对照_三种失败(way, env, tmp_path):
    (env / NOTE_REL).write_text(NOTE + "电脑上又改了\n", encoding="utf-8")
    assert way.run(save(NOTE_REL, NOTE + "手机\n", [sha(NOTE)], T0)) == ("failed", "conflict")
    assert way.run(save("Spark/节目/transcripts/没有.md", "x", [sha("x")], T0 + 1)) == ("failed", "gone")
    assert way.run(save(REL, "x" * (remote_tasks.MAX_SAVE_CHARS + 1))) == ("failed", "rejected")


def test_对照_新剪藏_删掉_一字不差的不建回来_重新剪的照建(way, env, tmp_path):
    rel = "Spark/剪藏/20261120_新.md"
    assert way.run(save(rel, CLIP)) == ("done", None)
    assert (env / rel).exists()
    assert way.run({"type": "delete", "path": rel, "edited_at": T0}) == ("done", None)
    assert way.run(save(rel, CLIP, at=T0 + 1000)) == ("done", None)
    assert not (env / rel).exists(), "跟删掉的那份一字不差：是删之前交的旧任务，不建回来"
    again = CLIP.replace("clipped: 2026-11-05", "clipped: 2026-11-06")
    assert way.run(save(rel, again, at=T0 + 2000)) == ("done", None)
    assert (env / rel).exists()


def test_对照_放回原处_墓碑清掉_照建(way, env, tmp_path):
    assert way.run({"type": "delete", "path": REL, "edited_at": T0, "shas": [sha(CLIP)]}) == ("done", None)
    assert way.run(save(REL, CLIP, at=T0 + 5, restore=True)) == ("done", None)
    assert (env / REL).read_text(encoding="utf-8") == CLIP


def test_对照_撤掉划线改回原样也写(way, env, tmp_path):
    e1 = CLIP.replace("第一段。", "第一段 ==一==。")
    way.run(save(REL, e1, [sha(CLIP)], T0))
    assert way.run(save(REL, CLIP, [sha(CLIP), sha(e1)], T0 + 1)) == ("done", None)
    assert (env / REL).read_text(encoding="utf-8") == CLIP


def test_对照_复盘_存进去_再删进废纸篓(way, env, tmp_path):
    assert way.run({"type": "save", "path": REVIEW_REL, "content": "# 阅读复盘\n"}) == ("done", None)
    assert (env / REVIEW_REL).read_text(encoding="utf-8") == "# 阅读复盘\n"
    assert way.run({"type": "delete", "path": REVIEW_REL}) == ("done", None)
    assert not (env / REVIEW_REL).exists()
    assert (tmp_path / "trash" / "复盘_阅读_手机.md").read_text(encoding="utf-8") == "# 阅读复盘\n"


def test_对照_随手记同名的另一篇_taken_存冲突副本(way, env, tmp_path):
    _write(str(env / JOT_REL), "# 电脑上的一条\n")
    assert way.run({"type": "save", "path": JOT_REL, "content": "# 手机上的一条\n", "new": True}) == ("failed", "taken")
    assert (env / JOT_REL).read_text(encoding="utf-8") == "# 电脑上的一条\n"
    kept = _conflicts(tmp_path)
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "# 手机上的一条\n"


def test_对照_随手记新建(way, env, tmp_path):
    assert way.run({"type": "save", "path": JOT_REL, "content": "# 新的一条\n", "new": True}) == ("done", None)
    assert (env / JOT_REL).read_text(encoding="utf-8") == "# 新的一条\n"


def test_对照_路径不合规的save被拒(way, env, tmp_path):
    assert way.run({"type": "save", "path": "我的日记.md", "content": "x"}) == ("failed", "rejected")
    assert (env / "我的日记.md").read_text(encoding="utf-8") == "私人"


def test_对照_阅读记录按id去重合并(way, env):
    lines = [json.dumps({"id": "r1", "at": 1795000000, "source": "phone", "path": REL, "kind": "article"}),
             "坏行", json.dumps({"id": "r2", "at": 1795000100, "source": "phone", "show": "Spark/节目"})]
    way.readlog(lines)
    way.readlog(lines[:1])
    got = readlog.load()
    assert sorted(r["id"] for r in got) == ["r1", "r2"]
    assert all(r["source"] == "phone" for r in got)


def _pdf(body=b"paper"):
    data = b"%PDF-1.7\n" + body
    return data, f"Spark/论文/attachments/{hashlib.sha256(data).hexdigest()[:16]}.pdf"


def test_对照_论文PDF_收下_同名不覆盖_内容不对拒收(way, env):
    data, key = _pdf()
    assert way.pdf(key, data) == "done"
    assert (env / key).read_bytes() == data
    assert way.pdf(key, data) == "done"                     # 已有：算收下，不重写
    other, _ = _pdf(b"other")
    other_key = key.replace(key[-8:-4], "0000")
    assert way.pdf(other_key, other) == "failed"             # 内容跟文件名对不上
    assert not (env / other_key).exists()
    fake = b"not a pdf"
    fake_key = f"Spark/论文/attachments/{hashlib.sha256(fake).hexdigest()[:16]}.pdf"
    assert way.pdf(fake_key, fake) == "failed"
    assert not (env / fake_key).exists()


# ---------------------------------------------------------------- 文件树、下载

def test_文件树跟数据线清单一样_带墓碑(client, env, tmp_path):
    remote_tasks.delete_file({"type": "delete", "path": REL})
    r = client.get("/sync/tree")
    assert r.status_code == 200
    body = r.get_json()
    files = {f["path"]: [f["sha"], f["size"]] for f in body["files"]}
    staged = cs.stage(str(env), str(tmp_path / "staging"), {})
    assert files == staged
    assert ".manifest.json" in " ".join(files) and "Spark/节目/.cache/a.json" not in files
    assert "我的日记.md" not in files and "Spark/节目/logs/t.log" not in files
    assert body["deleted"] == cs.deleted_versions(str(env), staged) and REL in body["deleted"]
    assert all(isinstance(f["mtime_ms"], int) for f in body["files"])


def test_文件树_改了文件指纹跟着变(client, env):
    before = {f["path"]: f["sha"] for f in client.get("/sync/tree").get_json()["files"]}
    (env / "output" / "报告.md").write_text("报告2", encoding="utf-8")
    after = {f["path"]: f["sha"] for f in client.get("/sync/tree").get_json()["files"]}
    assert before["output/报告.md"] != after["output/报告.md"] == cs.blob_sha(str(env / "output" / "报告.md"))


def test_下载一个文件_ETag是SHA256_带blob_sha(client, env):
    r = client.get("/sync/file", query_string={"path": NOTE_REL})
    assert r.status_code == 200 and r.data == NOTE.encode("utf-8")
    assert r.headers["ETag"] == f'"{sha(NOTE)}"'
    assert r.headers[sync_api.BLOB_HEADER] == cs.blob_sha(str(env / NOTE_REL))
    assert r.headers["Content-Type"] == "application/octet-stream"


def test_下载_点开头的文件名能下_不在同步范围的404(client, env):
    assert client.get("/sync/file", query_string={"path": "Spark/节目/.manifest.json"}).data == b"{}"
    for rel in ("我的日记.md", "Spark/节目/logs/t.log", "Spark/节目/logs/说明.md", "Spark/.DS_Store", "Spark/没有.md"):
        r = client.get("/sync/file", query_string={"path": rel})
        assert (r.status_code, _err(r)) == (404, "file_not_found"), rel
    for rel in ("Spark/节目/.cache/a.json", "Spark/.organization-backups/旧.md", ".obsidian/app.json"):
        assert _err(client.get("/sync/file", query_string={"path": rel})) == "bad_path", rel


def test_下载_库内符号链接指到同步范围外_404(client, env):
    os.symlink(env / "我的日记.md", env / "Spark" / "日记链接.md")
    r = client.get("/sync/file", query_string={"path": "Spark/日记链接.md"})
    assert (r.status_code, _err(r)) == (404, "file_not_found")
    r = client.post("/sync/files", json={"paths": ["Spark/日记链接.md"]}, headers=_headers())
    assert json.loads(r.data)["files"] == [{"path": "Spark/日记链接.md", "error": "not_found"}]


def test_逐级打开_中间一级是符号链接就不开(env, tmp_path):
    os.symlink(env / "Spark" / "节目", env / "Spark" / "链过去")
    with pytest.raises(sync_api.ApiError) as e:
        sync_api._open_in_vault(str(env), str(env / "Spark" / "链过去" / "transcripts" / "20261103_一.md"))
    assert e.value.status == 404
    fd, _st = sync_api._open_in_vault(str(env), str(env / NOTE_REL))
    os.close(fd)


def test_批量下载_base64_指纹_没有的标出来(client, env):
    r = client.post("/sync/files", json={"paths": [NOTE_REL, "Spark/没有.md", REL, NOTE_REL]}, headers=_headers())
    assert r.status_code == 200
    files = json.loads(r.data)["files"]
    assert [f["path"] for f in files] == [NOTE_REL, "Spark/没有.md", REL]
    assert base64.b64decode(files[0]["data"]) == NOTE.encode("utf-8")
    assert files[0]["sha"] == cs.blob_sha(str(env / NOTE_REL)) and files[0]["sha256"] == sha(NOTE)
    assert files[1] == {"path": "Spark/没有.md", "error": "not_found"}
    assert base64.b64decode(files[2]["data"]) == CLIP.encode("utf-8")


def test_批量下载_大文件分块编码接起来不错(client, env):
    big = os.urandom(sync_api.B64_CHUNK * 2 + 7)
    _write(str(env / "Spark" / "大.bin"), big)
    files = json.loads(client.post("/sync/files", json={"paths": ["Spark/大.bin"]}, headers=_headers()).data)["files"]
    assert base64.b64decode(files[0]["data"]) == big and files[0]["sha256"] == sha(big)


def test_批量下载_上限(client, env, monkeypatch):
    r = client.post("/sync/files", json={"paths": ["output/报告.md"] * 2 + [f"x{i}" for i in range(500)]},
                    headers=_headers())
    assert (r.status_code, _err(r)) == (400, "bad_request")
    monkeypatch.setattr(sync_api, "MAX_BATCH_BYTES", 10)
    r = client.post("/sync/files", json={"paths": [NOTE_REL]}, headers=_headers())
    assert (r.status_code, _err(r)) == (413, "payload_too_large")


# ---------------------------------------------------------------- 推送：冲突、哈希、上限

def test_推送_成功带回applied_sha_和数据线结果一样(client, env):
    e1 = CLIP.replace("第一段。", "第一段 ==一==。")
    r = put(client, REL, e1, [sha(CLIP)], edit={"replace": True, "edited_at": T0})
    assert r.status_code == 200
    body = r.get_json()
    assert body["applied_sha"] == cs.blob_sha(str(env / REL)) and body["path"] == REL and body["result"]


def test_并发编辑_一个收下_另一个存冲突副本(client, env, tmp_path):
    """两台手机都从同一版（CLIP）改，同时推送：先拿到锁的收下，后到的电脑上已经变了，存冲突副本、回 409。"""
    a = CLIP.replace("第一段。", "第一段 ==A==。")
    b = CLIP.replace("第一段。", "第一段 ==B==。")
    gate = threading.Barrier(2)
    out = {}

    def go(name, content):
        c = Client(client.application)
        gate.wait()
        out[name] = put(c, REL, content, [sha(CLIP)], edit={"replace": True})

    ts = [threading.Thread(target=go, args=x) for x in (("a", a), ("b", b))]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    codes = sorted(r.status_code for r in out.values())
    assert codes == [200, 409]
    win = next(k for k, r in out.items() if r.status_code == 200)
    lose = next(k for k, r in out.items() if r.status_code == 409)
    assert (env / REL).read_text(encoding="utf-8") == {"a": a, "b": b}[win]
    kept = _conflicts(tmp_path)
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == {"a": a, "b": b}[lose]
    body = out[lose].get_json()
    assert body["error"]["code"] == "conflict" and body["path"] == REL
    assert body["conflict_copy"] == "note-conflicts/" + kept[0].name
    assert str(tmp_path) not in out[lose].get_data(as_text=True), "不带完整路径"


def test_冲突_同一个键重放_不再存第二份副本(client, env, tmp_path):
    (env / REL).write_text(CLIP + "电脑\n", encoding="utf-8")
    first = put(client, REL, CLIP + "手机\n", [sha(CLIP)], edit={"replace": True}, key="k-conflict")
    again = put(client, REL, CLIP + "手机\n", [sha(CLIP)], edit={"replace": True}, key="k-conflict")
    assert first.status_code == again.status_code == 409
    assert again.headers.get("Idempotency-Replayed") == "true" and again.data == first.data
    assert len(_conflicts(tmp_path)) == 1


def test_推送_重放只执行一次_换了If_Match回422(client, env):
    e1 = CLIP.replace("第一段。", "第一段 ==一==。")
    r1 = put(client, REL, e1, [sha(CLIP)], edit={"replace": True}, key="k1")
    r2 = put(client, REL, e1, [sha(CLIP)], edit={"replace": True}, key="k1")
    assert r1.status_code == r2.status_code == 200 and r2.headers.get("Idempotency-Replayed") == "true"
    r3 = put(client, REL, e1, [sha(e1)], edit={"replace": True}, key="k1")
    assert (r3.status_code, _err(r3)) == (422, "idempotency_key_reused")
    r4 = put(client, REL, e1, [sha(CLIP)], edit={"replace": False}, key="k1")
    assert (r4.status_code, _err(r4)) == (422, "idempotency_key_reused")


def test_推送_哈希不对什么都不写_同一个键能重传(client, env, tmp_path):
    e1 = CLIP.replace("第一段。", "第一段 ==一==。")
    r = put(client, REL, e1, [sha(CLIP)], edit={"replace": True}, key="k-h", digest="0" * 64)
    assert (r.status_code, _err(r)) == (400, "hash_mismatch")
    assert (env / REL).read_text(encoding="utf-8") == CLIP
    # 传输出错不记结果：同一个键、正确的哈希重传照常执行（不是重放上一次的 400）
    r = put(client, REL, e1, [sha(CLIP)], edit={"replace": True}, key="k-h")
    assert r.status_code == 200 and "Idempotency-Replayed" not in r.headers
    assert (env / REL).read_text(encoding="utf-8") == e1


def test_推送_请求体没传完_400_能重传(client, env):
    data = CLIP.encode("utf-8")
    h = _headers("k-short", **{"X-Content-SHA256": sha(data)})
    r = client.put("/sync/file", query_string={"path": REVIEW_REL}, input_stream=io.BytesIO(data),
                   headers=h, environ_overrides={"CONTENT_LENGTH": str(len(data) + 100)})
    assert (r.status_code, _err(r)) == (400, "incomplete_body")
    assert not (env / REVIEW_REL).exists()
    r = put(client, REVIEW_REL, CLIP, key="k-short")
    assert r.status_code == 200


def test_推送_大小上限_没带长度_没带哈希(client, env, monkeypatch):
    monkeypatch.setattr(sync_api, "MAX_NOTE_BYTES", 100)
    r = put(client, REVIEW_REL, "x" * 101)
    assert (r.status_code, _err(r)) == (413, "payload_too_large")
    assert not (env / REVIEW_REL).exists()
    r = client.put("/sync/file", query_string={"path": REVIEW_REL}, data=b"x",
                   headers=_headers(**{"X-Content-SHA256": "zz"}))
    assert (r.status_code, _err(r)) == (400, "bad_hash")
    with client.application.test_request_context("/sync/file", method="PUT") as ctx:
        ctx.request.environ.pop("CONTENT_LENGTH", None)
        with pytest.raises(sync_api.ApiError) as e:
            sync_api._declared_length(100)
    assert (e.value.status, e.value.code) == (411, "length_required")


def test_推送_不是UTF8_400(client, env):
    r = put(client, REVIEW_REL, b"\xff\xfe\x00bad")
    assert (r.status_code, _err(r)) == (400, "bad_encoding")


@pytest.mark.parametrize("value", ['abc', '*', 'W/"' + "a" * 64 + '"', '"' + "A" * 64 + '"', '""',
                                   ", ".join(f'"{i:064x}"' for i in range(33))])
def test_推送_If_Match写法不对_400(client, env, value):
    r = put(client, REL, CLIP, headers={"If-Match": value})
    assert (r.status_code, _err(r)) == (400, "bad_if_match")


@pytest.mark.parametrize("edit", ['[1]', '{"path": "x"}', '{"content": "x"}', '{"bases": []}', '{"type": "delete"}',
                                  'not json', '{"key": "中"}'])
def test_推送_X_Spark_Edit不对_400(client, env, edit):
    r = put(client, REL, CLIP, headers={"X-Spark-Edit": edit})
    assert (r.status_code, _err(r)) == (400, "bad_edit_header")


def test_推送_同步锁被占_等不到回503_能重试(client, env, monkeypatch):
    monkeypatch.setattr(sync_api, "LOCK_WAIT_SECONDS", 0.2)
    with sync_lock.hold(str(env), "cable"):
        r = put(client, REVIEW_REL, "# 甲\n", key="k-busy")
    assert (r.status_code, _err(r)) == (503, "sync_busy") and r.headers["Retry-After"]
    assert not (env / REVIEW_REL).exists()
    r = put(client, REVIEW_REL, "# 甲\n", key="k-busy")
    assert r.status_code == 200 and (env / REVIEW_REL).exists()


def test_推送_带图_放开锁以后在后台下(client, env, monkeypatch):
    got = threading.Event()
    seen = {}

    def fake_download(images, root, **kw):
        seen["held"] = sync_lock.current_owner(root)
        seen["images"] = dict(images)
        got.set()
        return 0, 0

    monkeypatch.setattr(remote_tasks.clips, "download_images", fake_download)
    rel = "Spark/剪藏/20261121_图.md"
    images = {"Spark/剪藏/attachments/0123456789abcdef.jpg": "https://e.com/a.jpg"}
    r = put(client, rel, CLIP, edit={"replace": True, "images": images})
    assert r.status_code == 200 and r.get_json()["images_pending"] == 1
    assert got.wait(5) and seen["images"] == images and seen["held"] == ""


# ---------------------------------------------------------------- 删除

def test_删除_进废纸篓_记墓碑_不直接删(client, env, tmp_path, monkeypatch):
    removed = []
    monkeypatch.setattr(os, "remove", lambda p, *a, **k: removed.append(p))
    monkeypatch.setattr(os, "unlink", lambda p, *a, **k: removed.append(p))
    r = delete(client, REL, edit={"key": "k-del-1", "shas": [sha("旧的一版")]})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert not (env / REL).exists()
    assert (tmp_path / "trash" / "20261103_T.md").read_text(encoding="utf-8") == CLIP
    assert not [p for p in removed if str(env) in str(p) and p.endswith(".md")]
    tomb = clips.deleted_shas(str(env), REL)
    assert sha(CLIP) in tomb and sha("旧的一版") in tomb
    # 已经没有了：照样算完成
    assert delete(client, REL).status_code == 200


def test_删除_带If_Match_电脑上改过就不删(client, env, tmp_path):
    (env / REL).write_text(CLIP + "电脑\n", encoding="utf-8")
    r = delete(client, REL, [sha(CLIP)])
    assert (r.status_code, _err(r)) == (409, "conflict")
    assert (env / REL).exists() and not (tmp_path / "trash").exists()
    assert "conflict_copy" not in r.get_json()
    assert delete(client, REL, [sha(CLIP + "电脑\n")]).status_code == 200
    assert not (env / REL).exists()


def test_删除_只能删复盘文章随手记(client, env):
    r = delete(client, NOTE_REL)
    assert (r.status_code, _err(r)) == (422, "rejected")
    assert (env / NOTE_REL).exists()


# ---------------------------------------------------------------- 附件：大文件流式上传

def test_大文件流式上传_哈希不对拒收_什么都不留(client, env, tmp_path, monkeypatch):
    data, key = _pdf(os.urandom(20 * 1024 * 1024))
    r = attach(client, key, data, key="k-big", digest="f" * 64)
    assert (r.status_code, _err(r)) == (400, "hash_mismatch")
    assert not (env / key).exists()
    assert not os.path.exists(env / "Spark" / "论文" / "attachments") or os.listdir(env / "Spark" / "论文" / "attachments") == []
    uploads = os.path.join(cs._spark_home(), "sync-uploads")
    assert os.listdir(uploads) == []
    # 同一个键、正确的哈希重传：收下
    r = attach(client, key, data, key="k-big")
    assert r.status_code == 200 and r.get_json()["created"] is True
    assert (env / key).read_bytes() == data
    assert os.listdir(uploads) == [] and os.listdir(env / "Spark" / "论文" / "attachments") == [key.rsplit("/", 1)[1]]


def test_上传_请求体分块读_不整份进内存(client, env, monkeypatch):
    """读请求体每次最多 CHUNK 个字节，直接写进临时文件。"""
    sizes = []
    monkeypatch.setattr(sync_api, "CHUNK", 64 * 1024)
    real = sync_api._read_body

    def spy(n, sink):
        return real(n, lambda b: (sizes.append(len(b)), sink(b)))

    monkeypatch.setattr(sync_api, "_read_body", spy)
    data, key = _pdf(os.urandom(1024 * 1024))
    assert attach(client, key, data).status_code == 200
    assert max(sizes) <= 64 * 1024 and sum(sizes) == len(data)


def test_上传_大小上限(client, env, monkeypatch):
    from core import sources
    monkeypatch.setattr(sources, "PDF_MAX_BYTES", 100)
    data, key = _pdf(b"x" * 200)
    r = attach(client, key, data)
    assert (r.status_code, _err(r)) == (413, "payload_too_large")
    assert not (env / key).exists()


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def test_上传图片_只新建_扩展名对内容(client, env):
    key = "Spark/剪藏/attachments/0123456789abcdef.png"
    r = attach(client, key, PNG)
    assert r.status_code == 200 and r.get_json()["created"] is True and (env / key).read_bytes() == PNG
    r = attach(client, key, PNG + b"other")
    assert r.status_code == 200 and r.get_json()["created"] is False and (env / key).read_bytes() == PNG
    jpg_key = "Spark/剪藏/attachments/0123456789abcdee.jpg"
    r = attach(client, jpg_key, PNG)
    assert (r.status_code, _err(r)) == (422, "rejected") and not (env / jpg_key).exists()


@pytest.mark.parametrize("rel", ["Spark/剪藏/a.pdf", "Spark/剪藏/attachments/x.png", "output/x.png",
                                 "Spark/论文/attachments/ABCDEF0123456789.pdf", REL])
def test_上传_路径不是附件_400(client, env, rel):
    r = attach(client, rel, PNG)
    assert (r.status_code, _err(r)) == (400, "bad_path")


def test_上传_attachments指到库外_拒收(client, env, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (env / "Spark" / "剪藏" / "attachments").symlink_to(outside)
    r = attach(client, "Spark/剪藏/attachments/0123456789abcdef.png", PNG)
    assert (r.status_code, _err(r)) == (400, "bad_path")
    assert os.listdir(outside) == []


# ---------------------------------------------------------------- 每个接口：路径越界、令牌、幂等键、版本

def _call(c, method, path, rel, headers):
    if path == "/sync/files":
        return c.post(path, json={"paths": [rel]}, headers=headers)
    return c.open(path, method=method, query_string={"path": rel}, data=b"x",
                  headers=headers | {"X-Content-SHA256": sha(b"x")})


ENDPOINTS = [("GET", "/sync/file"), ("PUT", "/sync/file"), ("DELETE", "/sync/file"),
             ("POST", "/sync/files"), ("POST", "/sync/attachment")]


@pytest.mark.parametrize("method,path", ENDPOINTS)
@pytest.mark.parametrize("rel", ["../x.md", "/etc/passwd", "Spark/../../x", "~/x", ".obsidian/app.json",
                                 "Spark/外面/a.md", "Spark/外面", "output\\..\\x", ""])
def test_每个接口_路径越界_400(client, env, tmp_path, method, path, rel):
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)
    (outside / "a.md").write_text("秘密", encoding="utf-8")
    if not (env / "Spark" / "外面").exists():
        os.symlink(outside, env / "Spark" / "外面")
    r = _call(client, method, path, rel, _headers())
    assert (r.status_code, _err(r)) == (400, "bad_path"), (method, path, rel)
    assert (outside / "a.md").read_text(encoding="utf-8") == "秘密" and os.listdir(outside) == ["a.md"]


SYNC_PATHS = [("GET", "/api/v1/sync/tree"), ("GET", "/api/v1/sync/file"), ("PUT", "/api/v1/sync/file"),
              ("DELETE", "/api/v1/sync/file"), ("POST", "/api/v1/sync/files"), ("POST", "/api/v1/sync/attachment"),
              ("GET", "/api/v1/sync/readlog"), ("POST", "/api/v1/sync/readlog")]


@pytest.mark.parametrize("method,path", SYNC_PATHS)
def test_设备入口_没令牌401_什么都不做(env, method, path):
    credentials.device_token()
    c = Client(device.wsgi_app())
    r = c.open(path, method=method, query_string={"path": REVIEW_REL}, data=b"# x\n",
               headers=_headers(**{"X-Content-SHA256": sha("# x\n")}))
    assert (r.status_code, _err(r)) == (401, "unauthorized")
    r = c.open(path, method=method, query_string={"path": REVIEW_REL}, data=b"# x\n",
               headers=_headers(**{"X-Content-SHA256": sha("# x\n"), "Authorization": "Bearer nope"}))
    assert r.status_code == 401
    assert not (env / REVIEW_REL).exists()


def test_设备入口_带令牌能推送能下载(env):
    tok = credentials.device_token()
    c = Client(device.wsgi_app())
    auth = {"Authorization": f"Bearer {tok}"}
    r = c.put("/api/v1/sync/file", query_string={"path": REVIEW_REL}, data="# x\n".encode(),
              headers=_headers(**{"X-Content-SHA256": sha("# x\n")}) | auth)
    assert r.status_code == 200, r.get_data(as_text=True)
    r = c.get("/api/v1/sync/file", query_string={"path": REVIEW_REL}, headers=auth)
    assert r.data == "# x\n".encode()


def test_本机入口_挂在api_v1下(env):
    import spark
    r = Client(spark.application).get("/api/v1/sync/tree")
    assert r.status_code == 200 and any(f["path"] == NOTE_REL for f in r.get_json()["files"])


@pytest.mark.parametrize("method,path", [("PUT", "/sync/file"), ("DELETE", "/sync/file"),
                                         ("POST", "/sync/attachment"), ("POST", "/sync/readlog")])
def test_写接口_要幂等键和版本(client, env, method, path):
    h = {"X-Content-SHA256": sha(b"x")}
    r = client.open(path, method=method, query_string={"path": REVIEW_REL}, data=b"x", headers=h | V)
    assert (r.status_code, _err(r)) == (400, "idempotency_key_required")
    r = client.open(path, method=method, query_string={"path": REVIEW_REL}, data=b"x",
                    headers=h | {"Idempotency-Key": "k"})
    assert (r.status_code, _err(r)) == (409, "client_too_old")


def test_读阅读记录(client, env):
    assert client.get("/sync/readlog").data == b""
    readlog.merge([{"id": "d1", "at": 1795000000, "path": REL}])
    lines = client.get("/sync/readlog").data.decode("utf-8").splitlines()
    assert [json.loads(x)["id"] for x in lines] == ["d1"]


# ---------------------------------------------------------------- 「笔记库变了」

def test_通知_按实际写了什么发_来源api_sync(client, env, tmp_path):
    with vault_events.record() as rec:
        put(client, REVIEW_REL, "# 甲\n")
    assert rec == [("api_sync", "new")]
    with vault_events.record() as rec:
        put(client, NOTE_REL, NOTE + "改\n", [sha(NOTE)], edit={"replace": True})
    assert rec == [("api_sync", "edit")]
    with vault_events.record() as rec:   # 已经是这一版：没写，不发
        put(client, NOTE_REL, NOTE + "改\n", [sha(NOTE)], edit={"replace": True})
    assert rec == []
    with vault_events.record() as rec:   # 冲突：只存了副本，笔记库没动，不发
        assert put(client, NOTE_REL, NOTE + "手机\n", [sha(NOTE)], edit={"replace": True}).status_code == 409
    assert rec == []
    with vault_events.record() as rec:
        delete(client, REVIEW_REL)
    assert rec == [("api_sync", "remove")]
    data, key = _pdf()
    with vault_events.record() as rec:
        attach(client, key, data)
    assert rec == [("api_sync", "edit")]
    with vault_events.record() as rec:
        attach(client, key, data)
    assert rec == []


# ---------------------------------------------------------------- 沙箱：读接口放行点开头的文件名

def test_沙箱_dot_file只放行最后一段(env):
    from core.api_v1 import sandbox
    assert sandbox.resolve(str(env), "Spark/节目/.manifest.json", dot_file=True).endswith(".manifest.json")
    for rel in ("Spark/节目/.manifest.json", "Spark/.cache/a.json"):
        with pytest.raises(sync_api.ApiError):
            sandbox.resolve(str(env), rel)
    for rel in ("Spark/.cache/a.json", "Spark/..", "Spark/.", "..", ".obsidian/x", "Spark/../x"):
        with pytest.raises(sync_api.ApiError):
            sandbox.resolve(str(env), rel, dot_file=True)


# ---------------------------------------------------------------- 真的 TLS 服务：流式上传、下载走通

@pytest.mark.skipif(shutil.which("openssl") is None, reason="没有 openssl 命令")
def test_TLS服务_流式上传PDF_再下载(env):
    import http.client
    import ssl
    from urllib.parse import quote
    tok = credentials.device_token()
    srv = device.make_server("127.0.0.1", 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE   # 手机按指纹认证书；这里只验传输
    try:
        data, key = _pdf(os.urandom(5 * 1024 * 1024))
        conn = http.client.HTTPSConnection("127.0.0.1", srv.server_address[1], context=ctx, timeout=30)
        conn.putrequest("POST", "/api/v1/sync/attachment?path=" + quote(key))
        headers = _headers(**{"X-Content-SHA256": sha(data)}) | {"Authorization": f"Bearer {tok}",
                                                                 "Content-Length": str(len(data))}
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        for i in range(0, len(data), 256 * 1024):   # 一块一块发
            conn.send(data[i:i + 256 * 1024])
        resp = conn.getresponse()
        assert resp.status == 200, resp.read()
        conn.close()
        assert (env / key).read_bytes() == data
        conn = http.client.HTTPSConnection("127.0.0.1", srv.server_address[1], context=ctx, timeout=30)
        conn.request("GET", "/api/v1/sync/file?path=" + quote(key), headers={"Authorization": f"Bearer {tok}"})
        resp = conn.getresponse()
        assert resp.status == 200 and resp.getheader("ETag") == f'"{sha(data)}"' and resp.read() == data
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(5)


# ---------------------------------------------------------------- 复审：换大小写、NFC/NFD 读不到同步范围外的文件

def _case_insensitive_fs(folder) -> bool:
    probe = os.path.join(folder, "Probe-Case.txt")
    _write(probe, "x")
    try:
        return os.path.exists(os.path.join(folder, "PROBE-CASE.TXT"))
    finally:
        os.remove(probe)


@pytest.fixture
def cased(env):
    if not _case_insensitive_fs(str(env)):
        pytest.skip("文件系统分大小写：这一组只在 APFS 这类不分大小写的盘上有意义")
    _write(str(env / "Spark" / "剪藏" / ".edits.json"), '{"秘密": 1}')
    _write(str(env / "Spark" / "x.tmp"), "临时")
    _write(str(env / "Spark" / "x.partial"), "没传完")
    return env


CASE_VARIANTS = ["Spark/剪藏/.EDITS.JSON", "Spark/剪藏/.Edits.Json", "Spark/节目/LOGS/说明.md", "Spark/节目/Logs/说明.md",
                 "Spark/节目/logs/T.LOG", "Spark/节目/LOGS/t.log", "Spark/.DS_STORE", "Spark/.ds_store", "Spark/X.TMP",
                 "Spark/x.PARTIAL"]


@pytest.mark.parametrize("rel", CASE_VARIANTS)
def test_换大小写_单个下载404(client, cased, rel):
    assert os.path.exists(cased / rel), "盘不分大小写：这个写法指到的是同步范围外的那个文件"
    r = client.get("/sync/file", query_string={"path": rel})
    assert (r.status_code, _err(r)) == (404, "file_not_found"), rel


def test_换大小写_批量下载都标not_found(client, cased):
    r = client.post("/sync/files", json={"paths": CASE_VARIANTS}, headers=_headers())
    files = json.loads(r.data)["files"]
    assert files == [{"path": p, "error": "not_found"} for p in CASE_VARIANTS]


def test_磁盘上就是大写的跳过名_文件树和数据线都不带_也下不了(client, cased, tmp_path):
    _write(str(cased / "Spark" / "大写.LOG"), "日志")
    _write(str(cased / "Spark" / "Logs" / "里面.md"), "日志目录")
    _write(str(cased / "Spark" / "剪藏" / "备份.Tmp"), "临时")
    paths = {f["path"] for f in client.get("/sync/tree").get_json()["files"]}
    staged = cs.stage(str(cased), str(tmp_path / "staging"), {})
    for rel in ("Spark/大写.LOG", "Spark/Logs/里面.md", "Spark/剪藏/备份.Tmp", "Spark/剪藏/.edits.json", "Spark/x.tmp"):
        assert rel not in paths and rel not in staged, rel
        r = client.get("/sync/file", query_string={"path": rel})
        assert (r.status_code, _err(r)) == (404, "file_not_found"), rel
    # 正常的文件数据线照旧带
    assert paths == set(staged) and NOTE_REL in staged and "output/报告.md" in staged
    assert "Spark/节目/.manifest.json" in staged


def test_写法跟磁盘上不一样_下载404_一样的照常(client, cased):
    import unicodedata
    nfc = unicodedata.normalize("NFC", "Spark/剪藏/Café.md")
    _write(str(cased / nfc), "咖啡")
    nfd_disk = unicodedata.normalize("NFD", "Spark/Résumé.md")
    _write(os.path.join(str(cased), *nfd_disk.split("/")), "简历")
    assert client.get("/sync/file", query_string={"path": nfc}).data == "咖啡".encode()
    assert client.get("/sync/file", query_string={"path": nfd_disk}).data == "简历".encode()
    tree = {f["path"] for f in client.get("/sync/tree").get_json()["files"]}
    assert nfc in tree and nfd_disk in tree, "文件树给磁盘上的写法"
    bad = ["Spark/剪藏/CAFÉ.md", "Spark/剪藏/café.md", unicodedata.normalize("NFD", nfc), "spark/剪藏/Café.md",
           "SPARK/剪藏/Café.md", unicodedata.normalize("NFC", nfd_disk), "Spark/résumé.md", "OUTPUT/报告.md"]
    for rel in bad:
        assert os.path.exists(os.path.join(str(cased), *rel.split("/"))), rel
        r = client.get("/sync/file", query_string={"path": rel})
        assert (r.status_code, _err(r)) == (404, "file_not_found"), rel
    files = json.loads(client.post("/sync/files", json={"paths": bad + [nfc]}, headers=_headers()).data)["files"]
    assert [f.get("error") for f in files] == ["not_found"] * len(bad) + [None]


def test_is_synced_path不分大小写():
    for rel in CASE_VARIANTS + ["SPARK/a/.edits.json", "Spark/a/.EDITS.json", "Spark/大写.LOG"]:
        assert not cs.is_synced_path(rel), rel
    assert cs.is_synced_path("Spark/a/说明.md") and cs.is_synced_path("Spark/节目/.manifest.json")


# ---------------------------------------------------------------- 复审：读请求体之前看上限

class _SpyStream(io.BytesIO):
    """记下读过几次；位置查询（tell、seek）不算读。"""

    def __init__(self, data=b"{}"):
        super().__init__(data)
        self.reads = []

    def read(self, *a):
        self.reads.append(("read", a))
        return super().read(*a)

    def readline(self, *a):
        self.reads.append(("readline", a))
        return super().readline(*a)

    def readinto(self, b):
        self.reads.append(("readinto",))
        return super().readinto(b)


@pytest.mark.parametrize("length", [10 ** 9, api_app.SMALL_BODY_MAX + 1])
def test_小请求体的POST_长度太大_413_不读请求体(client, env, length):
    spy = _SpyStream()
    r = client.post("/sync/files", input_stream=spy, headers=_headers(**{"Content-Type": "application/json"}),
                    environ_overrides={"CONTENT_LENGTH": str(length)})
    assert (r.status_code, _err(r)) == (413, "payload_too_large")
    assert spy.reads == []


@pytest.mark.parametrize("path,rel", [("/sync/file", REVIEW_REL), ("/sync/attachment", _pdf()[1]),
                                      ("/sync/readlog", None)])
def test_上传类_长度太大_413_不读请求体(client, env, path, rel):
    spy = _SpyStream()
    method = "PUT" if path == "/sync/file" else "POST"
    r = client.open(path, method=method, query_string={"path": rel} if rel else None, input_stream=spy,
                    headers=_headers(**{"X-Content-SHA256": "a" * 64}),
                    environ_overrides={"CONTENT_LENGTH": str(10 ** 9)})
    assert (r.status_code, _err(r)) == (413, "payload_too_large")
    assert spy.reads == []


def test_整个应用的请求体上限_容得下最大的合法请求体(env):
    from core import sources
    app = api_app.create_app(api_app.LOCAL)
    assert app.config["MAX_CONTENT_LENGTH"] == api_app.MAX_CONTENT_LENGTH > sources.PDF_MAX_BYTES
    assert api_app.MAX_CONTENT_LENGTH > max(sync_api.MAX_NOTE_BYTES, sync_api.MAX_READLOG_BYTES, clips.MAX_IMAGE_BYTES)


# ---------------------------------------------------------------- 复审：下图线程数固定，队列满了丢掉、记来源表

def test_下图_固定线程_队列满了丢掉记来源表(client, env, monkeypatch, caplog):
    monkeypatch.setattr(sync_api, "IMAGE_WORKERS", 1)
    monkeypatch.setattr(sync_api, "IMAGE_QUEUE_MAX", 1)
    monkeypatch.setattr(sync_api, "_IMAGES", {"queue": None, "threads": [], "lock": threading.Lock()})
    started, release = threading.Event(), threading.Event()
    downloaded, recorded = [], []

    def fake_download(images, root, **kw):
        started.set()
        release.wait(10)
        downloaded.append(sorted(images))
        return 0, 0

    real_record = clips.record_image_sources
    monkeypatch.setattr(remote_tasks.clips, "download_images", fake_download)
    monkeypatch.setattr(remote_tasks.clips, "record_image_sources",
                        lambda root, images: (recorded.append(sorted(images)), real_record(root, images)))

    def push(i):
        rel = f"Spark/剪藏/2026112{i}_图{i}.md"
        images = {f"Spark/剪藏/attachments/{i:016x}.jpg": f"https://e.com/{i}.jpg"}
        r = put(client, rel, CLIP.replace("# T", f"# T{i}"), edit={"replace": True, "images": images})
        assert r.status_code == 200, r.get_data(as_text=True)
        return r.get_json()["images_pending"], sorted(images)

    try:
        assert push(1)[0] == 1
        assert started.wait(5)               # 第一篇正在下（唯一的线程被占住）
        assert push(2)[0] == 1               # 第二篇排队
        with caplog.at_level("WARNING"):
            pending3, keys3 = push(3)        # 第三篇：队列满了
        assert pending3 == 0 and "下图队列满了" in caplog.text
        assert keys3 in recorded, "丢掉的那篇原地址记进了来源表"
        assert len(sync_api._IMAGES["threads"]) == 1
    finally:
        release.set()
    sync_api._IMAGES["queue"].join()
    assert keys3 not in downloaded and len(downloaded) == 2
    assert len(sync_api._IMAGES["threads"]) == 1


# ---------------------------------------------------------------- 复审：冲突副本、阅读记录的总量上限

def test_冲突副本超过总量_507_不存_不删旧的_数据线不受影响(client, env, tmp_path, monkeypatch):
    old = tmp_path / "conflicts" / "旧副本.md"
    _write(str(old), "旧" * 10)
    monkeypatch.setattr(sync_api, "NOTE_CONFLICTS_MAX_BYTES", 40)
    (env / NOTE_REL).write_text(NOTE + "电脑\n", encoding="utf-8")
    r = put(client, NOTE_REL, NOTE + "手机\n", [sha(NOTE)], edit={"replace": True}, key="k-full")
    assert (r.status_code, _err(r)) == (507, "conflicts_full")
    assert _conflicts(tmp_path) == [old] and (env / NOTE_REL).read_text(encoding="utf-8") == NOTE + "电脑\n"
    # 不记幂等结果：清出地方以后同一个键重交，照常存副本、回 409
    monkeypatch.setattr(sync_api, "NOTE_CONFLICTS_MAX_BYTES", 10 ** 6)
    r = put(client, NOTE_REL, NOTE + "手机\n", [sha(NOTE)], edit={"replace": True}, key="k-full")
    assert r.status_code == 409 and len(_conflicts(tmp_path)) == 2
    # 数据线（不在接口的请求里）不设上限
    from core import sync_apply
    monkeypatch.setattr(sync_api, "NOTE_CONFLICTS_MAX_BYTES", 40)
    assert sync_apply.CONFLICTS_CAP.get() is None
    with pytest.raises(remote_tasks.TaskError) as e:
        remote_tasks.save_file(remote_tasks.parse_task(
            {"type": "save", "path": NOTE_REL, "content": NOTE + "手机2\n", "replace": True, "base": sha(NOTE)}))
    assert e.value.kind == "conflict" and len(_conflicts(tmp_path)) == 3


def test_阅读记录超过总量_507_不收_不动已有的(client, env, monkeypatch):
    readlog.merge([{"id": "d1", "at": 1795000000, "path": REL}])
    with open(readlog.log_path(), "rb") as f:
        before = f.read()
    monkeypatch.setattr(sync_api, "READLOG_TOTAL_MAX", len(before) + 10)
    body = (json.dumps({"id": "r9", "at": 1795000000, "source": "phone", "path": REL}) + "\n").encode()
    r = client.post("/sync/readlog", data=body, headers=_headers(**{"X-Content-SHA256": sha(body)}))
    assert (r.status_code, _err(r)) == (507, "readlog_full")
    with open(readlog.log_path(), "rb") as f:
        assert f.read() == before

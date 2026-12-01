"""笔记库分层第 2 批（docs/笔记库分层方案.md §3.3、§7）：别名表 core/vault_moves 和写入路径。

- 别名表本身：前缀最长匹配、文件夹本身、进了废纸篓的、迁移改写过的文件（rewritten）、坏表当空表；
- 三条同步路（数据线发件箱、/api/v1/sync、GitHub Issue 队列）各跑一遍：旧路径换新路径、废纸篓回 gone、
  带改写前指纹的修改照收；没有别名表时行为跟原来一样；
- /sync/tree 带 moves、阅读记录读的时候换路径、数据线 staging 删空文件夹；
- 写入路径两种布局（老布局平铺、新布局 会议/ 播客/ 信息/）：一期节目、信息文章、临时链接新建节目、meeting_run 新节目名。

笔记库、SPARK_HOME、废纸篓都在临时目录里。不联网、不调模型。
"""

import hashlib
import json
import os
import shutil
import uuid

import pytest
from werkzeug.test import Client

import spark  # noqa: F401  导入时 apps/summit2md 把实现登记进来（存一期节目、存一篇信息文章）
from core import cable_sync as cs
from core import layout, readlog, remote_tasks as rt, subscriptions_store, sync_apply, vault_moves
from core.api_v1 import app as api_app
from tests.test_remote_tasks import FakeGitHub, FakeServices, _body, _queue

V = {api_app.CLIENT_VERSION_HEADER: str(api_app.MIN_CLIENT_VERSION)}
T0 = 1_795_000_000_000

OLD_HEADER = '---\n节目: "[[a16z - Videos]]"\n---\n\n# 一\n\n## 文字记录\n\n正文\n'
NEW_HEADER = OLD_HEADER.replace("a16z - Videos", "a16z Podcast")
PLAIN = "# 二\n\n## 文字记录\n\n没改过的正文\n"
REWRITTEN_NEW = "Spark/播客/a16z Podcast/transcripts/20261103_一.md"
REWRITTEN_OLD = "Spark/a16z - Videos/transcripts/20261103_一.md"
PLAIN_NEW = "Spark/播客/Dwarkesh/transcripts/20261104_二.md"
PLAIN_OLD = "Spark/Dwarkesh/transcripts/20261104_二.md"
TRASHED = "Spark/a16z/notes/20261101_文章.md"


def sha(t) -> str:
    return hashlib.sha256(t.encode("utf-8") if isinstance(t, str) else t).hexdigest()


def _write(path, data):
    os.makedirs(os.path.dirname(str(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data.encode("utf-8") if isinstance(data, str) else data)


def _table(**over):
    t = {"version": 1, "moved_at": "2026-12-05T10:00:00+00:00",
         "prefixes": {"Spark/信息跟进/": "Spark/信息/", "Spark/a16z - Videos/": "Spark/播客/a16z Podcast/",
                      "Spark/Dwarkesh/": "Spark/播客/Dwarkesh/",
                      "Spark/YC Starup School 2026/": "Spark/会议/YC Startup School 2026/"},
         "trashed": ["Spark/a16z/"],
         "rewritten": {REWRITTEN_NEW: {"before": [sha(OLD_HEADER)], "after": sha(NEW_HEADER)}}}
    t.update(over)
    return t


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    monkeypatch.setenv("SPARK_HOME", str(h))
    return h


def _put_table(home, table):
    _write(home / "state" / vault_moves.MOVES_NAME, json.dumps(table, ensure_ascii=False))


@pytest.fixture
def moved(tmp_path, home, monkeypatch):
    """迁移以后的新布局笔记库 + 别名表。"""
    v = tmp_path / "vault"
    _write(v / REWRITTEN_NEW, NEW_HEADER)
    _write(v / "Spark/播客/a16z Podcast/.manifest.json", json.dumps({"content_type": "series", "entries": {}}))
    _write(v / PLAIN_NEW, PLAIN)
    _write(v / "Spark/播客/Dwarkesh/.manifest.json", json.dumps({"content_type": "series", "source_url": "https://feed",
                                                               "entries": {}}))
    _write(v / "Spark/会议/YC Startup School 2026/.manifest.json", json.dumps({"content_type": "summit", "entries": {}}))
    os.makedirs(v / "Spark/信息/a16z")
    monkeypatch.setenv("SPARK_VAULT", str(v))
    monkeypatch.setattr(rt, "note_conflicts_dir", lambda: str(tmp_path / "conflicts"))
    monkeypatch.setattr(rt, "trash_dir", lambda: str(tmp_path / "trash"))
    monkeypatch.setattr(rt.clips, "download_images", lambda images, root, **kw: (0, 0))
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(tmp_path / "subscriptions.json"))
    monkeypatch.setitem(cs._CALL, "fn", None)
    monkeypatch.setitem(cs._BOOK, "book", None)
    _put_table(home, _table())
    return v


class _Progress:
    """Runner 要的进度对象：只收不发。"""
    comment_id = None

    def update(self, *a, **k):
        pass


# ---------------------------------------------------------------- 别名表本身

def test_没有表_读坏的表_都当空表_路径原样(home):
    assert vault_moves.is_empty(vault_moves.load())
    assert vault_moves.resolve_moved("Spark/Dwarkesh/a.md") == "Spark/Dwarkesh/a.md"
    assert not vault_moves.trashed("Spark/a16z/x.md")
    assert vault_moves.public() is None
    _write(home / "state" / vault_moves.MOVES_NAME, "{坏的")
    assert vault_moves.is_empty(vault_moves.load())
    _put_table(home, {"prefixes": {"Spark/x/": "/etc/", "../a/": "Spark/b/", "Spark/c": "Spark/d/"},
                      "trashed": ["Spark/../"], "rewritten": {"Spark/a.md": {"before": ["zz"], "after": "1"}}})
    assert vault_moves.is_empty(vault_moves.load())   # 认不出的项全丢掉


def test_前缀最长匹配_文件夹本身_NFD_都换(home):
    _put_table(home, _table(prefixes={"Spark/信息跟进/": "Spark/信息/",
                                      "Spark/信息跟进/a16z/": "Spark/信息/a16z 订阅/",
                                      "Spark/a16z - Videos/": "Spark/播客/a16z Podcast/"}))
    r = vault_moves.resolve_moved
    assert r("Spark/信息跟进/量子位/x.md") == "Spark/信息/量子位/x.md"
    assert r("Spark/信息跟进/a16z/x.md") == "Spark/信息/a16z 订阅/x.md"          # 长的那个前缀
    assert r("Spark/a16z - Videos") == "Spark/播客/a16z Podcast"                  # 文件夹本身，不带末尾「/」
    assert r("Spark/信息跟进") == "Spark/信息"
    import unicodedata
    assert r(unicodedata.normalize("NFD", "Spark/信息跟进/量子位/x.md")) == "Spark/信息/量子位/x.md"
    assert r("Spark/信息跟进X/a.md") == "Spark/信息跟进X/a.md"                    # 不是整段，不换
    assert r("output/复盘/a.md") == "output/复盘/a.md"


def test_废纸篓_改写过的文件_绝对路径(home, tmp_path):
    _put_table(home, _table())
    assert vault_moves.trashed("Spark/a16z/notes/x.md") and vault_moves.trashed("Spark/a16z")
    assert not vault_moves.trashed("Spark/a16z Podcast/x.md")
    assert vault_moves.rewritten_from(REWRITTEN_NEW, sha(OLD_HEADER), sha(NEW_HEADER))
    assert not vault_moves.rewritten_from(REWRITTEN_NEW, sha(OLD_HEADER), sha("后来又改了"))
    assert not vault_moves.rewritten_from(REWRITTEN_OLD, sha(OLD_HEADER), sha(NEW_HEADER))
    root = str(tmp_path / "vault")
    os.makedirs(root)
    assert vault_moves.resolve_abs(os.path.join(root, "Spark", "Dwarkesh"), root) == \
        os.path.join(os.path.realpath(root), "Spark", "播客", "Dwarkesh")
    assert vault_moves.resolve_abs("/elsewhere/Spark/Dwarkesh", root) == "/elsewhere/Spark/Dwarkesh"
    assert vault_moves.public()["trashed"] == ["Spark/a16z/"]


def test_same_version_认改写前的指纹(moved):
    root = str(moved)
    task = {"base": sha(OLD_HEADER), "content": "x"}
    assert sync_apply.same_version(root, REWRITTEN_NEW, task, NEW_HEADER.encode())
    assert not sync_apply.same_version(root, REWRITTEN_NEW, task, (NEW_HEADER + "电脑上又改了").encode())


def test_阅读记录_读的时候换路径_文件不改(moved):
    readlog.merge([{"id": "a", "at": 1795000000, "source": "phone", "show": "Spark/Dwarkesh", "entry": "e1"},
                   {"id": "b", "at": 1795000001, "source": "phone", "path": PLAIN_OLD},
                   {"id": "c", "at": 1795000002, "source": "desktop", "path": "output/复盘/a.md"}])
    rows = {r["id"]: r for r in readlog.load()}
    assert rows["a"]["show"] == "Spark/播客/Dwarkesh" and rows["b"]["path"] == PLAIN_NEW
    assert rows["c"]["path"] == "output/复盘/a.md"
    with open(readlog.log_path(), encoding="utf-8") as f:
        assert "Spark/Dwarkesh" in f.read()   # 原文件不改


# ---------------------------------------------------------------- parse_task：三条路都经过它

def test_parse_task_旧路径换新路径_废纸篓回gone(moved):
    t = rt.parse_task({"type": "save", "path": PLAIN_OLD, "content": "x", "replace": True, "base": sha(PLAIN)})
    assert t["path"] == PLAIN_NEW
    with pytest.raises(rt.TaskError) as e:
        rt.parse_task({"type": "save", "path": TRASHED, "content": "x", "replace": True, "base": sha(PLAIN)})
    assert e.value.kind == "gone"
    picked = rt.parse_task({"type": "review", "kind": "picked", "paths": [PLAIN_OLD, "output/复盘/a.md"]})
    assert picked["paths"] == [PLAIN_NEW, "output/复盘/a.md"]


def test_parse_task_没有别名表_路径原样(moved, home):
    os.remove(home / "state" / vault_moves.MOVES_NAME)
    t = rt.parse_task({"type": "save", "path": PLAIN_OLD, "content": "x", "replace": True, "base": sha(PLAIN)})
    assert t["path"] == PLAIN_OLD


def test_link和report_老名字_新写法_都找到节目(moved):
    v = str(moved)
    folder = lambda ref: rt.parse_task({"type": "link", "url": "https://youtu.be/a",   # noqa: E731
                                        "dest": {"kind": "show", "folder": ref}})["dest"]["folder"]
    assert folder("Dwarkesh") == os.path.join(v, "Spark", "播客", "Dwarkesh")             # 一段名字，在 播客/ 里找
    assert folder("a16z - Videos") == os.path.join(v, "Spark", "播客", "a16z Podcast")    # 别名表
    assert folder("播客/Dwarkesh") == os.path.join(v, "Spark", "播客", "Dwarkesh")        # 新版手机的完整写法
    assert folder("YC Starup School 2026") == os.path.join(v, "Spark", "会议", "YC Startup School 2026")
    for bad in ("播客", "信息", "播客/../..", "a/b/c", "a16z"):
        with pytest.raises(rt.TaskError, match="没有文件夹"):
            folder(bad)
    # 报告的检索范围：老名字「信息跟进」换成「信息」；整层也照收（原来的行为）
    assert rt.parse_task({"type": "report", "topic": "t", "scope": "信息跟进"})["scope"] == "信息跟进"
    assert rt._show_folder("信息跟进", any_folder=True) == os.path.join(v, "Spark", "信息")
    assert rt._show_folder("信息/a16z", any_folder=True) == os.path.join(v, "Spark", "信息", "a16z")


def _track(folder, **extra):
    return {"type": "track_item", "folder": folder, "name": "20261105_文章.md", "content": "# 文章\n",
            "entry": {"id": "0123456789abcdef", "title": "文章", "url": "https://e.com/1", "publish_date": "20261105"},
            "summary": {"tldr": "一句", "body": "正文"}} | extra


def _episode(folder):
    return {"type": "episode_item", "folder": folder,
            "entry": {"id": "vid1", "title": "一期", "url": "https://youtu.be/vid1", "publish_date": "20261105"},
            "summary": {"tldr": "一句", "body": "正文", "guests": [], "topics": []},
            "paragraphs": [[0, "开头"]], "lang": "zh"}


def test_track_item和episode_item_旧路径按别名表换(moved):
    assert rt.parse_task(_track("Spark/信息跟进/a16z"))["folder"] == "Spark/信息/a16z"
    assert rt.parse_task(_episode("Spark/a16z - Videos"))["folder"] == "Spark/播客/a16z Podcast"


# ---------------------------------------------------------------- 三条同步路

DEVICE = {"id": "dev-1", "udid": "dev-1", "name": "测试 iPhone", "transport": "wired"}


class _Tr:
    def __init__(self, outbox):
        self.outbox = outbox

    def push(self, local_dir, dest):
        pass

    def pull_outbox(self, local_dir):
        if os.path.isdir(self.outbox):
            shutil.copytree(self.outbox, local_dir, dirs_exist_ok=True)

    def pull_group_dir(self, name, local_dir):
        pass

    def list_group_files(self, name):
        return []

    def pull_group_file(self, name, local_path):
        raise FileNotFoundError(name)


def _cable(tmp_path, raw):
    tid = "t" + uuid.uuid4().hex[:8]
    outbox = tmp_path / f"outbox-{tid}"
    _write(outbox / f"{tid}.sync.json", json.dumps({"id": tid, "title": "x", "task": raw}, ensure_ascii=False))
    cs.check_device(DEVICE, transport=_Tr(str(outbox)))
    r = cs._book().results()["tasks"][tid]
    return r["state"], r.get("kind")


def _api(tmp_path, raw):
    c = Client(api_app.create_app(api_app.LOCAL))
    data = raw["content"].encode("utf-8")
    h = dict(V, **{"Idempotency-Key": uuid.uuid4().hex, "X-Content-SHA256": sha(data),
                   "If-Match": ", ".join(f'"{b}"' for b in raw["bases"]),
                   "X-Spark-Edit": json.dumps({"replace": True, "edited_at": raw["edited_at"]})})
    r = c.put("/sync/file", query_string={"path": raw["path"]}, data=data, headers=h)
    if r.status_code == 200:
        return "done", None
    return "failed", {409: "conflict", 410: "gone", 422: "rejected"}[r.status_code]


def _github(tmp_path, raw):
    os.environ["SPARK_GITHUB_TOKEN"] = "test-token"
    gh = FakeGitHub([{"number": 1, "user": {"login": "minxu23"}, "body": _body(raw)}])
    try:
        _queue(gh, FakeServices({})).poll_once()
    finally:
        os.environ.pop("SPARK_GITHUB_TOKEN", None)
    meta, _ = gh.last_status(1)
    return meta["state"], meta.get("kind")


WAYS = {"cable": _cable, "api": _api, "github": _github}


def _save(path, content, bases):
    return {"type": "save", "path": path, "content": content, "replace": True, "base": bases[0], "bases": list(bases),
            "edited_at": T0}


@pytest.mark.parametrize("way", WAYS, ids=list(WAYS))
def test_三条路_前缀换路径_写进新位置_旧位置不复活(way, moved, tmp_path):
    edited = PLAIN.replace("没改过的正文", "没改过的正文 ==划线==")
    assert WAYS[way](tmp_path, _save(PLAIN_OLD, edited, [sha(PLAIN)])) == ("done", None)
    assert (moved / PLAIN_NEW).read_text(encoding="utf-8") == edited
    assert not (moved / "Spark" / "Dwarkesh").exists()


@pytest.mark.parametrize("way", WAYS, ids=list(WAYS))
def test_三条路_改写前的指纹当基准_认作同一版(way, moved, tmp_path):
    edited = OLD_HEADER.replace("正文", "正文 ==手机上划的==")
    assert WAYS[way](tmp_path, _save(REWRITTEN_OLD, edited, [sha(OLD_HEADER)])) == ("done", None)
    assert (moved / REWRITTEN_NEW).read_text(encoding="utf-8") == edited
    assert not (tmp_path / "conflicts").exists()


@pytest.mark.parametrize("way", WAYS, ids=list(WAYS))
def test_三条路_没有rewritten记录_同样的修改算冲突(way, moved, home, tmp_path):
    _put_table(home, _table(rewritten={}))
    edited = OLD_HEADER.replace("正文", "正文 ==手机上划的==")
    assert WAYS[way](tmp_path, _save(REWRITTEN_OLD, edited, [sha(OLD_HEADER)])) == ("failed", "conflict")
    assert (moved / REWRITTEN_NEW).read_text(encoding="utf-8") == NEW_HEADER


@pytest.mark.parametrize("way", WAYS, ids=list(WAYS))
def test_三条路_写进废纸篓的文件夹_回gone_不重建(way, moved, tmp_path):
    assert WAYS[way](tmp_path, _save(TRASHED, "# 改过\n", [sha("# 原来\n")])) == ("failed", "gone")
    assert not (moved / "Spark" / "a16z").exists()


@pytest.mark.parametrize("way", WAYS, ids=list(WAYS))
def test_三条路_没有别名表_跟原来一样(way, moved, home, tmp_path):
    os.remove(home / "state" / vault_moves.MOVES_NAME)
    edited = PLAIN + "改\n"
    assert WAYS[way](tmp_path, _save(PLAIN_OLD, edited, [sha(PLAIN)])) == ("failed", "gone")
    assert (moved / PLAIN_NEW).read_text(encoding="utf-8") == PLAIN
    assert not (moved / "Spark" / "Dwarkesh").exists()


def test_api_推送_回答带实际写到的路径(moved):
    c = Client(api_app.create_app(api_app.LOCAL))
    data = (PLAIN + "改\n").encode("utf-8")
    r = c.put("/sync/file", query_string={"path": PLAIN_OLD}, data=data,
              headers=dict(V, **{"Idempotency-Key": uuid.uuid4().hex, "X-Content-SHA256": sha(data),
                                 "If-Match": f'"{sha(PLAIN)}"', "X-Spark-Edit": json.dumps({"replace": True})}))
    assert r.status_code == 200
    body = r.get_json()
    assert body["path"] == PLAIN_OLD and body["actual_path"] == PLAIN_NEW


def test_tree_有别名表才带moves(moved, home):
    c = Client(api_app.create_app(api_app.LOCAL))
    body = c.get("/sync/tree", headers=V).get_json()
    assert body["moves"]["prefixes"]["Spark/信息跟进/"] == "Spark/信息/"
    assert body["moves"]["trashed"] == ["Spark/a16z/"]
    os.remove(home / "state" / vault_moves.MOVES_NAME)
    assert "moves" not in c.get("/sync/tree", headers=V).get_json()


# ---------------------------------------------------------------- 数据线：点文件、空文件夹

def test_moves点文件在同步范围里_staging删掉空文件夹(tmp_path):
    root = tmp_path / "vault"
    _write(root / vault_moves.MIRROR_REL, "{}")
    _write(root / "Spark/信息跟进/a/x.md", "x")
    staging = tmp_path / "staging"
    cache: dict = {}
    files = cs.stage(str(root), str(staging), cache)
    assert vault_moves.MIRROR_REL in files and cs.is_synced_path(vault_moves.MIRROR_REL)
    # 搬家：旧位置没了、新位置有了
    os.makedirs(root / "Spark/信息")
    os.rename(root / "Spark/信息跟进/a", root / "Spark/信息/a")
    os.rmdir(root / "Spark/信息跟进")
    cs.stage(str(root), str(staging), cache)
    assert (staging / "Spark/信息/a/x.md").is_file()
    assert not (staging / "Spark/信息跟进").exists()
    assert staging.is_dir()


# ---------------------------------------------------------------- 写入路径：两种布局

@pytest.fixture
def flat(tmp_path, home, monkeypatch):
    """老布局（平铺）笔记库，没有别名表。"""
    v = tmp_path / "vault"
    _write(v / "Spark/Dwarkesh/.manifest.json", json.dumps({"content_type": "series", "entries": {}}))
    os.makedirs(v / "Spark/信息跟进/a16z")
    monkeypatch.setenv("SPARK_VAULT", str(v))
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(tmp_path / "subscriptions.json"))
    return v


@pytest.fixture
def layered(tmp_path, home, monkeypatch):
    """新布局笔记库，没有别名表（迁移后新建的写入）。"""
    v = tmp_path / "vault"
    _write(v / "Spark/播客/Dwarkesh/.manifest.json", json.dumps({"content_type": "series", "entries": {}}))
    _write(v / "Spark/会议/AI Ascent 2026/.manifest.json", json.dumps({"content_type": "summit", "entries": {}}))
    _write(v / "Spark/Legacy/.manifest.json", json.dumps({"content_type": "series", "entries": {}}))
    os.makedirs(v / "Spark/信息/a16z")
    monkeypatch.setenv("SPARK_VAULT", str(v))
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", str(tmp_path / "subscriptions.json"))
    return v


def _ep(folder):
    return rt.parse_task(_episode(folder))["folder"]


def test_episode_item_老布局_照旧写Spark下_不建容器(flat):
    assert _ep("Spark/Dwarkesh") == "Spark/Dwarkesh"
    assert _ep("Spark/新节目") == "Spark/新节目"
    assert _ep("Spark/播客/新节目") == "Spark/新节目"            # 新版手机的写法在老库里放回 Spark/ 下
    assert _ep("Spark/新频道 - Videos") == "Spark/新频道"          # §2.6：新建时去掉「 - Videos」
    assert _ep("Spark/a16z - Videos") == "Spark/a16z Podcast"     # 跟 信息跟进/a16z 重名：加「 Podcast」
    os.makedirs(flat / "Spark/a16z - Videos")
    assert _ep("Spark/a16z - Videos") == "Spark/a16z - Videos"    # 已有的节目名字不动
    assert not layout.is_layered(str(flat / "Spark"))
    for bad in ("Spark/信息跟进", "Spark/播客", "Spark/剪藏", "Spark/会议/简报", "Spark/a/b/c", "Spark/.x"):
        with pytest.raises(rt.TaskError, match="节目文件夹"):
            _ep(bad)


def test_episode_item_新布局_两段的按老版手机处理(layered):
    assert _ep("Spark/Dwarkesh") == "Spark/播客/Dwarkesh"         # 已有节目在 播客/
    assert _ep("Spark/AI Ascent 2026") == "Spark/会议/AI Ascent 2026"
    assert _ep("Spark/Legacy") == "Spark/Legacy"                  # 迁移做了一半：根目录老位置还在
    assert _ep("Spark/新节目") == "Spark/播客/新节目"               # 没有的放进 播客/
    assert _ep("Spark/播客/新节目") == "Spark/播客/新节目"
    assert _ep("Spark/a16z - Videos") == "Spark/播客/a16z Podcast"
    assert _ep("Spark/会议/AI Ascent 2026") == "Spark/会议/AI Ascent 2026"


def test_episode_item_写进的文件夹_两种布局(flat, tmp_path):
    t = rt.parse_task(_episode("Spark/新节目"))
    rt.save_episode_item(t)
    assert (flat / "Spark/新节目/.manifest.json").is_file()
    assert not (flat / "Spark/播客").exists()


def test_episode_item_写进的文件夹_新布局(layered):
    t = rt.parse_task(_episode("Spark/新节目"))
    rt.save_episode_item(t)
    assert (layered / "Spark/播客/新节目/.manifest.json").is_file()
    assert not (layered / "Spark/新节目").exists()


def test_track_item_老布局(flat):
    assert rt.parse_task(_track("Spark/信息跟进/a16z"))["folder"] == "Spark/信息跟进/a16z"
    t = rt.parse_task(_track("Spark/信息/a16z", images={"Spark/信息/a16z/attachments/0123456789abcdef.png": "https://e.com/a.png"}))
    assert t["folder"] == "Spark/信息跟进/a16z"                   # 老库里没有「信息」：放进在用的「信息跟进」
    assert list(t["images"]) == ["Spark/信息跟进/a16z/attachments/0123456789abcdef.png"]
    assert not (flat / "Spark/信息").exists()
    with pytest.raises(rt.TaskError, match="订阅文件夹"):
        rt.parse_task(_track("Spark/信息跟进/简报"))


def test_track_item_新布局(layered):
    assert rt.parse_task(_track("Spark/信息/a16z"))["folder"] == "Spark/信息/a16z"
    assert rt.parse_task(_track("Spark/信息跟进/a16z"))["folder"] == "Spark/信息/a16z"


@pytest.mark.parametrize("vault_kind, folder_in", [("flat", "Spark"), ("layered", "Spark/播客")])
def test_临时链接新建节目_名字按取名规则(vault_kind, folder_in, request):
    v = request.getfixturevalue(vault_kind)
    svc = FakeServices({
        "discover": (200, {"entries": [{"id": "abc"}], "summit_title": "a16z - Videos", "source_url": "https://yt/c"}),
        "run_meeting": (200, {"job_id": "j1"}),
        ("meeting_status", "j1"): (200, {"done": True, "error": None,
                                         "result": {"output_dir": str(v / folder_in / "a16z Podcast"),
                                                    "failed_entries": []}}),
    })
    t = rt.parse_task({"type": "link", "url": "https://youtu.be/abc", "dest": {"kind": "new_series"}})
    rt.Runner(svc, _Progress()).run(t)
    run = svc.body_of("run_meeting")
    assert run["summit_title"] == "a16z Podcast" and "output_dir" not in run   # 放哪由 run_meeting 按类型定


def test_临时链接新建节目_保留名加节目二字(layered):
    svc = FakeServices({
        "discover": (200, {"entries": [{"id": "abc"}], "summit_title": "播客"}),
        "run_meeting": (200, {"job_id": "j1"}),
        ("meeting_status", "j1"): (200, {"done": True, "error": None, "result": {"failed_entries": []}}),
    })
    rt.Runner(svc, _Progress()).run(rt.parse_task({"type": "link", "url": "https://youtu.be/abc"}))
    assert svc.body_of("run_meeting")["summit_title"] == "播客（节目）"


def test_检查订阅_老名字按别名表找到改了名的订阅(moved):
    subs = [{"id": "s1", "kind": "podcast", "name": "a16z Podcast", "folder": str(moved / "Spark/播客/a16z Podcast")}]
    svc = FakeServices({
        ("subscriptions", "podcast"): (200, subs), ("subscriptions", "track"): (200, []),
        ("check_subscription", "s1"): (200, {"new_entries": []}),
    })
    out = rt.Runner(svc, _Progress()).run(rt.parse_task({"type": "check", "subscriptions": ["a16z - Videos"]}))
    assert "没有新内容" in out


# ---------------------------------------------------------------- 取名：订阅预查、meeting_run

def test_planned_和add定的名字文件夹一样(flat):
    out = str(flat / "Spark")
    name, folder = subscriptions_store.planned(out, "a16z - Videos", "podcast")
    assert (name, folder) == ("a16z Podcast", os.path.join(out, "a16z Podcast"))
    item = subscriptions_store.add(url="https://yt/a16z", name="a16z - Videos", category="c", output_dir=out,
                                   source_type="youtube", kind="podcast")
    assert (item["name"], item["folder"]) == (name, folder)


def test_new_show_name_已有文件夹不动_没有才改(layered):
    out = str(layered / "Spark/播客")
    assert subscriptions_store.new_show_name(out, "Dwarkesh", "series") == "Dwarkesh"
    assert subscriptions_store.new_show_name(out, "新 - Videos", "series") == "新"
    assert subscriptions_store.new_show_name(str(layered / "Spark/会议"), "a16z - Videos", "summit") == "a16z 2"
    assert subscriptions_store.new_show_name(out, "a16z - Videos", "series") == "a16z Podcast"
    os.makedirs(layered / "Spark/播客/a16z Podcast")       # 第一次定下的文件夹建好了
    for _ in range(2):                                      # 之后再调都是同一个，不错开成「a16z Podcast 2」
        assert subscriptions_store.new_show_name(out, "a16z - Videos", "series") == "a16z Podcast"
    os.makedirs(layered / "Spark/播客/a16z - Videos")
    assert subscriptions_store.new_show_name(out, "a16z - Videos", "series") == "a16z - Videos"


@pytest.mark.parametrize("vault_kind, sub", [("flat", ""), ("layered", "播客")])
def test_取名幂等_同一个原名连调三次_落在同一个文件夹(vault_kind, sub, request):
    v = request.getfixturevalue(vault_kind)
    out = str(v / "Spark" / sub) if sub else str(v / "Spark")
    got = []
    for _ in range(3):
        name = subscriptions_store.new_show_name(out, "Foo - Videos", "series")
        os.makedirs(os.path.join(out, name), exist_ok=True)   # 每次都真的建出来（meeting_run、存一期节目）
        got.append(name)
    assert got == ["Foo", "Foo", "Foo"]
    # 老版手机每期都按 Spark/Foo - Videos 交来：也落进同一个
    assert {_ep("Spark/Foo - Videos") for _ in range(3)} == {f"Spark/{sub + '/' if sub else ''}Foo"}
    # 订阅同一个频道也落回去（podcast 和 series 是一类）
    assert subscriptions_store.planned(out, "Foo - Videos", "podcast")[0] == "Foo"


def test_取名对照表_记的文件夹删了_重新取名(layered):
    out = str(layered / "Spark/播客")
    os.makedirs(layered / "Spark/信息/Bar")
    assert subscriptions_store.new_show_name(out, "Bar - Videos", "series") == "Bar Podcast"
    os.makedirs(layered / "Spark/播客/Bar Podcast")
    assert subscriptions_store.new_show_name(out, "Bar - Videos", "series") == "Bar Podcast"
    os.rmdir(layered / "Spark/播客/Bar Podcast")
    os.rmdir(layered / "Spark/信息/Bar")                    # 重名的也没了：按规则重新取，得「Bar」
    assert subscriptions_store.new_show_name(out, "Bar - Videos", "series") == "Bar"
    os.makedirs(layered / "Spark/播客/Bar")
    assert subscriptions_store.new_show_name(out, "Bar - Videos", "series") == "Bar"


def test_add_改了名记进对照表_再订阅同名频道沿用(layered):
    out = str(layered / "Spark/播客")
    item = subscriptions_store.add(url="https://yt/1", name="Baz - Videos", category="c", output_dir=out,
                                   source_type="youtube", kind="podcast")
    assert item["name"] == "Baz"
    os.makedirs(item["folder"])
    assert subscriptions_store.new_show_name(out, "Baz - Videos", "series") == "Baz"   # 临时链接按频道名新建


def test_episode_item_频道名跟废纸篓里的同名_照样新建_不回gone(moved):
    # 别名表的 trashed 有 Spark/a16z/：老版手机按频道名「a16z」新建一期，不能回 gone（手机会把做好的一期扔掉）
    t = rt.parse_task(_episode("Spark/a16z"))
    assert t["folder"].startswith("Spark/播客/a16z")
    # 改已有文件的照旧回 gone
    with pytest.raises(rt.TaskError) as e:
        rt.parse_task({"type": "save", "path": TRASHED, "content": "x", "replace": True, "base": sha(PLAIN)})
    assert e.value.kind == "gone"


def test_api任务参数_文件夹收一段名字和两段的层(moved):
    from core.api_v1 import task_params
    from core.api_v1.errors import ApiError
    for ok in ("Dwarkesh", "播客/Dwarkesh", "会议/YC Startup School 2026", "信息/a16z", "信息跟进/a16z", "", None):
        task_params._spark_folder("dest.folder", ok)
    for bad in ("a/b", "播客/a/b", "../x", "播客/..", 3):
        with pytest.raises(ApiError):
            task_params._spark_folder("dest.folder", bad)


def test_add_已有同名节目文件夹_沿用原名原文件夹_老布局(flat):
    out = str(flat / "Spark")
    os.makedirs(flat / "Spark/a16z - Videos")
    planned = subscriptions_store.planned(out, "a16z - Videos", "podcast")
    assert planned == ("a16z - Videos", os.path.join(out, "a16z - Videos"))
    item = subscriptions_store.add(url="https://yt/a16z", name="a16z - Videos", category="c", output_dir=out,
                                   source_type="youtube", kind="podcast")
    assert (item["name"], item["folder"]) == planned
    assert sorted(os.listdir(flat / "Spark")) == ["Dwarkesh", "a16z - Videos", "信息跟进"]   # 没新建


def test_add_已有同名节目文件夹_沿用原名原文件夹_新布局(layered):
    os.makedirs(layered / "Spark/播客/a16z - Videos")
    for out in (str(layered / "Spark/播客"), str(layered / "Spark")):
        planned = subscriptions_store.planned(out, "a16z - Videos", "podcast")
        assert planned == ("a16z - Videos", str(layered / "Spark/播客/a16z - Videos"))
    item = subscriptions_store.add(url="https://yt/a16z", name="a16z - Videos", category="c",
                                   output_dir=str(layered / "Spark/播客"), source_type="youtube", kind="podcast")
    assert (item["name"], item["folder"]) == planned
    assert not (layered / "Spark/播客/a16z Podcast").exists()


def test_add_没有同名文件夹_仍改名为a16z_Podcast_新布局(layered):
    out = str(layered / "Spark/播客")
    planned = subscriptions_store.planned(out, "a16z - Videos", "podcast")
    assert planned == ("a16z Podcast", os.path.join(out, "a16z Podcast"))
    item = subscriptions_store.add(url="https://yt/a16z", name="a16z - Videos", category="c", output_dir=out,
                                   source_type="youtube", kind="podcast")
    assert (item["name"], item["folder"]) == planned


def test_候选订阅回来_落回原文件夹(flat):
    from apps.summit2md import server
    folder = flat / "Spark/a16z - Videos"
    _write(folder / ".manifest.json", json.dumps({"content_type": "series", "source_url": "https://yt/a16z",
                                                  "entries": {}}))
    c = server.app.test_client()
    found = c.post("/api/subscriptions/podcast_candidates", json={"output_dir": str(flat / "Spark")}).get_json()
    assert [x["name"] for x in found["candidates"]] == ["a16z - Videos"]
    from unittest import mock
    with mock.patch.object(server.pipeline, "fetch_playlist",
                           return_value={"entries": [], "summit_title": "x", "content_type": "series"}):
        r = c.post("/api/subscriptions/bulk", json={"kind": "podcast", "output_dir": str(flat / "Spark"),
                                                    "text": "a16z - Videos : https://yt/a16z"})
    added = r.get_json()["added"]
    assert [(a["name"], a["folder"]) for a in added] == [("a16z - Videos", str(folder))]


# ---------------------------------------------------------------- files：单个文件的精确对照（docs/output目录整理方案.md §2.2、§4.1）

R_OLD = "output/技术洞察报告_具身智能对芯片的需求画像_20261015.md"
R_NEW = "Spark/报告/洞察分析/20261015 具身智能对芯片的需求画像/技术洞察报告_具身智能对芯片的需求画像_20261015.md"
FILES_TABLE = {
    "version": 1,
    "prefixes": {"output/复盘/": "Spark/报告/复盘/", "Spark/信息/简报/": "Spark/报告/简报/", "output/": "Spark/报告/洞察分析/"},
    "files": {R_OLD: R_NEW, "output/复盘/特例.md": "Spark/报告/复盘/2026/特例.md"},
}


def test_files_精确匹配优先于前缀():
    t = vault_moves.normalize(FILES_TABLE)
    assert vault_moves.resolve_moved(R_OLD, t) == R_NEW
    assert vault_moves.resolve_moved("output/复盘/特例.md", t) == "Spark/报告/复盘/2026/特例.md"   # 也压过更长的前缀
    assert vault_moves.resolve_moved("output/复盘/别的.md", t) == "Spark/报告/复盘/别的.md"
    assert vault_moves.resolve_moved("output/单篇.md", t) == "Spark/报告/洞察分析/单篇.md"
    assert vault_moves.resolve_moved("Spark/信息/简报/简报_1.md", t) == "Spark/报告/简报/简报_1.md"
    # 只认整条路径：后面多一点、多一段都不算，走前缀
    tail = R_OLD[len("output/"):]
    assert vault_moves.resolve_moved(R_OLD + ".bak", t) == "Spark/报告/洞察分析/" + tail + ".bak"
    assert vault_moves.resolve_moved(R_OLD + "/x", t) == "Spark/报告/洞察分析/" + tail + "/x"
    assert vault_moves.resolve_moved("Spark/别处/a.md", t) == "Spark/别处/a.md"


def test_files_只有files也换_不在表里的原样():
    t = vault_moves.normalize({"files": {"output/a.md": "Spark/报告/洞察分析/20260101 A/a.md"}})
    assert not vault_moves.is_empty(t) and t["prefixes"] == {}
    assert vault_moves.resolve_moved("output/a.md", t) == "Spark/报告/洞察分析/20260101 A/a.md"
    assert vault_moves.resolve_moved("output/b.md", t) == "output/b.md"
    assert vault_moves.public(t)["files"] == {"output/a.md": "Spark/报告/洞察分析/20260101 A/a.md"}


def test_files_链式_文件换完再按前缀和文件换():
    t = vault_moves.normalize({
        "prefixes": {"Spark/报告/旧/": "Spark/报告/洞察分析/"},
        "files": {"output/a.md": "Spark/报告/旧/a.md", "Spark/报告/洞察分析/a.md": "Spark/报告/洞察分析/20260101 A/a.md",
                  "output/b.md": "output/c.md", "output/c.md": "Spark/报告/c.md"}})
    assert vault_moves.resolve_moved("output/a.md", t) == "Spark/报告/洞察分析/20260101 A/a.md"
    assert vault_moves.resolve_moved("output/b.md", t) == "Spark/报告/c.md"
    # 先按前缀换、换出来正好是 files 的键：再按 files 换
    t2 = vault_moves.normalize({"prefixes": {"output/": "Spark/报告/洞察分析/"},
                                "files": {"Spark/报告/洞察分析/x.md": "Spark/报告/洞察分析/20260101 X/x.md"}})
    assert vault_moves.resolve_moved("output/x.md", t2) == "Spark/报告/洞察分析/20260101 X/x.md"


def test_files_成环不死循环():
    t = vault_moves.normalize({"files": {"a/x.md": "b/x.md", "b/x.md": "a/x.md"}})
    assert vault_moves.resolve_moved("a/x.md", t) in ("a/x.md", "b/x.md")   # 换满 MAX_CHAIN 步就停


def test_files_NFD_也认_换完是NFC():
    import unicodedata

    def nfd(s):
        return unicodedata.normalize("NFD", s)
    t = vault_moves.normalize({"files": {nfd("output/Café.md"): nfd("Spark/报告/洞察分析/20260101 Café/Café.md")}})
    assert list(t["files"]) == ["output/Café.md"]
    assert vault_moves.resolve_moved(nfd("output/Café.md"), t) == "Spark/报告/洞察分析/20260101 Café/Café.md"
    assert vault_moves.resolve_moved("output/Café.md", t) == "Spark/报告/洞察分析/20260101 Café/Café.md"
    other = nfd("output/Été.md")
    assert vault_moves.resolve_moved(other, t) == other          # 没换的原样返回（不改写法）


def test_files_坏项丢掉():
    t = vault_moves.normalize({"files": {
        "output/ok.md": "Spark/报告/ok.md", "/abs.md": "Spark/x.md", "output/dir/": "Spark/x/", "output/../x.md": "Spark/x.md",
        "output//x.md": "Spark/x.md", "output\\x.md": "Spark/x.md", "output/same.md": "output/same.md", "output/n.md": 3,
        "": "Spark/x.md", "output/to-dot.md": "Spark/./x.md"}})
    assert t["files"] == {"output/ok.md": "Spark/报告/ok.md"}
    assert vault_moves.normalize({"files": ["output/a.md"]})["files"] == {}


def test_没有files的老表_行为不变():
    t = vault_moves.normalize({"version": 1, "prefixes": {"Spark/信息跟进/": "Spark/信息/"}, "trashed": ["Spark/a16z/"]})
    assert t["files"] == {}
    assert vault_moves.resolve_moved("Spark/信息跟进/a/x.md", t) == "Spark/信息/a/x.md"
    assert vault_moves.resolve_moved("output/x.md", t) == "output/x.md"
    assert vault_moves.is_empty(vault_moves.normalize({"files": {}}))


def test_files_绝对路径版(tmp_path):
    t = vault_moves.normalize(FILES_TABLE)
    root = str(tmp_path)
    got = vault_moves.resolve_abs(os.path.join(root, *R_OLD.split("/")), root, t)
    assert got == os.path.join(os.path.realpath(root), *R_NEW.split("/"))


def test_files_从别名表文件读(home):
    _put_table(home, FILES_TABLE)
    assert vault_moves.resolve_moved(R_OLD) == R_NEW
    assert vault_moves.public()["files"][R_OLD] == R_NEW

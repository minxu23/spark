"""「存一期节目」「存一篇信息文章」两个登记接口（C6 第 4 小批，core/services/item_save）。

- core/remote_tasks.save_episode_item、save_track_item 经登记接口调 tracking 现有的函数：
  在临时笔记库里跟改前的写法（函数里直接 import apps.summit.tracking）各跑一遍同样的几步，
  每一步的返回值（或异常）和写出的全部文件（含 .manifest.json、来源表）一字不差；
- 登记的是 tracking 上现取的函数（测试换掉 tracking.save_item 也生效），参数原样转过去；
- 没登记就调用直接抛 NotRegistered，什么都不写，不悄悄放行。

不碰真实笔记库：SPARK_VAULT 指到临时目录。
"""

import os
import re
import shutil
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import apps.summit.server  # noqa: E402,F401  启动时登记（同 spark.py）
from apps.summit import tracking  # noqa: E402
from core import feed_ledger  # noqa: E402
from core import manifest as core_manifest  # noqa: E402
from core import remote_tasks as rt  # noqa: E402
from core import vault  # noqa: E402
from core.errors import NotRegistered, TaskError  # noqa: E402
from core.services import item_save  # noqa: E402


# ---------------------------------------------------------------- 改前的写法（0fb0814 的 core/remote_tasks.py 原样抄来）

def _old_save_episode_item(task: dict) -> str:
    from apps.summit import tracking
    root = os.path.realpath(vault.vault_root())
    folder = os.path.realpath(os.path.join(root, *task["folder"].split("/")))
    if os.path.commonpath([folder, root]) != root:
        raise TaskError("路径不在笔记库里")
    return tracking.save_episode(folder, task["entry"], task["summary"], task["paragraphs"], task["lang"],
                                 speech=task.get("speech"), speakers=task.get("speakers"),
                                 speaker_mode=task.get("speaker_mode"))


def _old_save_track_item(task: dict) -> str:
    from apps.summit import tracking
    root = os.path.realpath(vault.vault_root())
    folder = os.path.realpath(os.path.join(root, *task["folder"].split("/")))
    if os.path.commonpath([folder, root]) != root:
        raise TaskError("路径不在笔记库里")
    images = {k.rsplit("/", 1)[1]: v for k, v in (task.get("images") or {}).items()}
    return tracking.save_item(folder, task["entry"], task["summary"], task["name"], task["content"], images=images)


# ---------------------------------------------------------------- 任务

def _episode(**over):
    t = {"type": "episode_item", "folder": "Spark/某节目",
         "entry": {"id": "abc_DEF-123", "title": "第一期：芯片", "url": "https://www.youtube.com/watch?v=abc_DEF-123",
                   "duration": 3725, "publish_date": "20261103", "sub_kind": "auto"},
         "summary": {"tldr": "一句话", "body": "### 本期要点\n- 要点 [1:05]", "guests": ["甲（主持人）", "乙"], "topics": ["芯片"]},
         "paragraphs": [[0, "大家好"], [65, "今天聊芯片"]], "lang": "zh"}
    t.update(over)
    return rt.parse_task(t)


def _track(eid="0123456789abcdef", name="20261103_一篇文章.md", **over):
    t = {"type": "track_item", "folder": "Spark/信息跟进/AI Insider", "name": name, "content": "# 一篇文章\n\n## 小结\n",
         "entry": {"id": eid, "title": "一篇文章", "url": "https://a.example/1", "publish_date": "20261103"},
         "summary": {"tldr": "一句话", "body": "- 要点"}}
    t.update(over)
    return rt.parse_task(t)


def _mark_deleted(folder_rel: str, name: str):
    """同 remote_tasks._delete_file：拿着处理记录的锁把这篇移出订阅文件夹、标上删除。"""
    def step():
        folder = os.path.join(vault.vault_root(), *folder_rel.split("/"))
        trash = os.path.join(vault.vault_root(), "废纸篓")
        os.makedirs(trash, exist_ok=True)
        with core_manifest.manifest_lock(folder):
            os.replace(os.path.join(folder, name), os.path.join(trash, name))
            return feed_ledger.mark_deleted(folder, name)
    return step


def _bad_folder(task):
    task = dict(task)
    task["folder"] = "../外面"
    return task


SPEECH = {"text": "大家好。\n\n今天聊芯片。", "mode": "zh"}

EPISODE_STEPS = [
    ("episode", lambda: _episode()),                                         # 第一次：存进了笔记库
    ("episode", lambda: _episode()),                                         # 再来一次：已经有了
    ("episode", lambda: _episode(speech=SPEECH)),                            # 补上整理稿
    ("episode", lambda: _episode(speech=SPEECH)),                            # 已经有了
    # 同一天同名的另一期：文件名加 _2，不盖掉别的一期；带发言人
    ("episode", lambda: _episode(entry={"id": "other_ID-1", "title": "第一期：芯片", "publish_date": "20261103",
                                        "url": "https://www.youtube.com/watch?v=other_ID-1", "duration": 60},
                                 speakers=["甲", "乙"], speaker_mode="multi", speech=SPEECH)),
    ("episode", lambda: _bad_folder(_episode())),                            # 路径不在笔记库里
]

TRACK_STEPS = [
    ("track", lambda: _track(images={"Spark/信息跟进/AI Insider/attachments/0123456789abcdef.png": "https://a.example/a.png"})),
    ("track", lambda: _track()),                                             # 已经有了
    ("track", lambda: _track(eid="fedcba9876543210")),                       # 文件名重了：另起一个名字
    ("call", _mark_deleted("Spark/信息跟进/AI Insider", "20261103_一篇文章_2.md")),
    ("track", lambda: _track(eid="fedcba9876543210")),                       # 电脑上删掉了：不再建回来
    ("track", lambda: _bad_folder(_track())),                                # 路径不在笔记库里
]

_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def _snapshot(root: str) -> dict:
    """笔记库里的全部文件（含隐藏的处理记录、来源表）→ 内容。行里的 updated_at 是写入时的时间，抹掉秒数差。"""
    out = {}
    for d, _dirs, files in os.walk(root):
        for name in files:
            p = os.path.join(d, name)
            with open(p, encoding="utf-8") as f:
                out[os.path.relpath(p, root)] = _TIME.sub("<时间>", f.read())
    return out


def _play(root: str, steps, episode_fn, track_fn) -> list:
    if os.path.exists(root):
        shutil.rmtree(root)
    os.makedirs(root)
    record = []
    for kind, make in steps:
        try:
            if kind == "episode":
                got = ("ok", episode_fn(make()))
            elif kind == "track":
                got = ("ok", track_fn(make()))
            else:
                got = ("ok", make())
        except Exception as e:  # noqa: BLE001  异常也要一样
            got = ("raise", type(e).__name__, str(e))
        record.append((got, _snapshot(root)))
    return record


@pytest.fixture
def lib(tmp_path, monkeypatch):
    root = tmp_path / "vault"
    monkeypatch.setenv("SPARK_VAULT", str(root))
    return str(root)


@pytest.mark.parametrize("steps", [EPISODE_STEPS, TRACK_STEPS], ids=["存一期节目", "存一篇信息文章"])
def test_经登记接口和改前直接导入_返回值和写出的文件一字不差(lib, steps, monkeypatch):
    # 2026-12-04 起 save_track_item 写好以后会下图（改前的写法没有这一步）：这里不联网、不下，只比写法
    from core import clips
    monkeypatch.setattr(clips, "download_images", lambda images, root="", write_guard=None: (0, 0))
    new = _play(lib, steps, rt.save_episode_item, rt.save_track_item)
    old = _play(lib, steps, _old_save_episode_item, _old_save_track_item)
    assert len(new) == len(old) == len(steps)
    for i, (n, o) in enumerate(zip(new, old)):
        assert n[0] == o[0], (i, n[0], o[0])
        assert n[1] == o[1], i
    # 几步真的走到了各自的分支（不是一路报错报到底）
    msgs = [r[0][1] if r[0][0] == "ok" else r[0][2] for r in new]
    if steps is EPISODE_STEPS:
        assert msgs[0].startswith("存进了笔记库") and msgs[1].startswith("已经有了")
        assert msgs[2].startswith("补上了整理稿") and msgs[3].startswith("已经有了")
        assert msgs[4] == "存进了笔记库：`某节目/transcripts/20261103_第一期：芯片_2.md`"
        assert msgs[5] == "路径不在笔记库里"
        assert any(k.startswith(os.path.join("Spark", "某节目", "speech")) for k in new[-1][1])
    else:
        assert msgs[0] == "存进了笔记库：`AI Insider/20261103_一篇文章.md`" and msgs[1].startswith("已经有了")
        assert msgs[2] == "存进了笔记库：`AI Insider/20261103_一篇文章_2.md`" and msgs[3] is True
        assert msgs[4].startswith("这条在电脑上删掉了") and msgs[5] == "路径不在笔记库里"


def test_登记的是tracking上现取的函数_参数原样转过去(lib, monkeypatch):
    seen = []
    monkeypatch.setattr(tracking, "save_item", lambda *a, **k: seen.append(("item", a, k)) or "存文章")
    monkeypatch.setattr(tracking, "save_episode", lambda *a, **k: seen.append(("episode", a, k)) or "存节目")
    t = _track(images={"Spark/信息跟进/AI Insider/attachments/0123456789abcdef.png": "https://a.example/a.png"})
    assert rt.save_track_item(t) == "存文章"
    e = _episode(speech=SPEECH, speakers=["甲", "乙"], speaker_mode="multi")
    assert rt.save_episode_item(e) == "存节目"
    root = os.path.realpath(lib)
    assert seen == [
        ("item", (os.path.join(root, "Spark", "信息跟进", "AI Insider"), t["entry"], t["summary"], t["name"],
                  t["content"]), {"images": {"0123456789abcdef.png": "https://a.example/a.png"}}),
        ("episode", (os.path.join(root, "Spark", "某节目"), e["entry"], e["summary"], e["paragraphs"], e["lang"]),
         {"speech": SPEECH, "speakers": ["甲", "乙"], "speaker_mode": "multi"}),
    ]


@pytest.mark.parametrize("hook, call, make, name", [
    (item_save.EPISODE, rt.save_episode_item, _episode, "存一期节目"),
    (item_save.TRACK_ITEM, rt.save_track_item, _track, "存一篇信息文章"),
])
def test_没登记就报错_什么都不写(lib, hook, call, make, name):
    os.makedirs(lib)
    task = make()
    impl = hook.unregister()
    try:
        with pytest.raises(NotRegistered, match=name):
            call(task)
        with pytest.raises(NotRegistered):   # 路径不对也先报没登记
            call(_bad_folder(task))
        assert _snapshot(lib) == {}
    finally:
        hook.register(impl)
    assert call(task).startswith("存进了笔记库")


def test_登记接口_不能登记成None():
    with pytest.raises(ValueError):
        item_save.EPISODE.register(None)
    assert item_save.EPISODE.get() is not None and item_save.TRACK_ITEM.get() is not None

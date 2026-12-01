"""手机上添加的任务（core/remote_tasks.py）。

GitHub 和服务函数入口（core/services/direct.DirectServices）都换成假的：不联网、不真跑任务。
笔记库用 SPARK_VAULT 指到临时目录。
"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import remote_tasks as rt
from core import settings
from core.services.direct import DirectServices


def _body(task) -> str:
    return "从手机添加\n\n```spark-task\n" + json.dumps(task, ensure_ascii=False) + "\n```\n"


class FakeGitHub:
    def __init__(self, issues, me="minxu23"):
        self.issues = {i["number"]: dict(i, labels=list(i.get("labels") or [rt.TASK_LABEL]), state="open")
                       for i in issues}
        self.login = me
        self.comments: dict[int, dict] = {}
        self._next = 1

    def me(self):
        return self.login

    def open_tasks(self):
        return [dict(i, labels=[{"name": n} for n in i["labels"]]) for i in self.issues.values()
                if i["state"] == "open" and rt.TASK_LABEL in i["labels"]]

    def comment(self, number, body):
        cid = self._next
        self._next += 1
        self.comments[cid] = {"issue": number, "body": body}
        return cid

    def edit_comment(self, cid, body):
        self.comments[cid]["body"] = body

    def add_label(self, number, label):
        if label not in self.issues[number]["labels"]:
            self.issues[number]["labels"].append(label)

    def remove_label(self, number, label):
        if label in self.issues[number]["labels"]:
            self.issues[number]["labels"].remove(label)

    def close(self, number):
        self.issues[number]["state"] = "closed"

    def last_status(self, number):
        bodies = [c["body"] for c in self.comments.values() if c["issue"] == number]
        line = bodies[-1].split("\n", 1)[0]
        return json.loads(line[len(rt.STATUS_PREFIX):-len(" -->")]), bodies[-1]


class FakeServices:
    """假的服务函数入口：方法名同 DirectServices（Runner 调了不存在的方法就报 AttributeError）。
    answers 的键是方法名，或 (方法名, 第一个参数)（任务号、订阅 id、kind），后者优先；
    值是 (状态码, 内容)。没预设的回 404。记下每次调用 (方法名, 参数)。"""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_") or not callable(getattr(DirectServices, name, None)):
            raise AttributeError(name)

        def call(*args):
            self.calls.append((name, args))
            for key in ((name, args[0]) if args and isinstance(args[0], str) else None, name):
                if key in self.answers:
                    return self.answers[key]
            return 404, {"error": "没有这个接口"}
        return call

    def body_of(self, name):
        """第一次调 name 时交进去的请求内容（最后一个参数）。"""
        return next(args[-1] for n, args in self.calls if n == name)


@pytest.fixture
def show(tmp_path, monkeypatch):
    v = tmp_path / "vault"
    folder = v / "Spark" / "Dwarkesh"
    folder.mkdir(parents=True)
    # 故意不带 entries：_link 只读 content_type、source_url，合法 JSON 就认
    (folder / ".manifest.json").write_text(json.dumps({"content_type": "series", "source_url": "https://feed"}))
    monkeypatch.setenv("SPARK_VAULT", str(v))
    monkeypatch.setenv("SPARK_GITHUB_TOKEN", "test-token")
    return str(folder)


def _queue(gh, services):
    return rt.Queue(services, gh_factory=lambda: gh, sleep=lambda s: None)


# ---------------------------------------------------------------- 解析

def test_parse_link_to_existing_show(show):
    t = rt.parse(_body({"type": "link", "url": "https://youtu.be/abc", "dest": {"kind": "show", "folder": "Dwarkesh"}}))
    assert t["dest"] == {"kind": "show", "folder": show}


@pytest.mark.parametrize("task, msg", [
    ({"type": "link", "url": "file:///etc/passwd"}, "url"),
    ({"type": "link", "url": "https://x.com/a", "dest": {"kind": "show", "folder": "../.."}}, "没有文件夹"),
    ({"type": "link", "url": "https://x.com/a", "dest": {"kind": "show", "folder": "不存在"}}, "没有文件夹"),
    ({"type": "check", "subscriptions": []}, "subscriptions"),
    ({"type": "check", "subscriptions": ["量子位"], "max_new": 500}, "max_new"),
    ({"type": "report", "topic": ""}, "topic"),
    ({"type": "rm", "path": "/"}, "type"),
])
def test_parse_rejects(show, task, msg):
    with pytest.raises(rt.TaskError, match=msg):
        rt.parse(_body(task))


def test_parse_needs_block():
    with pytest.raises(rt.TaskError, match="spark-task"):
        rt.parse("随便写的 issue")


def test_repo_slug():
    for url in ("git@github.com:minxu23/spark-vault.git", "https://github.com/minxu23/spark-vault"):
        settings.save({"sync": {"github_repo": url}})
        assert rt.repo_slug() == "minxu23/spark-vault"


# ---------------------------------------------------------------- 跑任务

def test_link_task_runs_and_closes_issue(show):
    gh = FakeGitHub([{"number": 7, "user": {"login": "minxu23"},
                      "body": _body({"type": "link", "url": "https://youtu.be/abc",
                                     "dest": {"kind": "show", "folder": "Dwarkesh"}})}])
    svc = FakeServices({
        "discover": (200, {"entries": [{"id": "abc"}], "summit_title": "x"}),
        "run_meeting": (200, {"job_id": "j1"}),
        ("meeting_status", "j1"): (200, {"done": True, "error": None,
                                         "result": {"output_dir": show, "failed_entries": []}}),
    })
    assert _queue(gh, svc).poll_once() == 1
    assert svc.body_of("discover") == {"url": "https://youtu.be/abc"}
    run = svc.body_of("run_meeting")
    # 放进已有节目：用文件夹自己的名字、类型和来源地址，不拿单集链接覆盖来源
    assert run["summit_title"] == "Dwarkesh" and run["content_type"] == "series"
    assert run["source_url"] == "https://feed" and run["output_dir"] == os.path.dirname(show)
    assert gh.issues[7]["state"] == "closed" and rt.RUNNING_LABEL not in gh.issues[7]["labels"]
    meta, text = gh.last_status(7)
    assert meta["state"] == "done" and "Spark/Dwarkesh" in text


def test_job_error_marks_failed(show):
    gh = FakeGitHub([{"number": 3, "user": {"login": "minxu23"},
                      "body": _body({"type": "link", "url": "https://youtu.be/abc"})}])
    svc = FakeServices({
        "discover": (200, {"entries": [{"id": "abc"}], "summit_title": "新节目"}),
        "run_meeting": (200, {"job_id": "j1"}),
        ("meeting_status", "j1"): (200, {"done": True, "error": "YouTube 要求验证不是机器人"}),
    })
    _queue(gh, svc).poll_once()
    assert gh.issues[3]["state"] == "open"
    assert rt.FAILED_LABEL in gh.issues[3]["labels"] and rt.RUNNING_LABEL not in gh.issues[3]["labels"]
    meta, text = gh.last_status(3)
    assert meta["state"] == "failed" and "机器人" in text


def test_bad_task_fails_without_running(show):
    gh = FakeGitHub([{"number": 4, "user": {"login": "minxu23"}, "body": "没有代码块"}])
    svc = FakeServices({})
    _queue(gh, svc).poll_once()
    assert rt.FAILED_LABEL in gh.issues[4]["labels"] and not svc.calls


def test_ignores_other_users_and_failed(show):
    task = _body({"type": "link", "url": "https://youtu.be/abc"})
    gh = FakeGitHub([
        {"number": 1, "user": {"login": "someone-else"}, "body": task},
        {"number": 2, "user": {"login": "minxu23"}, "body": task, "labels": [rt.TASK_LABEL, rt.FAILED_LABEL]},
    ])
    svc = FakeServices({})
    assert _queue(gh, svc).poll_once() == 0
    assert not svc.calls and not gh.comments


def test_busy_waits_and_says_so_once(show):
    gh = FakeGitHub([{"number": 5, "user": {"login": "minxu23"},
                      "body": _body({"type": "link", "url": "https://youtu.be/abc"})}])
    svc = FakeServices({
        "discover": (200, {"entries": [{"id": "abc"}], "summit_title": "x"}),
        "run_meeting": (429, {"error": "已经有 1 个任务在跑"}),
    })
    q = _queue(gh, svc)
    assert q.poll_once() == 0
    q._busy_until.clear()
    q.poll_once()
    assert gh.issues[5]["state"] == "open" and gh.issues[5]["labels"] == [rt.TASK_LABEL]
    waiting = [c for c in gh.comments.values() if '"waiting"' in c["body"]]
    assert len(waiting) == 1


def test_interrupted_task_marked_failed_on_start(show):
    gh = FakeGitHub([{"number": 9, "user": {"login": "minxu23"}, "labels": [rt.TASK_LABEL, rt.RUNNING_LABEL],
                      "body": _body({"type": "link", "url": "https://youtu.be/abc"})}])
    _queue(gh, FakeServices({})).poll_once()
    assert rt.FAILED_LABEL in gh.issues[9]["labels"]
    assert "重启" in gh.last_status(9)[1]


def test_check_task_limits_new_entries(show):
    gh = FakeGitHub([{"number": 11, "user": {"login": "minxu23"},
                      "body": _body({"type": "check", "subscriptions": ["量子位", "不存在的"], "max_new": 2})}])
    new = [{"id": f"e{i}", "publish_date": f"2026100{i}"} for i in range(1, 5)]
    svc = FakeServices({
        ("subscriptions", "podcast"): (200, []),
        ("subscriptions", "track"): (200, [{"id": "s1", "name": "量子位", "kind": "track",
                                            "folder": "/x/信息跟进/量子位"}]),
        ("check_subscription", "s1"): (200, {"error": None, "new_entries": new}),
        "track_run": (200, {"job_id": "t1"}),
        ("track_status", "t1"): (200, {"done": True, "error": None}),
    })
    _queue(gh, svc).poll_once()
    assert ("check_subscription", ("s1", {})) in svc.calls
    run = svc.body_of("track_run")
    assert run["selections"] == [{"sub_id": "s1", "entry_ids": ["e4", "e3"]}]   # 最新的两条
    _meta, text = gh.last_status(11)
    assert "处理了 2 条" in text and "还有 2 条" in text and "不存在的" in text
    assert gh.issues[11]["state"] == "closed"


def test_check_progress_has_overall_position():
    """检查好几个订阅：进度带 part/parts（第几个订阅、一共几个）；current/total 照旧只算当前订阅；
    换到下一个订阅时清掉上一个的条数。别的任务不带 part/parts。"""
    seen = []

    class P:
        def update(self, text, *, force=False, **extra):
            seen.append(dict(extra, text=text))

    status = {"m1": iter([(200, {"done": False, "stage": "speech", "current": 1, "total": 1,
                                 "log": ["  正在整理演讲稿：第一集"]}), (200, {"done": True})]),
              "m2": iter([(200, {"done": False, "stage": "speech", "current": 1, "total": 2,
                                 "log": ["[1/2] 整理演讲稿：甲"]}),
                          (200, {"done": False, "stage": "summary", "current": 2, "total": 2,
                                 "log": ["[2/2] 写小结：乙"]}), (200, {"done": True})])}
    svc = FakeServices({
        ("subscriptions", "podcast"): (200, [{"id": "p1", "name": "Huberman Lab", "kind": "podcast"},
                                             {"id": "p2", "name": "a16z", "kind": "podcast"},
                                             {"id": "p3", "name": "硅谷101", "kind": "podcast"}]),
        ("subscriptions", "track"): (200, []),
        ("check_subscription", "p1"): (200, {"new_entries": [{"id": "a"}]}),
        ("check_subscription", "p2"): (200, {"new_entries": [{"id": "b"}, {"id": "c"}]}),
        ("check_subscription", "p3"): (200, {"new_entries": []}),
        ("update_podcast", "p1"): (200, {"job_id": "m1"}),
        ("update_podcast", "p2"): (200, {"job_id": "m2"}),
    })
    real = svc.__getattr__

    class S:   # meeting_status 按次取（同一个任务先在跑、后做完），别的方法照 svc
        def __getattr__(self, name):
            if name == "meeting_status":
                return lambda job_id: next(status[job_id])
            return real(name)

    task = {"type": "check", "subscriptions": ["Huberman Lab", "不存在的", "a16z", "硅谷101"], "max_new": 3}
    rt.Runner(S(), P(), sleep=lambda s: None).run(task)
    pos = [(e.get("subject"), e.get("part"), e.get("parts"), e.get("current"), e.get("total")) for e in seen]
    assert pos == [
        ("Huberman Lab", 1, 4, 0, 0),    # 开始检查第 1 个
        ("Huberman Lab", 1, 4, 1, 1),    # 第 1 个订阅的第 1/1 条
        ("a16z", 3, 4, 0, 0),            # 第 2 个没有这个订阅，跳过；第 3 个开始，条数清零
        ("a16z", 3, 4, 1, 2),
        ("a16z", 3, 4, 2, 2),
        ("硅谷101", 4, 4, 0, 0),
    ]
    assert seen[3]["text"] == "「a16z」第 1/2 条：整理演讲稿：甲", "text 照旧"
    assert seen[3]["step"] == "整理演讲稿" and seen[3]["item"] == "甲"

    # 别的任务（处理链接）不带 part/parts
    seen.clear()
    calls = iter([(200, {"done": False, "stage": "subtitle", "current": 2, "total": 18}), (200, {"done": True})])
    rt.Runner(None, P(), sleep=lambda s: None)._wait(lambda: next(calls), "处理")
    assert "part" not in seen[0] and "parts" not in seen[0]


def test_report_task_picks_relevant_notes(show):
    gh = FakeGitHub([{"number": 12, "user": {"login": "minxu23"},
                      "body": _body({"type": "report", "topic": "机器人触觉"})}])
    cands = [{"path": "a.md", "relevance": 3}, {"path": "b.md", "relevance": 1}, {"path": "c.md", "relevance": 4}]
    svc = FakeServices({
        "notes_search": (200, {"job_id": "s1"}),
        ("notes_progress", "s1"): (200, {"done": True, "ok": True}),
        ("notes_result", "s1"): (200, {"candidates": cands}),
        "notes_run": (200, {"job_id": "r1"}),
        ("notes_progress", "r1"): (200, {"done": True, "ok": True,
                                         "result": {"report_path": os.path.join(os.environ["SPARK_VAULT"], "output", "报告.md")}}),
    })
    _queue(gh, svc).poll_once()
    assert svc.body_of("notes_search") == {"topic": "机器人触觉"}
    run = svc.body_of("notes_run")
    assert run["notes"] == ["a.md", "c.md"] and run["source"] == "topic"
    assert "output/报告.md" in gh.last_status(12)[1]


def test_modes_and_interval():
    assert rt.mode() == "" and rt.enabled() is False
    settings.save({"sync": {"github_repo": "git@github.com:minxu23/spark-vault.git", "remote_tasks": "manual"}})
    assert rt.mode() == "manual" and rt.poll_minutes() == rt.DEFAULT_POLL_MINUTES
    settings.save({"sync": {"remote_tasks": "auto", "remote_tasks_minutes": "30"}})
    assert rt.mode() == "auto" and rt.poll_minutes() == 30
    for bad in ({"remote_tasks": "on"}, {"remote_tasks_minutes": "1"}):
        with pytest.raises(settings.SettingsError):
            settings.save({"sync": bad})


def test_mode_off_without_github_repo():
    settings.save({"sync": {"github_repo": "https://gitlab.com/a/b", "remote_tasks": "auto"}})
    assert rt.mode() == ""


def test_trigger_explains_why_not(monkeypatch):
    monkeypatch.delenv("SPARK_GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(rt.keys, "read_key_file", lambda provider: "")
    assert "打开" in rt.trigger()
    settings.save({"sync": {"github_repo": "git@github.com:minxu23/spark-vault.git", "remote_tasks": "manual"}})
    assert "令牌" in rt.trigger()


def test_api_sync_tasks_rejects_when_off():
    from werkzeug.test import Client
    import spark
    r = Client(spark.application).post("/api/sync/tasks")
    assert r.status_code == 400 and "打开" in r.get_json()["error"]


def test_github_errors_do_not_leak_token(monkeypatch):
    import urllib.error

    def opener(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    gh = rt.GitHub("minxu23/spark-vault", "secret-token-123", opener=opener)
    with pytest.raises(rt.TaskError) as e:
        gh.me()
    assert "secret-token-123" not in str(e.value) and "401" in str(e.value)


# ---------------------------------------------------------------- 存进笔记库（手机生成的复盘、报告）

@pytest.mark.parametrize("path", ["Spark/a.md", "output/../x.md", "output/a.txt", "/output/a.md",
                                  "output/.cache/a.md", "output/a\\b.md", "output//a.md", "output/a\n.md"])
def test_save_rejects_bad_paths(show, path):
    with pytest.raises(rt.TaskError, match="path"):
        rt.parse_task({"type": "save", "path": path, "content": "x"})


def test_save_rejects_empty_or_huge_content(show):
    for content in ("", " ", "x" * (rt.MAX_SAVE_CHARS + 1)):
        with pytest.raises(rt.TaskError, match="content"):
            rt.parse_task({"type": "save", "path": "output/复盘/a.md", "content": content})


def test_save_writes_then_dedupes(show):
    v = os.environ["SPARK_VAULT"]
    t = rt.parse_task({"type": "save", "path": "output/RSI/技术洞察报告_RSI_20261103.md", "content": "# 报告\n"})
    assert "存进了笔记库" in rt.save_file(t)
    with open(os.path.join(v, "output", "RSI", "技术洞察报告_RSI_20261103.md"), encoding="utf-8") as f:
        assert f.read() == "# 报告\n"
    assert "已经有了" in rt.save_file(t)                    # 同一份再交一次：不重复存
    t2 = dict(t, content="# 另一份\n")
    assert "_2.md" in rt.save_file(t2)                      # 同名不同内容：另存
    assert os.path.exists(os.path.join(v, "output", "RSI", "技术洞察报告_RSI_20261103_2.md"))


def test_save_task_runs_through_runner(show):
    t = rt.parse(_body({"type": "save", "path": "output/复盘/复盘_阅读_1.md", "content": "# 阅读复盘\n"}))
    out = rt.Runner(lambda *a: (500, None), None).run(t)
    assert "output/复盘/复盘_阅读_1.md" in out


# ---------------------------------------------------------------- 剪藏（手机上分享进来的文章）

def _clip(title, clipped, tags, tldr="一句话"):
    return ("---\ntitle: " + json.dumps(title, ensure_ascii=False) + "\nsource: \"新智元\"\nclipped: " + clipped
            + "\ntags: " + json.dumps(tags, ensure_ascii=False) + "\ntldr: " + json.dumps(tldr, ensure_ascii=False)
            + "\n---\n\n# " + title + "\n\n![](attachments/0123456789abcdef.png)\n")


def test_clip_save_accepts_clip_paths_and_checks_images(show):
    t = rt.parse_task({"type": "save", "path": "Spark/剪藏/20261103_文章.md", "content": "x",
                       "images": {"Spark/剪藏/attachments/0123456789abcdef.png": "https://mmbiz.qpic.cn/a/640"}, "replace": True})
    assert t["replace"] and len(t["images"]) == 1
    for bad in ({"Spark/剪藏/attachments/../x.png": "https://a/b"}, {"Spark/剪藏/attachments/0123456789abcdef.png": "file:///etc"},
                {"output/x.png": "https://a/b"}):
        with pytest.raises(rt.TaskError, match="images"):
            rt.parse_task({"type": "save", "path": "Spark/剪藏/20261103_文章.md", "content": "x", "images": bad})
    for path in ("Spark/剪藏/索引.md", "Spark/剪藏/sub/a.md", "Spark/剪藏/.a.md"):
        with pytest.raises(rt.TaskError, match="path"):
            rt.parse_task({"type": "save", "path": path, "content": "x"})


def test_clip_save_overwrites_downloads_images_and_rebuilds_index(show, monkeypatch):
    from core import clips, sources
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, timeout=20, max_bytes=0: got.append(url) or b"PNG")
    v = os.environ["SPARK_VAULT"]
    img = {"Spark/剪藏/attachments/0123456789abcdef.png": "https://mmbiz.qpic.cn/a/640"}
    for content in (_clip("文章一", "2026-11-02", ["具身智能"]), _clip("文章一", "2026-11-02", ["具身智能", "触觉"], "补写的摘要")):
        out = rt.save_file(rt.parse_task({"type": "save", "path": "Spark/剪藏/20261102_文章一.md", "content": content,
                                          "images": img, "replace": True}))
        assert "剪藏存进了笔记库" in out
    rt.save_file(rt.parse_task({"type": "save", "path": "Spark/剪藏/20261103_文章二.md",
                                "content": _clip("文章二", "2026-11-03", ["具身智能"]), "replace": True}))
    with open(os.path.join(v, "Spark", "剪藏", "20261102_文章一.md"), encoding="utf-8") as f:
        assert "补写的摘要" in f.read()                     # 同名覆盖，不另存 _2
    assert got == ["https://mmbiz.qpic.cn/a/640"]          # 已经有的图片不重复下
    with open(os.path.join(v, "Spark", "剪藏", "attachments", "0123456789abcdef.png"), "rb") as f:
        assert f.read() == b"PNG"
    with open(os.path.join(v, "Spark", "剪藏", clips.INDEX_NAME), encoding="utf-8") as f:
        index = f.read()
    assert "共 2 篇" in index and "## 具身智能（2）" in index and "## 其他" not in index
    assert index.index("文章二") < index.index("文章一")     # 新存的在前
    assert "[文章一](<20261102_文章一.md>)（新智元，2026-11-02 存）：补写的摘要" in index


def test_clip_index_puts_singletons_under_other():
    from core import clips
    text = clips.render_index([
        {"name": "a.md", "title": "A", "source": "", "clipped": "2026-11-01", "tags": ["x", "y"], "tldr": ""},
        {"name": "b.md", "title": "B", "source": "s", "clipped": "2026-11-02", "tags": ["x"], "tldr": "t"},
        {"name": "c.md", "title": "C", "source": "s", "clipped": "2026-11-03", "tags": ["z"], "tldr": ""},
    ])
    assert "## x（2）" in text and "## 其他（1）" in text and "## y" not in text


# ---------------------------------------------------------------- 手机上删复盘：移进废纸篓

@pytest.mark.parametrize("path", ["output/RSI/报告.md", "output/复盘/../a.md", "output/复盘/sub/a.md",
                                  "output/复盘/a.txt", "Spark/剪藏/索引.md", "Spark/剪藏/sub/a.md",
                                  "Spark/剪藏/.a.md", "output/复盘/.a.md"])
def test_delete_only_reviews_and_clips(show, path):
    with pytest.raises(rt.TaskError, match="复盘"):
        rt.parse_task({"type": "delete", "path": path})


def test_delete_moves_review_to_trash(show, tmp_path, monkeypatch):
    v = os.environ["SPARK_VAULT"]
    trash = tmp_path / "Trash"
    monkeypatch.setattr(rt, "trash_dir", lambda: str(trash))
    review = os.path.join(v, "output", "复盘", "复盘_阅读_1.md")
    os.makedirs(os.path.dirname(review))
    for _ in range(2):
        with open(review, "w", encoding="utf-8") as f:
            f.write("# 阅读复盘\n")
        t = rt.parse(_body({"type": "delete", "path": "output/复盘/复盘_阅读_1.md"}))
        assert "废纸篓" in rt.Runner(lambda *a: (500, None), None).run(t)
        assert not os.path.exists(review)
    # 同名的第二次不覆盖废纸篓里的第一份
    assert sorted(os.listdir(trash)) == ["复盘_阅读_1 2.md", "复盘_阅读_1.md"]
    assert "已经没有了" in rt.delete_file(t)


def test_delete_clip_moves_to_trash_and_rewrites_index(show, tmp_path, monkeypatch):
    v = os.environ["SPARK_VAULT"]
    trash = tmp_path / "Trash"
    monkeypatch.setattr(rt, "trash_dir", lambda: str(trash))
    d = os.path.join(v, "Spark", "剪藏")
    os.makedirs(d)
    for name, title in [("20261101_甲.md", "甲"), ("20261102_乙.md", "乙")]:
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            f.write(f"---\ntitle: {title}\nclipped: 2026-11-01\ntags: [x]\n---\n\n# {title}\n")
    t = rt.parse(_body({"type": "delete", "path": "Spark/剪藏/20261101_甲.md"}))
    assert "废纸篓" in rt.Runner(lambda *a: (500, None), None).run(t)
    assert os.listdir(trash) == ["20261101_甲.md"]
    index = open(os.path.join(d, "索引.md"), encoding="utf-8").read()
    assert "乙" in index and "甲" not in index


@pytest.mark.parametrize("path", ["Spark/信息跟进/简报/20261101_简报.md", "Spark/信息跟进/AI Insider/AI Insider.md",
                                  "Spark/信息跟进/AI Insider/sub/a.md", "Spark/信息跟进/AI Insider/.a.md",
                                  "Spark/信息跟进/a.md", "Spark/信息跟进/AI Insider/../x/a.md"])
def test_delete_feed_rejects_brief_overview_and_nested(show, path):
    with pytest.raises(rt.TaskError):
        rt.parse_task({"type": "delete", "path": path})


def test_delete_feed_article_moves_to_trash_and_marks_ledger(show, tmp_path, monkeypatch):
    """信息文章删掉：文件进（测试的）废纸篓，墓碑照旧记在剪藏的 .edits.json，处理记录里标成删掉了。"""
    from core import clips
    monkeypatch.setenv(settings.SETTINGS_ENV, str(tmp_path / "settings" / "settings.json"))
    v = os.environ["SPARK_VAULT"]
    trash = tmp_path / "Trash"
    monkeypatch.setattr(rt, "trash_dir", lambda: str(trash))
    d = os.path.join(v, "Spark", "信息跟进", "AI Insider")
    os.makedirs(d)
    with open(os.path.join(d, "20261101_A.md"), "w", encoding="utf-8") as f:
        f.write("# A\n\n## 小结\n\n一句话\n\n## 原文\n\n正文\n")
    with open(os.path.join(d, ".manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"entries": {"e1": {"entry": {"id": "e1", "title": "A"}, "ok": True, "error": None,
                                      "relative_path": "20261101_A.md", "summary": {"tldr": "一句话", "body": ""}}}}, f)
    rel = "Spark/信息跟进/AI Insider/20261101_A.md"
    t = rt.parse(_body({"type": "delete", "path": rel}))
    assert "废纸篓" in rt.Runner(lambda *a: (500, None), None).run(t)
    assert os.listdir(trash) == ["20261101_A.md"] and not os.path.exists(os.path.join(d, "20261101_A.md"))
    row = json.load(open(os.path.join(d, ".manifest.json"), encoding="utf-8"))["entries"]["e1"]
    assert row["deleted"] is True and row["ok"] is False and row["deleted_path"] == "20261101_A.md"
    assert clips.deleted_shas(os.path.realpath(v), rel), "墓碑记下了"
    assert not os.path.exists(os.path.join(v, "Spark", "信息跟进", "AI Insider", "索引.md")), "信息文章没有索引"
    assert "已经没有了" in rt.delete_file(t)


def test_noted_doc_from_phone_overwrites_only_the_version_it_started_from(show, tmp_path, monkeypatch):
    """手机上划线、批注过的整理稿：电脑上还是手机改之前那一版才覆盖；变过就不覆盖，手机版存进 note-conflicts/。"""
    import hashlib
    from core import vault
    root = vault.vault_root()
    rel = "Spark/Show/speech/20260110_第一期.md"
    full = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write("原文\n")
    base = hashlib.sha256("原文\n".encode()).hexdigest()
    monkeypatch.setattr(rt, "note_conflicts_dir", lambda: str(tmp_path / "conflicts"))
    with pytest.raises(rt.TaskError, match="base"):
        rt.parse_task({"type": "save", "path": rel, "content": "x", "replace": True})
    with pytest.raises(rt.TaskError, match="path"):
        rt.parse_task({"type": "save", "path": rel, "content": "x"})
    t = rt.parse_task({"type": "save", "path": rel, "content": "==原文==\n", "replace": True, "base": base})
    assert "存进了" in rt.save_file(t)
    assert open(full, encoding="utf-8").read() == "==原文==\n"
    # 电脑上又改过（比如重新生成），手机拿旧指纹发来的不覆盖
    with open(full, "w", encoding="utf-8") as f:
        f.write("重新生成\n")
    with pytest.raises(rt.TaskError, match="没覆盖"):
        rt.save_file(dict(t, content="手机版\n"))
    assert open(full, encoding="utf-8").read() == "重新生成\n"
    assert [p.read_text(encoding="utf-8") for p in (tmp_path / "conflicts").iterdir()] == ["手机版\n"]
    # 报告也一样：不再另存成 _2
    rel2 = "output/某报告.md"
    full2 = os.path.join(root, *rel2.split("/"))
    os.makedirs(os.path.dirname(full2), exist_ok=True)
    with open(full2, "w", encoding="utf-8") as f:
        f.write("报告\n")
    t2 = rt.parse_task({"type": "save", "path": rel2, "content": "==报告==\n", "replace": True,
                        "base": hashlib.sha256("报告\n".encode()).hexdigest()})
    rt.save_file(t2)
    assert open(full2, encoding="utf-8").read() == "==报告==\n" and not os.path.exists(full2[:-3] + "_2.md")


def test_clip_edit_from_phone_keeps_marks_made_on_the_mac(show, tmp_path, monkeypatch):
    """手机上改了一篇剪藏、电脑上同时也划了线：不互相盖掉，手机版存进 note-conflicts/；没带指纹的照旧直接覆盖。"""
    import hashlib
    from core import vault
    root = vault.vault_root()
    rel = "Spark/剪藏/20261110_一篇.md"
    full = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write("原文\n")
    base = hashlib.sha256("原文\n".encode()).hexdigest()
    monkeypatch.setattr(rt, "note_conflicts_dir", lambda: str(tmp_path / "conflicts"))
    monkeypatch.setattr(rt.clips, "download_images", lambda images, root="": (0, 0))
    t = rt.parse_task({"type": "save", "path": rel, "content": "==原文==\n", "replace": True, "base": base})
    assert t["base"] == base
    rt.save_file(t)
    assert open(full, encoding="utf-8").read() == "==原文==\n"
    with open(full, "w", encoding="utf-8") as f:
        f.write("Mac 上划的 ==线==\n")
    with pytest.raises(rt.TaskError, match="没覆盖"):
        rt.save_file(dict(t, content="手机版\n"))
    assert open(full, encoding="utf-8").read() == "Mac 上划的 ==线==\n"
    assert [p.read_text(encoding="utf-8") for p in (tmp_path / "conflicts").iterdir()] == ["手机版\n"]
    # 旧版 App 不带指纹：手机说了算
    rt.save_file(rt.parse_task({"type": "save", "path": rel, "content": "旧版 App\n", "replace": True}))
    assert open(full, encoding="utf-8").read() == "旧版 App\n"


# ---------------------------------------------------------------- 信息文章：手机交来的图、存、删、放回原处

FEED_DIR = "Spark/信息跟进/AI Insider"
FEED_REL = f"{FEED_DIR}/20261101_A.md"
FEED_KEY = f"{FEED_DIR}/attachments/0123456789abcdef.png"


def _feed_article(content="# A\n\n## 小结\n\n一句话\n\n## 原文\n\n正文\n", ledger=True):
    import hashlib
    from core import vault
    folder = os.path.join(vault.vault_root(), *FEED_DIR.split("/"))
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "20261101_A.md"), "w", encoding="utf-8") as f:
        f.write(content)
    if ledger:
        with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"entries": {"e1": {"entry": {"id": "e1", "title": "A"}, "ok": True, "error": None,
                                          "relative_path": "20261101_A.md", "summary": {"tldr": "一句话", "body": ""}}}}, f)
    return folder, hashlib.sha256(content.encode()).hexdigest()


def test_parse_images_task_only_inside_the_articles_own_folder(show):
    t = rt.parse_task({"type": "images", "path": FEED_REL, "images": {FEED_KEY: "https://img.example.com/1.png"}})
    assert t == {"type": "images", "path": FEED_REL, "images": {FEED_KEY: "https://img.example.com/1.png"}}
    clip = "Spark/剪藏/20261101_甲.md"
    assert rt.parse_task({"type": "images", "path": clip,
                          "images": {"Spark/剪藏/attachments/0123456789abcdef.png": "https://a/b"}})["path"] == clip
    for bad in ({"Spark/信息跟进/别的订阅/attachments/0123456789abcdef.png": "https://a/b"},
                {"Spark/剪藏/attachments/0123456789abcdef.png": "https://a/b"},
                {f"{FEED_DIR}/attachments/0123456789abcdef.svg": "https://a/b"},
                {f"{FEED_DIR}/attachments/../0123456789abcdef.png": "https://a/b"},
                {FEED_KEY: "http://"}, {FEED_KEY: "javascript:alert(1)"}, {FEED_KEY: 3}, ["x"], {}):
        with pytest.raises(rt.TaskError, match="images"):
            rt.parse_task({"type": "images", "path": FEED_REL, "images": bad})
    for path in ("Spark/信息跟进/简报/20261101_简报.md", "Spark/信息跟进/AI Insider/AI Insider.md", "output/a.md",
                 "Spark/信息跟进/AI Insider/../x/a.md", 3):
        with pytest.raises(rt.TaskError, match="path"):
            rt.parse_task({"type": "images", "path": path, "images": {FEED_KEY: "https://a/b"}})


def test_images_task_downloads_and_records_without_touching_article(show, monkeypatch):
    from core import clips, sources
    folder, _ = _feed_article("# A\n\n![](attachments/0123456789abcdef.png)\n")
    before = open(os.path.join(folder, "20261101_A.md"), "rb").read()
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, **kw: got.append(url) or b"PNG")
    t = rt.parse(_body({"type": "images", "path": FEED_REL, "images": {FEED_KEY: "https://img.example.com/1.png"}}))
    assert "图片下了 1 张" in rt.Runner(lambda *a: (500, None), None).run(t)
    assert open(os.path.join(folder, "attachments", "0123456789abcdef.png"), "rb").read() == b"PNG"
    assert open(os.path.join(folder, "20261101_A.md"), "rb").read() == before
    assert clips.load_image_sources(folder) == {"0123456789abcdef.png": "https://img.example.com/1.png"}
    assert "图片下了 0 张" in rt.save_images(t) and got == ["https://img.example.com/1.png"]   # 已经有的不重下
    gone = rt.parse_task({"type": "images", "path": f"{FEED_DIR}/20261102_B.md",
                          "images": {f"{FEED_DIR}/attachments/1111111111111111.jpg": "https://img.example.com/2.jpg"}})
    assert "已经没有这篇" in rt.save_images(gone) and len(got) == 1   # 电脑上没有这篇：不下
    assert not os.path.exists(os.path.join(folder, "attachments", "1111111111111111.jpg"))


def test_feed_save_needs_base_and_accepts_own_images(show, monkeypatch):
    """信息文章的存：照旧要 replace + base（不沿用剪藏「不带 base 直接覆盖」）；可以带这篇文件夹下的 images，写好后下图、记表。"""
    from core import clips, sources
    folder, base = _feed_article()
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, **kw: got.append(url) or b"PNG")
    img = {FEED_KEY: "https://img.example.com/1.png"}
    with pytest.raises(rt.TaskError, match="base"):
        rt.parse_task({"type": "save", "path": FEED_REL, "content": "x", "replace": True, "images": img})
    with pytest.raises(rt.TaskError, match="path"):
        rt.parse_task({"type": "save", "path": FEED_REL, "content": "x", "images": img})
    with pytest.raises(rt.TaskError, match="images"):
        rt.parse_task({"type": "save", "path": FEED_REL, "content": "x", "replace": True, "base": base,
                       "images": {"Spark/剪藏/attachments/0123456789abcdef.png": "https://a/b"}})
    old = rt.parse_task({"type": "save", "path": FEED_REL, "content": "==划线==\n", "replace": True, "base": base})
    assert "images" not in old   # 旧版手机的形状照收
    t = rt.parse_task({"type": "save", "path": FEED_REL, "content": "==划线==\n\n![](attachments/0123456789abcdef.png)\n",
                       "replace": True, "base": base, "images": img})
    out = rt.save_file(t)
    assert "存进了" in out and "图片下了 1 张" in out and got == ["https://img.example.com/1.png"]
    assert clips.load_image_sources(folder) == {"0123456789abcdef.png": "https://img.example.com/1.png"}
    # 电脑上又改过：不覆盖，也不下图
    got.clear()
    with open(os.path.join(folder, "20261101_A.md"), "w", encoding="utf-8") as f:
        f.write("电脑上又改了\n")
    monkeypatch.setattr(rt, "note_conflicts_dir", lambda: os.path.join(os.path.dirname(folder), ".conflicts"))
    other = {f"{FEED_DIR}/attachments/1111111111111111.jpg": "https://img.example.com/2.jpg"}
    with pytest.raises(rt.TaskError, match="没覆盖"):
        rt.save_file(dict(t, content="手机又改\n", images=other))
    assert got == [] and "1111111111111111.jpg" not in clips.load_image_sources(folder)


def test_save_downloads_images_outside_doc_lock(show, monkeypatch):
    """手机交来的存（信息文章、剪藏）：文档在 DOC_LOCK 里写，图片放开锁以后再下；下的时候别的线程拿得到锁、文档已经写好。"""
    import threading
    from core import clips, sources, vault
    folder, base = _feed_article()
    seen = []   # 每次下图：(别的线程能不能拿到锁, 文档是不是已经写好)

    def http_get(url, **kw):
        free = []
        t = threading.Thread(target=lambda: free.append(clips.DOC_LOCK.acquire(blocking=False)
                                                        and (clips.DOC_LOCK.release() or True)))
        t.start()
        t.join(2)
        written = [p for p in (os.path.join(folder, "20261101_A.md"),
                               os.path.join(vault.vault_root(), "Spark", "剪藏", "20261110_图.md"))
                   if os.path.exists(p) and "attachments/" in open(p, encoding="utf-8").read()]
        seen.append((free == [True], bool(written)))
        return b"PNG"
    monkeypatch.setattr(sources, "http_get", http_get)
    t = rt.parse_task({"type": "save", "path": FEED_REL, "content": "==划线==\n\n![](attachments/0123456789abcdef.png)\n",
                       "replace": True, "base": base, "images": {FEED_KEY: "https://img.example.com/1.png"}})
    assert "图片下了 1 张" in rt.save_file(t) and "_images_after_save" not in t
    clip_key = "Spark/剪藏/attachments/fedcba9876543210.png"
    c = rt.parse_task({"type": "save", "path": "Spark/剪藏/20261110_图.md", "replace": True,
                       "content": "---\nurl: \"https://example.com/a\"\n---\n\n![](attachments/fedcba9876543210.png)\n",
                       "images": {clip_key: "https://img.example.com/2.png"}})
    assert "图片下了 1 张" in rt.save_file(c)
    assert seen == [(True, True), (True, True)]
    assert clips.load_image_sources(os.path.join(vault.vault_root(), "Spark", "剪藏")) == \
        {"fedcba9876543210.png": "https://img.example.com/2.png"}


def test_save_records_image_sources_when_index_rebuild_fails(show, monkeypatch):
    """剪藏写好了、重写索引出错：任务照样报原来的错；图片原地址照样记进来源表（以后打开时补下）；
    临时键 _images_after_save 不留在任务上（不会跟着任务存进数据线的任务文件）；没下图。"""
    from core import clips, sources, vault
    got = []
    monkeypatch.setattr(sources, "http_get", lambda url, **kw: got.append(url) or b"PNG")

    def broken(*a, **kw):
        raise OSError("索引写不进去")
    monkeypatch.setattr(rt.clips, "rebuild_index", broken)
    key = "Spark/剪藏/attachments/fedcba9876543210.png"
    t = rt.parse_task({"type": "save", "path": "Spark/剪藏/20261110_图.md", "replace": True,
                       "content": "---\nurl: \"https://example.com/a\"\n---\n\n![](attachments/fedcba9876543210.png)\n",
                       "images": {key: "https://img.example.com/2.png"}})
    with pytest.raises(OSError, match="索引写不进去"):
        rt.save_file(t)
    assert "_images_after_save" not in t and got == []
    folder = os.path.join(vault.vault_root(), "Spark", "剪藏")
    assert os.path.exists(os.path.join(folder, "20261110_图.md"))
    assert clips.load_image_sources(folder) == {"fedcba9876543210.png": "https://img.example.com/2.png"}


def test_purge_images_follows_delete_rules_for_feed(show):
    t = rt.parse_task({"type": "purge_images", "path": FEED_REL, "images": [FEED_KEY]})
    assert t["images"] == [FEED_KEY]
    for bad in (["Spark/信息跟进/别的订阅/attachments/0123456789abcdef.png"], ["Spark/剪藏/attachments/0123456789abcdef.png"]):
        with pytest.raises(rt.TaskError, match="images"):
            rt.parse_task({"type": "purge_images", "path": FEED_REL, "images": bad})
    with pytest.raises(rt.TaskError, match="path"):
        rt.parse_task({"type": "purge_images", "path": "Spark/信息跟进/简报/20261101_简报.md", "images": []})


def _replay(rel, original, edited, restored, base_save):
    """删 → 晚到的存（删之前改的）→ 放回原处。返回每一步的结果和文件内容。"""
    import hashlib
    from core import vault
    full = os.path.join(vault.vault_root(), *rel.split("/"))
    base = hashlib.sha256(original.encode()).hexdigest()
    steps = []
    steps.append("废纸篓" in rt.delete_file(rt.parse_task({"type": "delete", "path": rel, "shas": [base]})))
    late = rt.parse_task(dict(base_save, type="save", path=rel, content=edited, replace=True, base=base, bases=[base]))
    try:
        steps.append(rt.save_file(late))
    except rt.TaskError as e:
        steps.append(e.kind)
    steps.append(os.path.exists(full))
    back = rt.parse_task(dict(base_save, type="save", path=rel, content=restored, replace=True, base=base, bases=[base],
                              restore=True))
    rt.save_file(back)
    steps.append(open(full, encoding="utf-8").read())
    return steps


def test_tombstone_replay_feed_same_as_clip(show, tmp_path, monkeypatch):
    """验收：删 → 晚到的存 → 放回原处，信息文章和剪藏结果一样；信息文章的处理记录跟着删掉、恢复。"""
    from core import feed_ledger, vault
    monkeypatch.setattr(rt, "trash_dir", lambda: str(tmp_path / "Trash"))
    original = "# A\n\n## 小结\n\n一句话\n\n## 原文\n\n正文\n"
    folder, _ = _feed_article(original)
    clip = "Spark/剪藏/20261101_A.md"
    os.makedirs(os.path.join(vault.vault_root(), "Spark", "剪藏"), exist_ok=True)
    with open(os.path.join(vault.vault_root(), *clip.split("/")), "w", encoding="utf-8") as f:
        f.write(original)
    edited, restored = original + "\n==晚到的划线==\n", original + "\n> 放回来的\n"
    feed = _replay(FEED_REL, original, edited, restored, {})
    assert feed_ledger.row_for(folder, "20261101_A.md")["ok"] is True, "放回原处后处理记录恢复"
    assert not feed_ledger.row_for(folder, "20261101_A.md").get("deleted")
    assert feed == _replay(clip, original, edited, restored, {}) == [True, "gone", False, restored]


def test_feed_restore_without_ledger_row_still_creates(show, tmp_path, monkeypatch):
    """处理记录里没有这一行（或者没有处理记录）：放回原处照样建文件，不报错。"""
    monkeypatch.setattr(rt, "trash_dir", lambda: str(tmp_path / "Trash"))
    folder, base = _feed_article(ledger=False)
    rt.delete_file(rt.parse_task({"type": "delete", "path": FEED_REL}))
    t = rt.parse_task({"type": "save", "path": FEED_REL, "content": "放回\n", "replace": True, "base": base, "restore": True})
    assert "存进了笔记库" in rt.save_file(t)
    assert open(os.path.join(folder, "20261101_A.md"), encoding="utf-8").read() == "放回\n"


def test_feed_restore_under_new_name_creates_and_revives_row(show, tmp_path, monkeypatch):
    """手机上换了名字放回一篇信息文章（原名字被占了）：任务不带 base、带 new + restore + restored_from。
    电脑收下：新名字下建文件，标着删掉了的那一行恢复成 ok、relative_path 是新名字"""
    from core import feed_ledger
    monkeypatch.setattr(rt, "trash_dir", lambda: str(tmp_path / "Trash"))
    folder, base = _feed_article()
    rt.delete_file(rt.parse_task({"type": "delete", "path": FEED_REL, "shas": [base]}))
    assert feed_ledger.row_for(folder, "20261101_A.md")["deleted"] is True
    new_rel = f"{FEED_DIR}/20261101_A 2.md"
    t = rt.parse_task({"type": "save", "path": new_rel, "content": "放回来的\n", "replace": True, "new": True,
                       "restore": True, "restored_from": FEED_REL, "edited_at": 1764500000000})
    assert t["feed_new"] is True and t["restored_from"] == FEED_REL and "base" not in t
    assert "存进了笔记库" in rt.save_file(t)
    assert open(os.path.join(folder, "20261101_A 2.md"), encoding="utf-8").read() == "放回来的\n"
    row = feed_ledger.row_for(folder, "20261101_A 2.md")
    assert row["ok"] is True and row["id"] == "e1" and row["relative_path"] == "20261101_A 2.md"
    assert not row.get("deleted") and "deleted_path" not in row
    # 别的订阅里的原路径不认
    t2 = rt.parse_task({"type": "save", "path": new_rel, "content": "x\n", "replace": True, "restore": True,
                        "restored_from": "Spark/信息跟进/别的/20261101_A.md"})
    assert "restored_from" not in t2


def test_feed_phone_generated_deleted_and_restored_before_upload(show, tmp_path, monkeypatch):
    """手机上生成的信息文章，电脑还没收到就删了又放回：原名字、不带 base（new + restore）。电脑上没有这个文件：照建；
    处理记录里没有这一行：不另造一行，结果里说清楚"""
    from core import feed_ledger, vault
    folder = os.path.join(vault.vault_root(), *FEED_DIR.split("/"))
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".manifest.json"), "w", encoding="utf-8") as f:   # 只有别的一篇
        json.dump({"entries": {"e9": {"entry": {"id": "e9"}, "ok": True, "relative_path": "20261030_别的.md"}}}, f)
    t = rt.parse_task({"type": "save", "path": FEED_REL, "content": "手机上生成的\n", "replace": True, "new": True,
                       "restore": True})
    out = rt.save_file(t)
    assert "存进了笔记库" in out and "没另造" in out
    assert open(os.path.join(folder, "20261101_A.md"), encoding="utf-8").read() == "手机上生成的\n"
    assert feed_ledger.row_for(folder, "20261101_A.md") is None
    assert list(json.load(open(os.path.join(folder, ".manifest.json"), encoding="utf-8"))["entries"]) == ["e9"]


def test_feed_new_save_never_overwrites_existing(show, monkeypatch):
    """不带 base 的信息文章存：电脑上已经有这个文件、内容不一样，绝不覆盖（手机这一版进 note-conflicts，任务失败）；
    一样的算做过。不带 new / restore 的照旧要 base"""
    folder, _ = _feed_article("电脑上的\n")
    monkeypatch.setattr(rt, "note_conflicts_dir", lambda: os.path.join(os.path.dirname(folder), ".conflicts"))
    for flags, kind in (({"restore": True}, "conflict"), ({"new": True}, "taken")):
        t = rt.parse_task(dict({"type": "save", "path": FEED_REL, "content": "手机的\n", "replace": True}, **flags))
        with pytest.raises(rt.TaskError) as e:
            rt.save_file(t)
        assert e.value.kind == kind
        assert open(os.path.join(folder, "20261101_A.md"), encoding="utf-8").read() == "电脑上的\n"
    same = rt.parse_task({"type": "save", "path": FEED_REL, "content": "电脑上的\n", "replace": True, "new": True})
    assert "已经是这一版" in rt.save_file(same)
    with pytest.raises(rt.TaskError, match="base"):
        rt.parse_task({"type": "save", "path": FEED_REL, "content": "手机的\n", "replace": True})

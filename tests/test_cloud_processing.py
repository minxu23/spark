"""云端第 6 批：公共订阅的处理（docs/云端第1步方案.md 第 8 节、第 10 节第 6 批、4.3 节）。

用假的订阅源、假的模型接口、假的转写接口（直接换掉发请求的函数）跑完整流程：
加订阅 → 检查 → 处理 → 公共库里出现笔记和处理记录。另核对：
- 格式跟个人版处理同一条内容的结果一致（同一份假源、假模型，个人版走自己的设置，对比两边的文件）；
- 4.3 节的替身（全局读取一调就记下并抛错）全程没有被调到；
- 不起任何子进程（git、xcrun、sips、claude、浏览器都在内）；不连 11434（conftest 挡住）；
- 后端、模型地址、转写地址不合规时，在发请求之前就被拒；
- 每次最多处理的条数生效；
- 停掉再启动：不重复处理已完成的，不留半个文件；
- YouTube 被拦的条目记成「等补取」，任务算成功；
- jobs 表的条数跟实际处理的对得上。

数据根目录、个人版的库都在 tmp_path。不联网，不碰 ~/.spark 和真实笔记库。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
import wave
from email.utils import formatdate

import pytest

from apps.summit import asr_backends, local_asr, pipeline, tracking
from cloud import db
from cloud.processing import policy, seam
from cloud.public import library
from cloud.public import subscriptions as public_subs
from cloud.worker import jobs, scheduler, spend
from core import keys as core_keys
from core import layout, llm_gate
from core import manifest as core_manifest
from core import output_layout
from core import paths as core_paths
from core import settings as core_settings
from core import sources
from core import subscriptions_store
from core import vault as core_vault

MODEL_KEY = "or-test-key-9d8c7b6a5f4e"
ASR_KEY = "asr-test-key-1a2b3c4d5e6f"
ASR_BASE = "https://asr.example.com/v1"
ENV = {policy.ENV_OPENROUTER_KEY: MODEL_KEY, policy.ENV_ASR_KEY: ASR_KEY}
FEED_URL = "https://news.example.com/feed.xml"
PODCAST_URL = "https://pod.example.com/rss"
YT_URL = "https://www.youtube.com/@demo/videos"

LLM_REPLY = "TLDR: 这是测试摘要\nTAGS: 测试, 云端\n- 要点一：测试内容\n- 要点二：更多内容\n- 要点三：还有一些"


# ---------------------------------------------------------------- 假的外部世界

def _paragraph(n: int, title: str) -> str:
    return (f"这是《{title}》的第 {n} 段正文。云端处理的测试内容需要足够长，才会被当成完整的正文，"
            f"而不是订阅源里的节选。这里再写一些句子，说明背景、方法和结论，让段落看起来像一篇真正的文章。")


def _article_html(title: str) -> str:
    return "".join(f"<p>{_paragraph(i, title)}</p>" for i in range(1, 7))


def _rss(channel: str, items: list[dict]) -> bytes:
    body = []
    for it in items:
        body.append(f"""<item><title>{it['title']}</title><link>{it['link']}</link><guid>{it['link']}</guid>
<pubDate>{it['date']}</pubDate><description>简介</description>
<content:encoded><![CDATA[{_article_html(it['title'])}]]></content:encoded></item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>
<title>{channel}</title><link>https://example.com/</link><language>zh-cn</language>
{''.join(body)}
</channel></rss>""".encode("utf-8")


def _items(prefix: str, host: str, n: int) -> list[dict]:
    base = 1764000000   # 2025-11 某天，按天往前排
    return [{"title": f"{prefix}{i}", "link": f"https://{host}/p/{i}",
             "date": formatdate(base - i * 86400, usegmt=True)} for i in range(1, n + 1)]


class _Resp(io.BytesIO):
    def __init__(self, data: bytes, url: str = ""):
        super().__init__(data)
        self._url = url

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeNet:
    """所有对外请求都落到这里：订阅源、文章页（core/sources._http_get）、模型（urllib.request.urlopen）、
    转写（asr_backends 的打开器）。记下每一次请求；不认识的地址直接报错。"""

    def __init__(self):
        self.feeds: dict[str, bytes] = {}
        self.pages: dict[str, bytes] = {}
        self.requests: list[tuple[str, str]] = []   # (种类, 地址)
        self.prompts: list[str] = []
        self.llm_keys: list[str] = []
        self.asr_keys: list[str] = []
        self.on_llm = None   # 每次模型调用前调一下（测试用来中途停下、模拟崩溃）
        self.lock = threading.Lock()

    def http_get(self, url, timeout=20, max_bytes=0, user_agent=""):
        with self.lock:
            self.requests.append(("get", url))
        if url in self.feeds:
            return self.feeds[url]
        if url in self.pages:
            return self.pages[url]
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)

    def urlopen(self, req, timeout=None, context=None, **kw):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        with self.lock:
            self.requests.append(("llm", url))
        if url != policy.OPENROUTER_API_BASE + "/chat/completions":
            raise AssertionError(f"模型请求发到了不该去的地址：{url}")
        body = json.loads(req.data.decode("utf-8"))
        prompt = body["messages"][0]["content"]
        prompt = prompt if isinstance(prompt, str) else json.dumps(prompt, ensure_ascii=False)
        with self.lock:
            self.prompts.append(prompt)
            self.llm_keys.append(req.get_header("Authorization") or "")
        if self.on_llm:
            self.on_llm(prompt)
        return _Resp(json.dumps({"choices": [{"message": {"content": LLM_REPLY}, "finish_reason": "stop"}]}).encode())

    def usage_open(self, req, timeout=None):
        """查用量（cloud/worker/spend._open）的替身：记下地址，回累计 0 美元。"""
        with self.lock:
            self.requests.append(("usage", req.full_url))
        if req.full_url != policy.USAGE_URL:
            raise AssertionError(f"查用量的请求发到了不该去的地址：{req.full_url}")
        return _Resp(json.dumps({"data": {"usage": 0, "usage_monthly": 0}}).encode())

    def asr_open(self, req, timeout=None):
        url = req.full_url
        with self.lock:
            self.requests.append(("asr", url))
            self.asr_keys.append(req.get_header("Authorization") or "")
        if not url.startswith(ASR_BASE):
            raise AssertionError(f"转写请求发到了不该去的地址：{url}")
        return _Resp(json.dumps({"text": "这是识别出来的中文内容。", "language": "zh",
                                 "segments": [{"start": 0.0, "end": 2.0, "text": "这是识别出来的中文内容。"},
                                              {"start": 2.0, "end": 4.0, "text": "云端转写的测试句子。"}]}).encode())


DEAD_PROXY = "http://127.0.0.1:9"   # 本机 discard 端口，没有服务在听：连上就被拒


def offline_child_env(env: dict) -> dict:
    """起真 worker 子进程用的环境：子进程里没有 conftest 的断网保险，这里把 urllib 的代理指到本机一个
    没人听的端口（HTTP、HTTPS 都是），并去掉 NO_PROXY。子进程里 urllib 发的请求（查用量、模型）都连不出去。
    这几条测试本身也不加订阅，worker 不会走到查用量那一步；这是第二道。"""
    out = {k: v for k, v in env.items() if k.lower() not in ("no_proxy", "all_proxy")}
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        out[name] = DEAD_PROXY
    return out


@pytest.fixture
def net(monkeypatch):
    fake = FakeNet()
    monkeypatch.setattr(sources, "_http_get", fake.http_get)
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(asr_backends._NO_REDIRECT_OPENER, "open", fake.asr_open)
    monkeypatch.setattr(spend, "_open", fake.usage_open)
    return fake


# ---------------------------------------------------------------- 4.3 节的替身、子进程

class GlobalRead(AssertionError):
    pass


GUARDED = [
    (core_paths, "spark_home"), (core_paths, "resolve"), (core_paths, "lock_dir"),
    (core_settings, "load"), (core_settings, "get"), (core_settings, "settings_path"),
    (core_settings, "load_with_status"), (core_settings, "youtube_cookies_file"),
    (core_settings, "youtube_cookies_path"), (core_settings, "pick"),
    (core_vault, "vault_root"), (core_vault, "default_output_dir"),
    (core_keys, "resolve"), (core_keys, "read_key_file"), (core_keys, "key_file_path"),
    (core_keys, "display_dir"), (core_keys, "source_of"),
    (subscriptions_store, "store_path"),
    (core_manifest, "lock_dir"),
    (llm_gate, "ollama_address"), (llm_gate, "default_target"),
    (asr_backends, "current_config"),
]


class Guards:
    def __init__(self):
        self.hits: list[str] = []
        self.spawned: list[str] = []


def install_guards(monkeypatch) -> Guards:
    """全局读取和子进程：一调就记下并抛错。抛的错可能被流程里宽的 except 吞掉，所以最后核对记下的列表。"""
    g = Guards()

    def stub(name):
        def f(*a, **k):
            g.hits.append(name)
            raise GlobalRead(f"读了全局：{name}")
        return f

    for mod, name in GUARDED:
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, stub(f"{mod.__name__}.{name}"))
    monkeypatch.setattr(subscriptions_store, "STORE_PATH", None)

    def no_spawn(*a, **k):
        cmd = a[0] if a else k.get("args")
        g.spawned.append(str(cmd))
        raise AssertionError(f"起了子进程：{cmd}")

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, no_spawn)
    monkeypatch.setattr(os, "system", no_spawn)
    for name in ("posix_spawn", "posix_spawnp", "fork", "execv", "execve", "execvp"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, no_spawn)
    return g


# ---------------------------------------------------------------- 公共库、配置

def make_policy(asr: bool = False) -> policy.Policy:
    return policy.build(model="test/model-a", asr_api_base=ASR_BASE if asr else "",
                        asr_model="whisper-test" if asr else "", env=ENV)


@pytest.fixture
def data_root(tmp_path):
    root = tmp_path / "cloud-data"
    root.mkdir()
    return root


def make_worker(data_root, *, max_items=5, asr=False, stop=None) -> scheduler.Worker:
    st = scheduler.Settings(data_root=str(data_root), policy=make_policy(asr), max_items=max_items, check_interval=60)
    return scheduler.Worker(st, stop=stop)


def add_sub(data_root, url, name, kind, source_type="rss") -> dict:
    lib = library.locate(str(data_root))
    library.ensure(lib)
    return public_subs.add(lib, url=url, name=name, kind=kind, source_type=source_type)


def all_files(root) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        for f in filenames:
            out.append(os.path.relpath(os.path.join(dirpath, f), root))
    return sorted(out)


def note_files(folder) -> list[str]:
    return sorted(f for f in all_files(folder) if f.endswith(".md") and not f.startswith(".cache"))


def job_rows(data_root) -> list[dict]:
    conn = db.open_db(str(data_root))
    try:
        return jobs.recent(conn, 100)
    finally:
        conn.close()


# ---------------------------------------------------------------- 完整流程

def test_完整流程_信息订阅_加订阅_检查_处理_出笔记和处理记录(data_root, net, monkeypatch):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 3))
    sub = add_sub(data_root, FEED_URL, "测试资讯", "track")
    lib = library.locate(str(data_root))
    assert sub["folder"] == os.path.join(lib.spark_dir, layout.TRACK_DIRNAME, "测试资讯")
    g = install_guards(monkeypatch)

    rows = make_worker(data_root).run_once()

    assert g.hits == [] and g.spawned == []
    assert len(rows) == 1 and rows[0]["status"] == "ok", rows
    notes = note_files(sub["folder"])
    assert len(notes) == 3
    m = core_manifest.load(sub["folder"])
    assert sum(1 for r in m["entries"].values() if r.get("ok")) == 3
    assert (rows[0]["found"], rows[0]["selected"], rows[0]["processed"], rows[0]["failed"]) == (3, 3, 3, 0)
    # 公共库是分层的新布局；订阅列表在数据目录里；没写到 ~/.spark 或别处
    assert layout.is_layered(lib.spark_dir) and output_layout.is_new_layout(lib.vault_root)
    assert os.path.isfile(lib.subscriptions_path)
    assert public_subs.list_all(lib)[0]["last_checked_at"]
    # 模型只发到 OpenRouter 官方地址，带的是给的钥匙；没连过转写
    assert net.prompts and set(net.llm_keys) == {f"Bearer {MODEL_KEY}"}
    assert not [r for r in net.requests if r[0] == "asr"]


def test_完整流程_播客订阅(data_root, net, monkeypatch):
    net.feeds[PODCAST_URL] = _rss("测试播客", _items("播客单集", "pod.example.com", 2))
    sub = add_sub(data_root, PODCAST_URL, "测试播客", "podcast")
    lib = library.locate(str(data_root))
    assert sub["folder"] == os.path.join(lib.spark_dir, layout.SERIES_DIR, "测试播客")
    g = install_guards(monkeypatch)

    rows = make_worker(data_root).run_once()

    assert g.hits == [] and g.spawned == []
    assert rows[0]["status"] == "ok", rows
    m = core_manifest.load(sub["folder"])
    ok = [r for r in m["entries"].values() if r.get("ok")]
    assert len(ok) == 2 and rows[0]["processed"] == 2
    assert m.get("content_type") == "series"
    for r in ok:
        assert os.path.isfile(os.path.join(sub["folder"], r["relative_path"]))


# ---------------------------------------------------------------- 跟个人版对比

def _normalize(text: str) -> str:
    text = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:?\d{2}|Z)?", "<时刻>", text)
    text = re.sub(r"\b\d{2}:\d{2}(?::\d{2})?\b", "<时:分>", text)
    return text


def _snapshot(folder: str) -> dict:
    """文件夹里除缓存以外的文件：相对路径 → 规整后的内容。处理记录按 JSON 读，去掉更新时间。"""
    out = {}
    for rel in all_files(folder):
        if rel.startswith(".cache") or rel.startswith("logs/"):
            continue
        with open(os.path.join(folder, rel), encoding="utf-8") as f:
            text = f.read()
        if rel == core_manifest.NAME:
            data = json.loads(text)
            for row in data.get("entries", {}).values():
                row.pop("updated_at", None)
            text = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1)
        out[rel] = _normalize(text)
    return out


def _personal_vault(tmp_path):
    vault = tmp_path / "personal-vault"
    spark = vault / "Spark"
    for d in library.VAULT_TOP_DIRS:
        (spark / d).mkdir(parents=True)
    (spark / "报告" / output_layout.LAYOUT_MARKER).write_text(json.dumps(output_layout.marker_content()), "utf-8")
    return str(spark)


def test_信息订阅_格式跟个人版一致(data_root, net, monkeypatch, tmp_path):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 2))
    llm = make_policy().model.llm()

    # 个人版：订阅存在 $SPARK_HOME（conftest 指到临时目录），走自己的设置，调 run_batch（新内容页的「抓取」）
    personal_spark = _personal_vault(tmp_path)
    psub = subscriptions_store.add(url=FEED_URL, name="测试资讯", category="未分类", output_dir=personal_spark,
                                   source_type="rss")
    new = tracking.find_new(psub, tracking.list_entries(psub)["entries"])
    tracking.run_batch([(psub, [e["id"] for e in new])], output_dir=personal_spark, llm=llm, make_brief=False)
    personal_prompts = list(net.prompts)
    net.prompts.clear()

    # 云端
    sub = add_sub(data_root, FEED_URL, "测试资讯", "track")
    g = install_guards(monkeypatch)
    rows = make_worker(data_root).run_once()
    assert g.hits == [] and rows[0]["processed"] == 2

    assert sorted(net.prompts) == sorted(personal_prompts)
    mine, theirs = _snapshot(sub["folder"]), _snapshot(psub["folder"])
    assert sorted(mine) == sorted(theirs)
    assert len([r for r in mine if r.endswith(".md")]) == 2
    for rel in mine:
        assert mine[rel] == theirs[rel], rel
    assert os.path.relpath(sub["folder"], library.locate(str(data_root)).spark_dir) == \
        os.path.relpath(psub["folder"], personal_spark)


def test_播客订阅_格式跟个人版一致(data_root, net, monkeypatch, tmp_path):
    net.feeds[PODCAST_URL] = _rss("测试播客", _items("播客单集", "pod.example.com", 2))
    llm = make_policy().model.llm()

    # 个人版：跟「更新」播客订阅同一套参数（subscription_run.update_podcast + meeting_run 的默认值）
    personal_spark = _personal_vault(tmp_path)
    psub = subscriptions_store.add(url=PODCAST_URL, name="测试播客", category="未分类", output_dir=personal_spark,
                                   source_type="rss", kind="podcast")
    entries = tracking.podcast_entries(psub)["entries"]
    new = tracking.find_new(psub, entries, only_newer=True)
    order = {e["id"]: i for i, e in enumerate(entries)}
    new.sort(key=lambda e: order.get(e["id"], 0))
    new = [{**{k: v for k, v in e.items() if k != "last_error"}, "session_type_override": "discussion"} for e in new]
    pipeline.process_job(
        summit_title=os.path.basename(psub["folder"]), source_url=PODCAST_URL, entries=new,
        output_base_dir=os.path.dirname(psub["folder"]), backend=llm["backend"], api_key=llm["api_key"],
        model=llm["model"], api_base=llm["api_base"], overall_model="", lang_prefs=["en"], do_summary=True,
        do_overall_summary=True, do_speaker_label=True, do_speech_script=True, speech_lang_mode="bilingual",
        skip_existing=True, content_type="series", summary_length="medium", index_title="测试播客", host_name="")
    personal_prompts = list(net.prompts)
    net.prompts.clear()

    sub = add_sub(data_root, PODCAST_URL, "测试播客", "podcast")
    g = install_guards(monkeypatch)
    rows = make_worker(data_root).run_once()
    assert g.hits == [] and rows[0]["processed"] == 2

    assert sorted(net.prompts) == sorted(personal_prompts)
    mine, theirs = _snapshot(sub["folder"]), _snapshot(psub["folder"])
    assert sorted(mine) == sorted(theirs)
    for rel in mine:
        assert mine[rel] == theirs[rel], rel


# ---------------------------------------------------------------- 不合规的配置：发请求之前就拒

@pytest.mark.parametrize("backend, base", [
    ("ollama", policy.OPENROUTER_API_BASE),
    ("openai_compatible", policy.OPENROUTER_API_BASE),
    ("cli", policy.OPENROUTER_API_BASE),
    ("openrouter", "http://127.0.0.1:11434/v1"),
    ("openrouter", "https://openrouter.ai.evil.example/api/v1"),
    ("openrouter", "http://openrouter.ai/api/v1"),
    ("openrouter", ""),
])
def test_模型后端或地址不合规_处理前就拒_一个请求都没发(data_root, net, monkeypatch, backend, base):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 2))
    sub = add_sub(data_root, FEED_URL, "测试资讯", "track")
    good = make_policy()
    bad = policy.Policy(model=policy.ModelConfig(backend=backend, api_base=base, model="m", overall_model="",
                                                 api_key=MODEL_KEY), asr=good.asr)
    lib = library.locate(str(data_root))
    with pytest.raises(policy.PolicyError):
        seam.process(lib, sub, bad, max_items=5)
    with pytest.raises(policy.PolicyError):
        scheduler.Worker(scheduler.Settings(data_root=str(data_root), policy=bad, max_items=5, check_interval=60))
    assert net.requests == []


@pytest.mark.parametrize("base", [
    "http://asr.example.com/v1", "https://127.0.0.1/v1", "https://[::1]/v1", "https://10.0.0.5/v1",
    "https://localhost/v1", "https://asr.local/v1", "https://asr.internal/v1", "https://asr/v1",
    "https://user:pw@asr.example.com/v1", "https://asr.example.com/v1?x=1", "https://169.254.169.254/v1",
    "https://127.1/v1", "https://0x7f.1/v1", "https://0177.0.0.1/v1", "https://169.254.43518/v1",
    "https://2130706433/v1",
])
def test_转写地址不合规_核对函数拒_组配置时一律忽略(base):
    # Spark Cloud 暂不支持转写（2026-12-03 改）：build 不再核对转写地址，一律交出 ASR_OFF；
    # 核对函数留给以后打开转写时用，照样拒
    with pytest.raises(policy.PolicyError):
        policy.check_asr_url(base)
    assert policy.build(model="m", asr_api_base=base, asr_model="w", env=ENV).asr == policy.ASR_OFF


def test_转写后端不合规_交出去之前再核一遍就拒(data_root, net):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 2))
    sub = add_sub(data_root, FEED_URL, "测试资讯", "track")
    good = make_policy(asr=True)
    for asr in (policy.ASRSettings(backend="asr_server", api_base=ASR_BASE, model="w", api_key=ASR_KEY),
                policy.ASRSettings(backend="openai_audio", api_base="https://127.0.0.1:9000", model="w", api_key=ASR_KEY),
                policy.ASRSettings(backend="openai_audio", api_base=ASR_BASE, model="w", api_key="")):
        bad = policy.Policy(model=good.model, asr=asr)
        with pytest.raises(policy.PolicyError):
            seam.process(library.locate(str(data_root)), sub, bad, max_items=5)
    assert net.requests == []


def test_缺钥匙_组配置时就拒_报错里没有本机钥匙目录(monkeypatch):
    with pytest.raises(policy.PolicyError) as e:
        policy.build(model="m", env={})
    assert policy.ENV_OPENROUTER_KEY in str(e.value) and ".spark" not in str(e.value)
    # 转写钥匙缺了也不拒：转写一律关着（2026-12-03 改）
    assert policy.build(model="m", asr_api_base=ASR_BASE, asr_model="w",
                        env={policy.ENV_OPENROUTER_KEY: MODEL_KEY}).asr == policy.ASR_OFF
    with pytest.raises(policy.PolicyError):
        policy.build(model="m", env={policy.ENV_OPENROUTER_KEY: "abc\ndef"})
    with pytest.raises(policy.PolicyError):
        policy.build(model="", env=ENV)


def test_官方地址跟core_llm一致_闸门不读设置(monkeypatch):
    from core import llm as core_llm
    assert policy.OPENROUTER_API_BASE == core_llm.OPENROUTER_API_BASE
    install_guards(monkeypatch)
    assert llm_gate.gate_key("openrouter", policy.OPENROUTER_API_BASE) is None


def test_钥匙不进repr(monkeypatch):
    p = make_policy(asr=True)
    assert MODEL_KEY not in repr(p) and ASR_KEY not in repr(p)
    assert MODEL_KEY not in repr(seam.asr_config(p.asr)) and ASR_KEY not in repr(seam.asr_config(p.asr))


# ---------------------------------------------------------------- 每次最多处理几条

def test_一次最多处理的条数生效_新的先做_下一轮接着做(data_root, net, monkeypatch):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 5))
    sub = add_sub(data_root, FEED_URL, "测试资讯", "track")
    install_guards(monkeypatch)

    rows = make_worker(data_root, max_items=2).run_once()
    assert (rows[0]["found"], rows[0]["selected"], rows[0]["processed"]) == (5, 2, 2)
    titles = {r["entry"]["title"] for r in core_manifest.load(sub["folder"])["entries"].values() if r.get("ok")}
    assert titles == {"资讯条目1", "资讯条目2"}   # 发表时间最近的两条

    rows = make_worker(data_root, max_items=2).run_once()
    assert (rows[0]["found"], rows[0]["selected"], rows[0]["processed"]) == (3, 2, 2)
    assert len(note_files(sub["folder"])) == 4


# ---------------------------------------------------------------- 停掉再启动

def _temp_leftovers(root) -> list[str]:
    return [f for f in all_files(root) if f.endswith(".tmp")]


def test_处理到一半停掉_再启动_不重复处理_不留半个文件(data_root, net, monkeypatch):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 4))
    sub = add_sub(data_root, FEED_URL, "测试资讯", "track")
    install_guards(monkeypatch)
    stop = threading.Event()
    net.on_llm = lambda prompt: stop.set()   # 第一条的模型调用一发出去就点停止：这一条做完，后面的不做

    rows = make_worker(data_root, stop=stop).run_once()
    assert rows[0]["status"] == "stopped" and rows[0]["processed"] == 1
    assert len(note_files(sub["folder"])) == 1
    first_calls = len(net.prompts)

    net.on_llm = None
    rows = make_worker(data_root).run_once()   # 重新启动
    assert rows[0]["status"] == "ok" and (rows[0]["found"], rows[0]["processed"]) == (3, 3)
    assert len(note_files(sub["folder"])) == 4
    # 已完成的那一条没有再调模型：每条一次
    assert len(net.prompts) == first_calls + 3
    # 每篇的模型调用里都带着它的标题：四篇各一次，第一篇没有重做
    for i in range(1, 5):
        assert sum(f"资讯条目{i}" in p for p in net.prompts) == 1, i
    assert _temp_leftovers(library.locate(str(data_root)).root) == []


class Crash(BaseException):
    """模拟进程被杀：不是 Exception，处理代码不会接住它。"""


def test_处理中崩掉_再启动_没收尾的任务记成中断_那一条没留文件_只重做那一条(data_root, net, monkeypatch):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 3))
    sub = add_sub(data_root, FEED_URL, "测试资讯", "track")
    install_guards(monkeypatch)
    calls = {"n": 0}

    def crash_on_second(prompt):
        calls["n"] += 1
        if calls["n"] == 2:
            raise Crash()

    net.on_llm = crash_on_second
    with pytest.raises(Crash):
        make_worker(data_root).run_once()
    assert len(note_files(sub["folder"])) == 1   # 第二条正在调模型时崩了：没写文件
    m = core_manifest.load(sub["folder"])
    assert sum(1 for r in m["entries"].values() if r.get("ok")) == 1
    assert _temp_leftovers(library.locate(str(data_root)).root) == []
    assert job_rows(data_root)[0]["status"] == "running"

    net.on_llm = None
    before = len(net.prompts)
    rows = make_worker(data_root).run_once()
    assert rows[0]["processed"] == 2 and len(net.prompts) == before + 2
    statuses = sorted(r["status"] for r in job_rows(data_root))
    assert statuses == ["interrupted", "ok"]
    assert len(note_files(sub["folder"])) == 3


def test_同一个数据目录同时只能一个处理者(data_root, net):
    lib = library.locate(str(data_root))
    library.ensure(lib)
    with scheduler.processing_lock(lib):
        with pytest.raises(scheduler.Busy):
            make_worker(data_root).run_once()


# ---------------------------------------------------------------- YouTube

class FakeYDL:
    def __init__(self, world, opts):
        self.world, self.opts = world, opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        self.world.ydl_calls.append((url, download, dict(self.opts)))
        if self.world.blocked:
            raise RuntimeError("ERROR: [youtube] abc: Sign in to confirm you're not a bot")
        if download:
            tmpl = self.opts["outtmpl"]
            with open(tmpl.replace("%(ext)s", "m4a"), "wb") as f:
                f.write(b"fake-audio")
            return {"id": url[-11:], "title": "无字幕视频", "duration": 4, "description": ""}
        return {"id": url[-11:], "title": "无字幕视频", "subtitles": {}, "automatic_captions": {}, "duration": 4}


class YouTubeWorld:
    def __init__(self):
        self.blocked = False
        self.ydl_calls = []
        self.listed_cookies = []


@pytest.fixture
def youtube(monkeypatch, tmp_path):
    w = YouTubeWorld()
    entries = [{"id": f"vid{i:08d}", "title": f"视频{i}", "url": f"https://www.youtube.com/watch?v=vid{i:08d}",
                "duration": 4, "publish_date": f"2025110{i}", "source_type": None} for i in (1, 2)]

    def fetch_playlist(url, light=False, recent=0, *, cookies=None):
        w.listed_cookies.append(cookies)
        return {"summit_title": "演示频道", "entries": [dict(e) for e in entries], "content_type": "series"}

    @contextlib.contextmanager
    def youtube_dl(opts, cookies=None):
        assert cookies == pipeline.NO_COOKIES, cookies
        assert "cookiefile" not in opts and "cookiesfrombrowser" not in opts
        yield FakeYDL(w, opts)

    def fake_ffmpeg(cmd, stop_flag, timeout):
        out = cmd[-1]
        with wave.open(out, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(b"\x00\x00" * 16000 * 4)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(pipeline, "fetch_playlist", fetch_playlist)
    monkeypatch.setattr(pipeline, "_youtube_dl", youtube_dl)
    monkeypatch.setattr(pipeline, "SUBTITLE_RELIST_WAIT", 0)
    monkeypatch.setattr(local_asr, "ffmpeg_path", lambda: "/fake/ffmpeg")
    monkeypatch.setattr(local_asr, "_run", fake_ffmpeg)
    return w


def test_YouTube被拦_记成等补取_任务算成功_不带cookie(data_root, net, youtube, monkeypatch):
    youtube.blocked = True
    sub = add_sub(data_root, YT_URL, "演示频道", "track", source_type="youtube")
    g = install_guards(monkeypatch)
    rows = make_worker(data_root, asr=True).run_once()
    assert g.hits == [] and g.spawned == []
    r = rows[0]
    assert r["status"] == "ok", r
    assert (r["found"], r["selected"], r["processed"], r["failed"], r["pending_fetch"]) == (2, 2, 0, 0, 2)
    m = core_manifest.load(sub["folder"])
    for row in m["entries"].values():
        assert not row["ok"] and row["error"].startswith(tracking.PENDING_FETCH_PREFIX)
        assert "no_content" not in row and "blocked_count" not in row
    assert set(youtube.listed_cookies) == {pipeline.NO_COOKIES}
    # 下次检查照常列出来（不算失败次数、不算没有内容）
    youtube.blocked = False
    assert seam.check(library.locate(str(data_root)), sub)["new_count"] == 2


def test_YouTube没字幕_配了转写也不转写_留在等转写_不下载音频(data_root, net, youtube, monkeypatch):
    # 原来这里核对「配了转写就用云端转写」。2026-12-03 起 Spark Cloud 暂不支持转写：配了也忽略
    sub = add_sub(data_root, YT_URL, "演示频道", "track", source_type="youtube")
    g = install_guards(monkeypatch)
    rows = make_worker(data_root, asr=True).run_once()
    assert g.hits == [] and g.spawned == []
    assert (rows[0]["processed"], rows[0]["waiting"], rows[0]["failed"]) == (0, 2, 0), rows
    assert not [r for r in net.requests if r[0] == "asr"] and net.asr_keys == []
    assert not [c for c in youtube.ydl_calls if c[1]]   # 没有一次 download=True（下载音频）
    assert all(core_manifest.awaiting_transcription(r) for r in core_manifest.load(sub["folder"])["entries"].values())
    assert note_files(sub["folder"]) == []


def test_YouTube没字幕_转写没开_留在等转写_不读设置(data_root, net, youtube, monkeypatch):
    sub = add_sub(data_root, YT_URL, "演示频道", "track", source_type="youtube")
    g = install_guards(monkeypatch)
    rows = make_worker(data_root, asr=False).run_once()
    assert g.hits == [] and g.spawned == []
    assert (rows[0]["processed"], rows[0]["waiting"], rows[0]["failed"]) == (0, 2, 0)
    assert not [r for r in net.requests if r[0] == "asr"]
    assert all(core_manifest.awaiting_transcription(r) for r in core_manifest.load(sub["folder"])["entries"].values())


# ---------------------------------------------------------------- jobs 表

def test_jobs表的条数跟实际处理的对得上(data_root, net, monkeypatch):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 3))
    net.feeds[PODCAST_URL] = _rss("测试播客", _items("播客单集", "pod.example.com", 2))
    a = add_sub(data_root, FEED_URL, "测试资讯", "track")
    b = add_sub(data_root, PODCAST_URL, "测试播客", "podcast")
    install_guards(monkeypatch)
    w = make_worker(data_root, max_items=2)
    w.run_once()
    w.run_once()
    w.run_once()
    rows = job_rows(data_root)
    assert len(rows) == 6 and {r["status"] for r in rows} == {"ok"}
    for sub in (a, b):
        ok = sum(1 for r in core_manifest.load(sub["folder"])["entries"].values() if r.get("ok"))
        assert ok == sum(r["processed"] for r in rows if r["sub_id"] == sub["id"])
    assert sum(r["processed"] for r in rows if r["sub_id"] == a["id"]) == 3
    assert len(note_files(a["folder"])) == 3
    assert all(r["finished_at"] and r["finished_at"] >= r["started_at"] for r in rows)


def test_检查失败_记成失败_别的订阅照跑(data_root, net, monkeypatch):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 1))
    add_sub(data_root, "https://gone.example.com/feed", "坏的源", "track")
    good = add_sub(data_root, FEED_URL, "测试资讯", "track")
    install_guards(monkeypatch)
    rows = make_worker(data_root).run_once()
    by = {r["sub_name"]: r for r in rows}
    assert by["坏的源"]["status"] == "failed" and by["坏的源"]["error"]
    assert by["测试资讯"]["status"] == "ok" and by["测试资讯"]["processed"] == 1
    assert len(note_files(good["folder"])) == 1


def test_错误和日志里没有钥匙(data_root, net, monkeypatch, capsys):
    net.feeds[FEED_URL] = _rss("测试资讯", _items("资讯条目", "news.example.com", 1))
    add_sub(data_root, FEED_URL, "测试资讯", "track")
    install_guards(monkeypatch)

    def boom(prompt):
        raise RuntimeError(f"上游出错，钥匙是 {MODEL_KEY}")

    net.on_llm = boom
    logs = []
    st = scheduler.Settings(data_root=str(data_root), policy=make_policy(asr=True), max_items=5, check_interval=60)
    rows = scheduler.Worker(st, log=logs.append).run_once()
    text = json.dumps(rows, ensure_ascii=False) + "\n".join(logs) + "".join(capsys.readouterr())
    assert MODEL_KEY not in text and ASR_KEY not in text
    assert rows[0]["failed"] == 1


# ---------------------------------------------------------------- 公共库骨架

def test_建骨架_只建缺的_不覆盖已有的(data_root):
    lib = library.locate(str(data_root))
    made = library.ensure(lib)
    assert "public/vault/Spark/播客" in made and "public/vault/Spark/报告/.layout" in made
    assert oct(os.stat(lib.root).st_mode & 0o777) == oct(0o700)
    marker = output_layout.marker_path(lib.vault_root)
    with open(marker, "w", encoding="utf-8") as f:
        f.write("别动我")
    assert library.ensure(lib) == []
    with open(marker, encoding="utf-8") as f:
        assert f.read() == "别动我"

"""放在仓库根目录，pytest 会把这个目录加进 sys.path，测试里就能直接 import core。"""

import atexit
import os
import shutil
import socket
import tempfile

import pytest

# temp/ 下是 git worktree、备份、交接存档（.gitignore 里有 /temp/）：里面有整份仓库的测试，同名模块会撞，不收集
collect_ignore_glob = ["temp/*"]

# ---- 整个测试进程：不许打开浏览器 ----
# 个人版服务启动后 1.2 秒会在线程里调 webbrowser.open（server/server.py）。漏设 SPARK_NO_BROWSER 的测试
# 一旦跑到那里，就会在用户的浏览器里弹出 Spark 窗口。所以 webbrowser 的打开函数一律换成调用就抛错的替身。
# 本进程靠这一条；子进程里替身不生效，靠环境变量 SPARK_NO_BROWSER（见下）。
import webbrowser  # noqa: E402

_NO_BROWSER_MSG = "测试不能打开浏览器"


def _no_browser(*args, **kwargs):
    raise RuntimeError(_NO_BROWSER_MSG)


class _NoBrowserController:
    """webbrowser.get() 返回的浏览器对象的替身：open 系列调用就抛错。"""
    name = "no-browser"
    basename = "no-browser"
    open = staticmethod(_no_browser)
    open_new = staticmethod(_no_browser)
    open_new_tab = staticmethod(_no_browser)


def _no_browser_get(*args, **kwargs):
    return _NoBrowserController()


webbrowser.open = _no_browser
webbrowser.open_new = _no_browser
webbrowser.open_new_tab = _no_browser
webbrowser.get = _no_browser_get

# 第二道：整个测试会话里 SPARK_NO_BROWSER 非空，子进程继承它。
# 一定要在任何测试 import spark 之前设好：spark.py 在导入时就算好 CONFIG = server_config.load([])，
# 之后 monkeypatch.setenv 改不了它，spark.main() 用的是导入时冻住的 open_browser。
os.environ["SPARK_NO_BROWSER"] = "1"

# ---- 设置/锁目录指到临时目录 ----
# 下面按用例换的 _isolate_spark_settings 只在用例期间有效；用例之间、后台线程、模块导入时
# 若读到 SPARK_SETTINGS_FILE，就会落到真的 ~/.spark（manifest 的 locks/ 也跟着去）。
# 所以进程一开始就设一个会话级默认值；用例自己再设的照旧覆盖它。
_SESSION_SPARK_DIR = tempfile.mkdtemp(prefix="spark_test_settings_")
os.environ["SPARK_SETTINGS_FILE"] = os.path.join(_SESSION_SPARK_DIR, "settings.json")
atexit.register(shutil.rmtree, _SESSION_SPARK_DIR, ignore_errors=True)
# 运行状态（core/paths：订阅列表、待续跑的会议计划、笔记洞察的缓存）同理：SPARK_HOME 指到临时目录，
# 旧位置的根目录（本来是仓库根目录，里面有真实在用的 subscriptions.json 等）也指到临时目录。
os.environ["SPARK_HOME"] = os.path.join(_SESSION_SPARK_DIR, "home")
import core.paths as _core_paths  # noqa: E402
_core_paths.REPO_DIR = os.path.join(_SESSION_SPARK_DIR, "repo")

# ---- 整个测试进程：不许在真的 ~/.spark 下建锁 ----
# 锁目录有两个来源：core.manifest.lock_dir（跟设置文件走，manifest 锁、llm_gate 用）和
# core.paths.lock_dir（跟 SPARK_HOME 走，state_lock 用）。都包一层：返回的目录若在真的 ~/.spark 里，
# 直接抛错并带上路径。「真的 home」在 conftest 导入时按账号数据库算好（pwd），不读 HOME：
# 有用例把 HOME 指到临时目录时，保险照样认得真的 ~/.spark。保险自己的测试改这个模块级变量。
import functools  # noqa: E402
import pwd  # noqa: E402
import core.manifest as _core_manifest  # noqa: E402

_REAL_SPARK_DIR = os.path.realpath(os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".spark"))
_REAL_LOCKS_BEFORE = None   # pytest_sessionstart 里记下，pytest_sessionfinish 里核对


def _guard_lock_dir(fn):
    @functools.wraps(fn)
    def guarded():
        folder = fn()
        resolved = os.path.realpath(folder)
        if resolved == _REAL_SPARK_DIR or resolved.startswith(_REAL_SPARK_DIR + os.sep):
            raise RuntimeError(f"测试里不许在真的 ~/.spark 下建锁：{folder}")
        return folder
    return guarded


_core_manifest.lock_dir = _guard_lock_dir(_core_manifest.lock_dir)
_core_paths.lock_dir = _guard_lock_dir(_core_paths.lock_dir)

# 任务记录库（core/job_store，C5）同理：路径若在真的 ~/.spark 里直接抛错。
import core.job_store as _core_job_store  # noqa: E402


def _guard_job_store_path(fn):
    @functools.wraps(fn)
    def guarded():
        path = fn()
        resolved = os.path.realpath(path)
        if resolved.startswith(_REAL_SPARK_DIR + os.sep):
            raise RuntimeError(f"测试里不许在真的 ~/.spark 下建任务记录库：{path}")
        return path
    return guarded


_core_job_store.default_path = _guard_job_store_path(_core_job_store.default_path)

# /api/v1/ 的幂等记录库（core/api_v1/idempotency，E2）同理：路径若在真的 ~/.spark 里直接抛错。
import core.api_v1.idempotency as _core_idempotency  # noqa: E402

_core_idempotency.default_path = _guard_job_store_path(_core_idempotency.default_path)


@pytest.fixture(autouse=True)
def _job_store_off():
    """任务记录落盘只在用例自己打开时有效；用例结束一律关掉（写完、关库、句柄不再记脏），不跨用例。"""
    from core import jobs
    yield
    jobs.REGISTRY.disable_persistence()


def _real_lock_names() -> set:
    try:
        return set(os.listdir(os.path.join(_REAL_SPARK_DIR, "locks")))
    except OSError:
        return set()


def pytest_sessionstart(session):
    global _REAL_LOCKS_BEFORE
    _REAL_LOCKS_BEFORE = _real_lock_names()


def pytest_sessionfinish(session, exitstatus):
    """会话结束时真的 ~/.spark/locks 多了文件：只警告，列出文件名（不删，不改退回码）。
    不让它失败的原因：同一台机器上常有别的 pytest 进程（别的 worktree、集成会话的快照）同时在跑，
    锁可能是它们建的，比对会误报。本进程自己越界会在 lock_dir 那一层抛错，那才是硬保险。"""
    if _REAL_LOCKS_BEFORE is None:
        return
    extra = sorted(_real_lock_names() - _REAL_LOCKS_BEFORE)
    if extra:
        import sys
        sys.stderr.write("\n警告：会话期间真的 ~/.spark/locks 多了文件（可能是并发的别的 pytest 进程建的）：\n"
                         + "\n".join(f"  {n}" for n in extra) + "\n")

# ---- 整个测试进程：不许联网 ----
# 连非本机地址、解析非本机域名一律抛错（点名主机）。回环地址和 unix socket 放行（测试会起本机 Flask/git 服务）。
# 只录不拦：SPARK_NONET_RECORD=<文件> 时把每次尝试追加写进该文件，用来找出哪些用例想联网。
# 子进程（git、swiftc、python -m …）不在这里管。
_NONET_RECORD = os.environ.get("SPARK_NONET_RECORD")
_LOCAL_NAMES = ("localhost", "0.0.0.0", "::1", "")
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _is_local_host(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    if not isinstance(host, str):
        return True
    return host in _LOCAL_NAMES or host.startswith("127.") or host.startswith("::ffff:127.")


def _nonet_hit(host) -> None:
    if _NONET_RECORD:
        who = os.environ.get("PYTEST_CURRENT_TEST", "?")
        with open(_NONET_RECORD, "a", encoding="utf-8") as f:
            f.write(f"{host}\t{who}\n")
        return
    raise OSError(f"测试里不许联网：{host}")


_OLLAMA_PORT = 11434


def _block_ollama(address) -> None:
    """目标端口是 11434 一律抛错，不管地址是不是回环，录制模式也一样。
    create_connection 最后也走 socket.connect，所以这里一处就够。"""
    if isinstance(address, tuple) and len(address) >= 2:
        try:
            port = int(address[1])
        except (TypeError, ValueError):
            return
        if port == _OLLAMA_PORT:
            raise OSError("测试不能连本机 Ollama（11434），请用替身")


def _nonet_connect(self, address, *a, **k):
    _block_ollama(address)
    if isinstance(address, tuple) and address and not _is_local_host(address[0]):
        _nonet_hit(address[0])
    return _real_connect(self, address, *a, **k)


def _nonet_connect_ex(self, address, *a, **k):
    _block_ollama(address)
    if isinstance(address, tuple) and address and not _is_local_host(address[0]):
        _nonet_hit(address[0])
    return _real_connect_ex(self, address, *a, **k)


def _is_ip_literal(host) -> bool:
    """IP 字面量（含 169.254.169.254）解析不走 DNS、不出网：放行，真连接时由 connect 那一层拦。"""
    import ipaddress
    try:
        ipaddress.ip_address(host.split("%", 1)[0] if isinstance(host, str) else host)
        return True
    except (ValueError, AttributeError):
        return False


def _nonet_getaddrinfo(host, *a, **k):
    if not _is_local_host(host) and not _is_ip_literal(host):
        _nonet_hit(host)
    return _real_getaddrinfo(host, *a, **k)


socket.socket.connect = _nonet_connect
socket.socket.connect_ex = _nonet_connect_ex
socket.getaddrinfo = _nonet_getaddrinfo


@pytest.fixture(autouse=True)
def _isolate_notes2insight_cache(tmp_path, monkeypatch):
    """notes2insight 的笔记库索引和摘要卡缓存默认写在 app 目录下的 .cache 里——
    那是真实在用的缓存。测试一律改写到临时目录，不往里面塞测试用的假数据。"""
    from apps.insight import pipeline, vault

    cache = tmp_path / "_n2i_cache"
    monkeypatch.setattr(vault, "CACHE_DIR", str(cache))
    monkeypatch.setattr(vault, "INDEX_PATH", str(cache / "index.json"))
    monkeypatch.setattr(pipeline, "DIGEST_CACHE_DIR", str(cache / "digests"))


@pytest.fixture(autouse=True)
def _isolate_spark_settings(tmp_path, monkeypatch):
    """全局设置默认在 ~/.spark/settings.json——那是真在用的设置。测试一律指到临时
    目录里一个还不存在的文件，既不读到真设置，也不会写坏它。"""
    monkeypatch.setenv("SPARK_SETTINGS_FILE", str(tmp_path / "_spark_settings" / "settings.json"))


@pytest.fixture(autouse=True)
def _isolate_spark_home(tmp_path, monkeypatch):
    """运行状态的新位置（$SPARK_HOME）和旧位置（仓库根目录下）都指到临时目录：
    不碰真的 ~/.spark，也不碰仓库里真实的 subscriptions.json、.state/、.cache/。"""
    from core import paths
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "_spark_home"))
    monkeypatch.setattr(paths, "REPO_DIR", str(tmp_path / "_legacy_repo"))


@pytest.fixture(autouse=True)
def _no_network_model_catalog(monkeypatch):
    """模型目录没有缓存时会联网拉 Anthropic / OpenRouter 的模型列表；测试里一律不联网，
    要测拉取逻辑的测试自己传 get_json。"""
    from core import model_catalog

    def offline(url, headers):
        raise OSError("测试里不联网")

    monkeypatch.setattr(model_catalog, "_get_json", offline)


@pytest.fixture(autouse=True)
def _no_youtube_pacing(monkeypatch):
    """YouTube 请求之间的全局间隔（防被判成机器人）在测试里关掉，不然每条用例白等几秒。"""
    from apps.summit import pipeline
    monkeypatch.setattr(pipeline, "YOUTUBE_MIN_INTERVAL", 0)
    monkeypatch.setattr(pipeline, "YOUTUBE_RATE_LIMIT_COOLDOWN", 0)
    monkeypatch.setattr(pipeline, "_yt_last_finish", [0.0])
    monkeypatch.setattr(pipeline, "_yt_cooldown_until", [0.0])
    monkeypatch.setattr(pipeline, "_yt_rate_limit_streak", [0])


@pytest.fixture(autouse=True)
def _isolate_pending_meetings(tmp_path, monkeypatch):
    from apps.summit import pending_tasks
    monkeypatch.setattr(pending_tasks, "STATE_PATH", tmp_path / "pending_meetings.json")


@pytest.fixture(autouse=True)
def _isolate_youtube_materials(tmp_path, monkeypatch):
    from apps.insight import youtube_import
    from contextvars import ContextVar
    monkeypatch.setattr(youtube_import, "_ROOT", ContextVar("test_youtube_root", default=str(tmp_path / "youtube_materials")))


@pytest.fixture(autouse=True)
def _no_real_harmony_devices(monkeypatch):
    """数据线测试只用替身，不枚举或访问实际已连接的鸿蒙手机。"""
    from core import taihe_sync
    monkeypatch.setattr(taihe_sync, 'hdc_command', lambda: [])


@pytest.fixture(autouse=True)
def _fresh_subscription_list_cache(monkeypatch):
    """订阅检查会把抓到的列表缓存 10 分钟；每条用例从空缓存开始，免得上一条 mock 的列表串过来。"""
    from apps.summit import tracking
    monkeypatch.setattr(tracking, "_list_cache", {})


@pytest.fixture(autouse=True)
def _isolate_search_index(tmp_path, monkeypatch):
    """全文索引默认在 ~/.spark/search-index.sqlite——那是真在用的缓存。测试一律指到临时目录。"""
    monkeypatch.setenv("SPARK_SEARCH_INDEX", str(tmp_path / "_search_index" / "search-index.sqlite"))


@pytest.fixture(autouse=True)
def _vault_events_off(monkeypatch):
    """「笔记库变了」的通知（core/vault_events）：测试里默认不开分发，notify 只校验来源名、喂给 record()，
    不会排同步、补标签、重算推荐。来源名写错直接抛错（STRICT）。要分发的用例自己 start(thread=False) 再 flush()，
    或 start() 开线程；用例结束一律停掉、丢掉没分发的、订阅方换回用例开始时的样子，线程不跨用例。"""
    from core import vault_events
    vault_events.stop()
    monkeypatch.setattr(vault_events, "STRICT", True)
    saved = dict(vault_events._SUBS)
    yield
    vault_events.stop()
    vault_events._SUBS.clear()
    vault_events._SUBS.update(saved)


@pytest.fixture(autouse=True)
def _no_auto_tag_fill(monkeypatch):
    """补标签（github_sync._kick_tags，vault_events 的订阅方）会在后台线程里扫笔记库；没指定笔记库的测试会读到真实笔记库。
    默认关掉；测它的用例（tests/test_tags_autofill.py）自己换回真的。"""
    from core import github_sync
    monkeypatch.setattr(github_sync, "_kick_tags", lambda: None)


@pytest.fixture(autouse=True)
def _no_related_refresh(monkeypatch):
    """任务收尾、写标签、数据线收进文件都会排一次相关推荐的后台重算（core/related_store），过 30 秒开子进程
    读笔记库、写 Spark/.related.json：测试里不该开这种子进程。默认关掉；排程逻辑用假时钟、假子进程单独测
    （related_store.Scheduler），要真的 refresh_async 的用例从 related_store.REAL_REFRESH_ASYNC 拿。"""
    from core import related_store
    monkeypatch.setattr(related_store, "refresh_async", lambda *a, **k: None)


def _related_refresh_off_between_tests() -> None:
    """上面那个按用例换的假函数，用例一结束就换回真的。上一个用例留下的后台线程（任务收尾、数据线同步）
    要是正好在两个用例之间跑到 refresh_async，叫到的就是真的：真的排程会被排上（test_导入时不算 偶发失败），
    30 秒后还会开子进程读写当时 SPARK_VAULT 指的笔记库。所以整个测试进程里先把它换成空的，
    用例之间的空档也是空的；真的仍然在 related_store.REAL_REFRESH_ASYNC。"""
    from core import related_store
    related_store.refresh_async = lambda *a, **k: None


_related_refresh_off_between_tests()


@pytest.fixture(autouse=True)
def _no_real_vault(tmp_path, monkeypatch):
    """保险：没有自己指定笔记库的测试，默认笔记库指到临时目录里一个不存在的位置，而不是这台机器上真实的
    Obsidian 库。漏了隔离的测试最多写进临时目录，写不到真实笔记库里（出过一次：一条测试往真实库的
    output/复盘/ 里存了文件）。要用笔记库的测试照旧自己设 SPARK_VAULT 或传 root。"""
    from core import vault
    monkeypatch.setattr(vault, "DEFAULT_VAULT", str(tmp_path / "_no_vault"))
    monkeypatch.delenv("SPARK_VAULT", raising=False)   # shell 里设了它的话，vault_root 会先读它


# ---- 信息订阅里很短的文章不调模型写摘要（apps/summit/tracking.is_short_article，2026-12-04 加的）----
# 以前写的测试拿几十个字的假正文测「调模型写摘要」那条路，这里默认关掉这条规则；
# 要测它的测试（tests/test_track_short_and_images.py）用 short_articles 夹具打开。
@pytest.fixture(autouse=True)
def _short_article_rule_off(monkeypatch):
    from apps.summit import tracking
    from core import clip_compose
    monkeypatch.setattr(tracking, "SHORT_ARTICLE_CHARS", 0)
    monkeypatch.setattr(clip_compose, "SHORT_ARTICLE_CHARS", 0)   # 信息文章的 needs_summary 认的那份（2026-12-05 起）


@pytest.fixture
def short_articles(monkeypatch):
    from apps.summit import tracking
    from core import clip_compose
    monkeypatch.setattr(tracking, "SHORT_ARTICLE_CHARS", tracking.SHORT_ARTICLE_CHARS_DEFAULT)
    monkeypatch.setattr(clip_compose, "SHORT_ARTICLE_CHARS", tracking.SHORT_ARTICLE_CHARS_DEFAULT)


# ---- 剪藏、信息文章正文太短不写摘要（core/clip_compose.SUMMARY_MIN_CHARS，2026-12-05 加的）----
# 同上：以前的测试拿几十个字的假正文走「写摘要」「补摘要」「重写摘要」那条路，这里默认把字数下限关掉（订阅源预告照认）；
# 要测它的测试（tests/test_summary_skip.py）用自己的 summary_rule 夹具设回 300。
@pytest.fixture(autouse=True)
def _summary_min_chars_off(monkeypatch):
    from core import clip_compose
    monkeypatch.setattr(clip_compose, "SUMMARY_MIN_CHARS", 0)

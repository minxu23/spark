"""订阅类任务（C6 第 2 小批，从 apps/summit2md/server.py 的几个订阅路由搬来）。

- list_subscriptions(kind)：订阅列表（GET /summit/api/subscriptions?kind=）。
- check(sub_id, data)：检查一条订阅有没有新内容（POST /summit/api/subscriptions/<id>/check）。
- update_podcast(sub_id, data)：播客订阅的「更新」，交给会议任务那套逐期处理（POST /summit/api/subscriptions/<id>/update）。
- track_run(data)：信息跟进的一次批量处理（POST /summit/api/track/run）。
- track_status(job_id)：信息跟进任务的进度（GET /summit/api/track/status/<id>，C6 第 5 小批）。

网页路由和手机任务（core/services/direct）调同一个函数。成功返回普通的 dict/list；不接时抛 ServiceError，
路由层按 core/services.HTTP_STATUS 转状态码。返回内容、状态码、那句话都跟搬之前一样。

要用 summit2md 的实现（tracking 的抓取和比对、流水线、输出计划、任务表和目录占用、后台线程）时走 HOST，
apps/summit2md/server.py 导入时登记（见 SubscriptionHost）。没登记就调用抛 NotRegistered。
"""

from __future__ import annotations

import functools
import os
import time
import uuid
from typing import Any, Optional, Protocol

from core import jobs
from core import manifest as core_manifest
from core import settings as core_settings
from core import subscriptions_store
from core import services
from core.errors import ServiceError
from core.services import Hook

# 任务注册表里信息跟进的类型名（apps/summit2md 登记这张表）
TRACK_JOB_KIND = "track"

# 更新时照搬给会议任务的那些选项；其它（节目名、输出目录、来源、内容类型）
# 都由订阅本身决定，不从请求里拿。
PODCAST_UPDATE_PASSTHROUGH = (
    "backend", "api_key", "api_base", "model", "overall_model", "summary_length",
    "max_transcript_chars", "lang_prefs", "regenerate_summary",
)


class SubscriptionHost(Protocol):
    """apps/summit2md 登记进来的实现。方法每次调用时现取它自己模块里的全局（测试会换掉 tracking 的函数、名额、_launch_run）。"""

    # -- 列表、检查
    def sub_host_name(self, sub: dict) -> str:
        """订阅上记的主持人；没记过的用节目文件夹里记的那份。"""

    def check(self, item: dict, fresh: bool) -> dict:
        """tracking.check：订阅文件夹正有任务在跑时不补分类。"""

    # -- 播客更新
    def podcast_folder_problem(self, folder: str) -> Optional[str]:
        """节目文件夹不能用时返回那句话，能用返回 None。"""

    def heavy_busy(self) -> Optional[str]:
        """重任务名额满了返回那句话，没满返回 None。只看不占。"""

    def podcast_entries(self, sub: dict) -> dict:
        """tracking.podcast_entries：最近的单集。"""

    def list_entries(self, sub: dict) -> dict:
        """tracking.list_entries：整个频道的单集。"""

    def find_new(self, sub: dict, entries: list, only_newer: bool = False) -> list:
        """tracking.find_new：还没处理的。"""

    def planned_ids(self, plan: dict) -> list:
        """输出计划里排进去的单集 id。"""

    def index_title(self, folder: str, name: str) -> Optional[str]:
        """总结文件的一级标题：已有总结用它的，没有用订阅名。"""

    def launch_run(self, payload: dict) -> dict:
        """开会议/节目处理任务（经 summit2md 的 _launch_run）。成功返回 {"job_id"}，不接抛 ServiceError。"""

    # -- 信息批量
    def resolve_llm(self, data: dict) -> dict:
        """按请求解析模型配置。不行抛 ServiceError。"""

    def user_dir(self, path: str) -> str:
        """前端填的目录：展开 ~、转成绝对路径。"""

    def default_output_dir(self, module: str) -> str:
        """请求没带输出目录时用哪个。"""

    def default_max_transcript_chars(self) -> int:
        """设置里没填时，单条最多送多少字给模型。"""

    def max_track_items(self) -> int:
        """超过这么多条时，本批简报只用发表时间最近的这么多篇。"""

    def admit_track(self, table: dict, keys: list, job_id: str) -> None:
        """在任务表的锁里调：查目录冲突、占名额、清旧记录、占目录。不让启动抛 ServiceError（什么都不留）。"""

    def start_track_worker(self, handle: jobs.JobHandle, job_id: str, keys: list, selections: list,
                           options: dict) -> None:
        """起后台线程跑这一批。起不来抛 RuntimeError（名额它自己已经还了）。"""

    def unregister_track(self, job_id: str, keys: list) -> None:
        """回滚：从任务表拿掉记录、放开目录。"""


HOST: Hook[SubscriptionHost] = Hook("订阅类任务", "apps/summit2md/server.py")


def register(host: SubscriptionHost) -> None:
    HOST.register(host)


def _store_errors(fn):
    """订阅存储坏了（StoreCorrupt）：同 summit2md 原来的错误处理，回 500 和那句话。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except subscriptions_store.StoreCorrupt as e:
            raise ServiceError(str(e), "failed") from e
    return wrapper


@_store_errors
def list_subscriptions(kind: Any = None) -> list:
    """某一类的订阅列表。Podcast 订阅带上主持人。"""
    host = HOST.get()
    items = subscriptions_store.list_all(subscriptions_store.normalize_kind(kind))
    return [dict(it, host_name=host.sub_host_name(it)) if it.get("kind") == "podcast" else it
            for it in items]


@_store_errors
def check(sub_id: str, data: Any = None) -> dict:
    """检查一条订阅。data 是请求体原样（可能是 None 或别的形状），只认 {"fresh": true}。"""
    host = HOST.get()
    item = subscriptions_store.get(sub_id)
    if not item:
        raise ServiceError("没有这条订阅", "not_found")
    fresh = data.get("fresh") is True if isinstance(data, dict) else False
    return host.check(item, fresh)


@_store_errors
def update_podcast(sub_id: str, data: dict) -> dict:
    """Podcast 跟进：把这个节目的新单集（或者 entry_ids 指定的那几期）交给跟「临时
    链接」同一套逐期处理，写进节目文件夹、刷新节目总结。返回任务 id 等，进度照旧走 /api/status。"""
    host = HOST.get()
    sub = subscriptions_store.get(sub_id)
    if not sub:
        raise ServiceError("没有这条订阅", "not_found")
    if sub.get("kind") != "podcast":
        raise ServiceError("只有播客的订阅能这样更新")
    wanted = data.get("entry_ids")
    if wanted is not None and not isinstance(wanted, list):
        raise ServiceError("entry_ids 应该是一个列表")
    folder = sub["folder"]
    problem = host.podcast_folder_problem(folder)
    if problem:
        raise ServiceError(problem + "（在订阅管理里改一下文件夹）")
    # 名额满了先回 429，不去联网拉单集列表：客户端换着幂等键重试时不会每次都抓一遍外网。
    # 这里只看不占；没满时照旧在 launch_run 的 admit 里占名额（两步之间被别人占满，那边照样回 429）
    busy = host.heavy_busy()
    if busy:
        raise ServiceError(busy, "busy")
    try:
        entries = host.podcast_entries(sub).get("entries") or []
    except Exception as e:  # noqa: BLE001
        raise ServiceError(f"读取节目单集列表失败：{e}") from e
    try:
        new = host.find_new(sub, entries, only_newer=True)
    except core_manifest.ManifestCorrupt as e:
        raise ServiceError(str(e)) from e
    if wanted is not None:
        wanted = {str(i) for i in wanted}
        new = [e for e in new if e.get("id") in wanted]
        if len(new) < len(wanted):
            # 输出计划里挑的往期：不在最近的单集里，或者比已处理的最新一期还早。翻整个频道、不按「只要更新的」筛
            try:
                entries = host.list_entries(sub).get("entries") or []
                new = [e for e in host.find_new(sub, entries) if e.get("id") in wanted]
            except core_manifest.ManifestCorrupt as e:
                raise ServiceError(str(e)) from e
            except Exception as e:  # noqa: BLE001
                raise ServiceError(f"读取节目单集列表失败：{e}") from e
    if not new and data.get("refresh_summary") and (sub.get("plan") or {}).get("groups"):
        # 计划里的期数都做过了，只是主题改了：拿做过的那几期跑一遍（都会跳过），节目总结按新主题重写
        done_rows = core_manifest.load(folder)["entries"]
        keep = set(host.planned_ids(sub["plan"]))
        new = [dict(r["entry"]) for i, r in done_rows.items()
               if i in keep and r.get("ok") and isinstance(r.get("entry"), dict)]
    if not new:
        raise ServiceError("没有需要处理的新单集（可能刚被处理过，重新检查一下）")
    # find_new 按日期从新到旧排（给收件箱看的）；交给会议任务时按源里原来的
    # 顺序，跟在「临时链接」里勾选处理时编号的先后一致
    order = {e.get("id"): i for i, e in enumerate(entries)}
    new.sort(key=lambda e: order.get(e.get("id"), 0))
    for e in new:
        e.pop("last_error", None)   # find_new 加的展示字段，不是条目本身的

    # 总结文件的一级标题沿用原来的节目名（文件夹名是清洗过的，可能少了冒号之类）
    index_title = host.index_title(folder, sub.get("name"))
    payload = {k: data[k] for k in PODCAST_UPDATE_PASSTHROUGH if k in data}
    payload.update({
        "summit_title": os.path.basename(folder),
        "keep_title": True,   # 写进订阅记的文件夹：还没建、名字带「 - Videos」也不改名（meeting_run 的取名）
        "index_title": index_title,
        "output_dir": os.path.dirname(folder),
        "source_url": sub["url"],
        "entries": new,
        "content_type": "series",
        "do_summary": True,
        # 整理稿跟临时链接处理节目时一样照做（语言按表单/设置页的默认）；文章类来源
        # 在流水线里本来就走逐段翻译，不受影响。以前漏了这一项，从「新单集」更新的
        # 单集只有笔记和文字记录，没有整理稿。
        "do_speech_script": True,
        # 整理稿要分发言人：以前这里没带，默认不标，「新单集」更新出来的整理稿全是不分人的。
        # 对谈节目每集都按多人对话推测（不看标题）；主持人姓名流水线会从节目文件夹里记的那份取。
        "do_speaker_label": True,
        "dialogue_series": subscriptions_store.is_dialogue(sub),
        "host_name": host.sub_host_name(sub),
        "skip_existing": True,
    })
    if (sub.get("plan") or {}).get("groups"):
        payload["topic_plan"] = sub["plan"]["groups"]
    if data.get("speech_lang_mode"):
        payload["speech_lang_mode"] = data["speech_lang_mode"]
    body = host.launch_run(payload)   # 不接时 ServiceError 原样往上抛：内容、状态码都是会议任务那边的
    return dict(body, count=len(new), sub_id=sub_id, summit_title=payload["summit_title"],
                output_dir=payload["output_dir"])


@_store_errors
def track_run(data: dict) -> dict:
    """信息跟进的一次批量处理：逐条小结 + 本批简报。跟会议任务共用占目录的表——每个涉及的
    订阅文件夹都要占住，免得和别的任务同时写同一份 manifest。返回 {"job_id"}。"""
    host = HOST.get()
    llm = host.resolve_llm(data)
    # 只认信息跟进的订阅：podcast 订阅的文件夹是节目目录，不能往里写逐条笔记
    subs = {s["id"]: s for s in subscriptions_store.list_all("track")}
    selections = []
    for sel in data.get("selections") or []:
        sub = subs.get(sel.get("sub_id"))
        ids = list(dict.fromkeys(str(i) for i in (sel.get("entry_ids") or []) if i))
        if sub and ids:
            selections.append((sub, ids))
    if not selections:
        raise ServiceError("没有勾选任何内容")
    total = sum(len(ids) for _, ids in selections)
    brief_limit = host.max_track_items()
    big = total > brief_limit

    output_dir = host.user_dir(data.get("output_dir") or host.default_output_dir("track"))
    summary_length = core_settings.pick(data.get("summary_length"), "ai.summary_length", "medium")
    max_chars = data.get("max_transcript_chars")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 0:
        max_chars = core_settings.pick(None, "ai.max_transcript_chars", host.default_max_transcript_chars())

    # 要不要出本批简报：新内容页的「抓取」传 false；不传（「抓取并生成简报」、找内容页、手机交来的检查订阅）照旧出
    brief = data.get("brief", True) is not False

    keys = [os.path.normcase(os.path.realpath(sub["folder"])) for sub, _ in selections]
    job_id = uuid.uuid4().hex
    job = {
        "log": [], "stage": "queued", "current": 0,
        "total": total,
        "brief": brief,   # 刷新页面后接上时，页面靠它说对这一批是哪种
        "done": False, "error": None, "result": None, "stop_requested": False,
        "paused": False,   # 暂停中为 True（/api/track/pause、/api/track/resume）；条目之间才停下
        "created_at": time.time(),
        # 这一批处理的是哪些条目：页面（包括「找内容」）靠它把这些条目标成"正在处理"，
        # 不让再勾选启动；刷新页面后从 /api/track/jobs 拿回来
        "selections": [{"sub_id": sub["id"], "entry_ids": ids} for sub, ids in selections],
    }
    if big:
        job["log"].append(f"这次勾了 {total} 条，会一条条接着处理，要跑很久；可以随时点「停止」，已处理的都已保存，没处理的下次还能勾。"
                          + (f"简报只用发表时间最近的 {brief_limit} 篇。" if brief else ""))

    # 先备好交给后台线程的参数：占了名额以后到起线程之间不做别的事
    options = {"output_dir": output_dir, "llm": llm, "summary_length": summary_length, "max_chars": max_chars,
               # 原样交给后台线程，在那边才 strip（同原来：形状不对时算这批意外出错，不回 400）
               "overall_model": data.get("overall_model"), "brief": brief}
    # 在任务表的锁里（REGISTRY.start）：先查目录冲突，再清旧记录，最后占名额、占目录；次序见 host.admit_track
    handle = jobs.REGISTRY.start(TRACK_JOB_KIND, job_id, job,
                                 admit=lambda table: host.admit_track(table, keys, job_id))
    try:
        host.start_track_worker(handle, job_id, keys, selections, options)   # 线程起不来时它会自己归还名额，这里不再还
    except BaseException as e:
        # 不管哪种异常都删掉记录、放开目录：不然记录永远没结束，那几个订阅文件夹一直被占着
        host.unregister_track(job_id, keys)
        if not isinstance(e, RuntimeError):
            raise
        raise ServiceError(f"无法启动后台任务：{e}", "failed") from e
    return {"job_id": job_id}


_TRACK_STATUS_KEYS = ("log", "stage", "current", "total", "done", "error", "result", "stop_requested", "selections")


def track_status(job_id: str) -> dict:
    """信息跟进任务的进度。任务不在表里抛 ServiceError（404）。返回的是副本。"""
    return services.read_job(TRACK_JOB_KIND, job_id, lambda job: {
        **{k: job[k] for k in _TRACK_STATUS_KEYS}, "brief": job.get("brief", True),
        "paused": job.get("paused", False)}, "任务不存在（服务可能重启过）")

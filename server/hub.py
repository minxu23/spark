"""落地页、设置、同步、清理这些不属于任何一个 app 的页面和接口（原来写在 spark.py 里，D5 搬过来）。

这里只 import core/：各 app 是插件（server/plugins），组装在 server/server.build。
"""

from __future__ import annotations

import os

from flask import Flask, jsonify, request, send_from_directory

from core import cable_sync
from core import cleanup
from core import clip_capture
from core import github_sync
from core import public_link, public_share
from core import jobs as core_jobs
from core import model_catalog
from core import paths as core_paths
from core.services import remote_run
from core import remote_tasks
from core import settings as core_settings
from core import web_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 首页两列：第一行是两个一次性出报告的（Summit、洞察分析），第二行是两个
# 持续跟进的（Podcast、信息跟进），最后是回头看的复盘。
APPS = [
    {
        "key": "summit",
        "name": "会议整理",
        "path": "/summit/?mode=summit",
        "tagline": "会议 / 峰会 → 逐议题小结 + 大会总结",
        "detail": "给一个 YouTube 峰会播放列表，拉字幕、整理演讲稿、逐个议题出小结，"
                  "最后合成一份大会总结。可以按会议官网的议程重新排序，产物直接写进笔记库。",
        "tasks": ["大会总结", "按议程排序", "按主题出聚焦总结", "导入已有目录重跑"],
    },
    {
        "key": "notes",
        "name": "洞察分析",
        "path": "/insight/",
        "tagline": "笔记库 → 技术洞察报告",
        "detail": "按主题检索或手工勾选笔记，逐篇压成摘要卡，跨卡归纳出带证据编号、"
                  "分歧梳理与展望的长篇报告，还能压成交互 HTML / PPTX 演示。",
        "tasks": ["主题检索洞察分析", "手工选材洞察分析", "跨会议 / 播客专题", "报告转演示"],
    },
    {
        "key": "podcast",
        "name": "播客订阅",
        "path": "/summit/?mode=series",
        "tagline": "订阅播客节目，一档节目一个文件夹",
        "detail": "订阅 Substack 播客或 YouTube 节目频道，有新单集就列出来；选中的整理成转写稿和逐期小结，"
                  "再合成整档节目的总结。适合长期跟几档固定的节目。",
        "tasks": ["节目总结", "逐期小结", "按播出日期命名", "导入已有目录重跑"],
    },
    {
        # 跟「Podcast 跟进」并列的新入口，暂时不是替代关系：两边现在共用同一套
        # 处理逻辑（RSS/播客/YouTube频道/微信公众号），只是定位更宽、主题色换成
        # 橙红。等订阅列表、分类、打开自动检查这些「信息跟进」独有的功能做完，
        # 再回头看要不要把「Podcast 跟进」收掉。
        "key": "track",
        "name": "信息订阅",
        "path": "/summit/?mode=track",
        "tagline": "订阅各种资讯源，逐条出笔记",
        "detail": "订阅 RSS/Atom、博客、播客、YouTube 频道，或者贴微信公众号文章，新内容逐条整理成笔记和小结，"
                  "再合成简报。适合来源杂、按条读的信息流。",
        "tasks": ["逐条小结", "汇总", "按发布日期命名", "导入已有目录重跑"],
    },
    {
        "key": "review",
        "name": "定期复盘",
        "path": "/review/",
        "tagline": "回头看读过的、一个主题的演变、当初的判断",
        "detail": "按电脑和手机上的阅读记录做阅读复盘；按主题理出来龙去脉；把较早节目里嘉宾的判断和预测，"
                  "对照后来的内容看应验了没有。写进笔记库，手机上也能看。",
        "tasks": ["阅读复盘", "主题来龙去脉", "观点检验"],
    },
]

hub = Flask(__name__, static_folder=None)
web_guard.install(hub)


@hub.route("/")
def index():
    return send_from_directory(os.path.join(ROOT, "static"), "index.html")


@hub.route("/static/<path:fname>")
def static_files(fname):
    return send_from_directory(os.path.join(ROOT, "static"), fname)


@hub.route("/api/apps")
def api_apps():
    return jsonify(APPS)


@hub.route("/settings")
def settings_page():
    return send_from_directory(os.path.join(ROOT, "static"), "settings.html")


@hub.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    """GET：保存的设置 + 实际生效的值和来源 + 各后端 key 的状态（只有状态，没有内容）。
    POST：{"settings": {...}}，完整或部分都行，校验通过才写；跨站请求由 web_guard 挡掉。"""
    if request.method == "POST":
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("settings"), dict):
            return jsonify({"error": "请求格式不对，应该是 {\"settings\": {...}}"}), 400
        try:
            core_settings.save(data["settings"])
        except core_settings.SettingsError as e:
            return jsonify({"error": "有几项没通过校验，没有保存", "errors": e.errors}), 400
        except OSError as e:
            return jsonify({"error": f"写设置文件失败：{e}"}), 500
    return jsonify(core_settings.describe())


@hub.route("/api/sync", methods=["GET", "POST"])
def api_sync():
    """GitHub 同步。GET：仓库地址、是否在同步、上一次的结果；POST：现在同步一次（后台跑）。"""
    if request.method == "POST":
        if not github_sync.repo_url():
            return jsonify({"error": "先在上面填好 GitHub 仓库地址并保存"}), 400
        github_sync.start()
    return jsonify(dict(github_sync.status(), remote_tasks=remote_tasks.status()))


def _other_jobs() -> int:
    """各模块在跑的任务，不算数据清理（数据清理问本机模型前看它，自己不能挡自己）。
    全部从任务注册表（core/jobs.REGISTRY）数：剪藏任务位、补标签、数据清理、出报告、复盘，
    以及会议整理的会议/节目（summit）、轻量任务（summit_simple）、信息跟进（track）、转写批次（transcribe）。
    手机交来的组合任务（remote，E3）：清理类的不算（它自己就要等「没有别的任务」，数它就永远等不到）；
    别的照数，夹在两个子任务之间的空档也算（core/services/remote_run.blocking_count）。"""
    return core_jobs.REGISTRY.active_count(exclude=("cleanup", remote_run.JOB_KIND)) + remote_run.blocking_count()


def _job_count() -> int:
    return core_jobs.REGISTRY.active_count()


def _syncing() -> bool:
    """在不在同步（GitHub、数据线）：定期清理这时候不做。"""
    cable = cable_sync.status()
    return bool(github_sync.status().get("running") or cable.get("running") or cable.get("tasks_running"))


# 阅读页的 busy_jobs 由 read 插件接上（server/plugins._attach_reader）
# 阅读页补摘要、翻译（clip_capture.start_fill）时看一眼复盘那边：本机 Ollama 时有复盘、讨论、追问在跑就先不补
clip_capture.review_jobs = lambda: core_jobs.REGISTRY.count("review")
# 数据清理：有任务在跑时不清理、不问本机模型；正在同步时不做定期清理
cleanup.configure(busy_jobs=_other_jobs, syncing=_syncing)


@hub.route("/api/activity")
def api_activity():
    """Mac App 用：有任务在跑时不让电脑休眠，退出前也要提醒。"""
    jobs = _job_count()
    cable = cable_sync.status()
    # 在同步什么，说清楚：以前只有一个「正在同步」，GitHub 推大提交时看着像手机一直没同步完
    syncs = []
    gh = github_sync.status()
    if gh.get("running"):
        syncs.append(gh.get("phase") or "推到 GitHub")
    if cable.get("running") and not cable.get("quick"):
        syncs.append(f"跟手机同步：{cable.get('phase') or '开始'}")
    # 手机：上次看过手机是什么时候、带回了什么（每分钟看一眼发件箱那种不算「正在同步」，一两秒就完）
    checked = cable.get("checked") or {}
    phone = {}
    if checked.get("finished_at"):
        phone = {"device": checked.get("device") or "", "device_id": checked.get("device_id") or "",
                 "at": checked["finished_at"], "ok": bool(checked.get("ok")), "error": checked.get("error") or "",
                 "saved": checked.get("saved") or 0, "tasks": checked.get("tasks_received") or 0,
                 "checking": bool(cable.get("running"))}
    # spark_home：这个服务的运行状态放在哪（core/paths）。tools/migrate_state.py 用它认出服务跑的是 B9 以后的代码、
    # 跟工具用的是同一个 SPARK_HOME；没有这个字段说明服务还是老代码，迁移工具不动手
    return jsonify({"jobs": jobs, "syncing": bool(syncs), "syncs": syncs, "phone": phone,
                    "phone_tasks": bool(cable.get("tasks_running")), "spark_home": core_paths.spark_home()})


@hub.route("/api/public-link", methods=["GET"])
def api_public_link():
    """公共服务器（core/public_link.py）：连接状态、上次同步结果、待确认的同一节目。没连时只有 configured=False。"""
    return jsonify(public_link.status())


@hub.route("/api/public-link/connect", methods=["POST"])
def api_public_link_connect():
    """{url, email, password}：登录成功才存钥匙串和设置。密码不经过 /api/settings，也不写日志。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请求格式不对"}), 400
    out, code = public_link.connect(str(data.get("url") or ""), str(data.get("email") or ""), str(data.get("password") or ""))
    return jsonify(out), code


@hub.route("/api/public-link/disconnect", methods=["POST"])
def api_public_link_disconnect():
    return jsonify(public_link.disconnect())


@hub.route("/api/public-link/sync", methods=["POST"])
def api_public_link_sync():
    if not public_link.trigger():
        return jsonify({"error": "还没有连接公共服务器"}), 400
    return jsonify(public_link.status())


@hub.route("/api/public-link/count", methods=["POST"])
def api_public_link_count():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
        return jsonify({"error": "要写 enabled: true 或 false"}), 400
    return jsonify(public_link.set_counting(data["enabled"]))


@hub.route("/api/public-link/merge", methods=["POST"])
def api_public_link_merge():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("accept"), bool) or not isinstance(data.get("sub_id"), str):
        return jsonify({"error": "要写 sub_id 和 accept"}), 400
    out, code = public_link.answer_merge(data["sub_id"], data["accept"])
    return jsonify(out), code


@hub.route("/api/public-link/suggestions", methods=["GET"])
def api_public_link_suggestions():
    out, code = public_link.suggestions()
    return jsonify(out), code


@hub.route("/api/public-link/suggestions", methods=["POST"])
def api_public_link_suggest():
    """{kind: podcast|track, url, title?, reason?}：向公共服务器建议一个订阅。链接只发给公共服务器，不写日志。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请求格式不对"}), 400
    out, code = public_link.suggest(data.get("kind"), data.get("url"), data.get("title"), data.get("reason"))
    return jsonify(out), code


@hub.route("/api/public-link/suggestions/<suggestion_id>", methods=["DELETE"])
def api_public_link_withdraw(suggestion_id):
    out, code = public_link.withdraw_suggestion(suggestion_id)
    return jsonify(out), code


@hub.route("/api/public-share/notes", methods=["GET"])
def api_public_share_notes():
    """阅读页「公开我的笔记」：?path= 这篇文章里每条批注、读后感的状态。只读本地。"""
    out, code = public_share.notes_view(request.args.get("path", ""))
    return jsonify(out), code


@hub.route("/api/public-share/notes", methods=["POST"])
def api_public_share_note_act():
    """{path, key, action: publish|update|withdraw}：用户点按钮才会走到这里，没有自动公开。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请求格式不对"}), 400
    out, code = public_share.act_note(str(data.get("path") or ""), data.get("key"), data.get("action"))
    return jsonify(out), code


@hub.route("/api/public-share/clip", methods=["GET"])
def api_public_share_clip():
    out, code = public_share.clip_view(request.args.get("path", ""))
    return jsonify(out), code


@hub.route("/api/public-share/clip", methods=["POST"])
def api_public_share_clip_post():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请求格式不对"}), 400
    out, code = public_share.share_clip(str(data.get("path") or ""))
    return jsonify(out), code


@hub.route("/api/sync/stop", methods=["POST"])
def api_sync_stop():
    """暂停 GitHub 同步：停掉正在推的 git，推上去的批次留着，下次「现在同步」接着推剩下的。"""
    github_sync.stop()
    return jsonify(dict(github_sync.status(), remote_tasks=remote_tasks.status()))


@hub.route("/api/sync/tasks", methods=["POST"])
def api_sync_tasks():
    """设置页「现在检查」：马上看一轮手机上添加的任务（后台跑，结果在 /api/sync 的 remote_tasks 里）。"""
    problem = remote_tasks.trigger()
    if problem:
        return jsonify({"error": problem}), 400
    return jsonify(dict(github_sync.status(), remote_tasks=dict(remote_tasks.status(), checking=True)))


@hub.route("/api/cable", methods=["GET", "POST"])
def api_cable():
    """数据线同步到手机。GET：能同步的设备和上一次的结果；POST {"device": id}：现在同步（后台跑）。"""
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        problem = cable_sync.start(str(data.get("device") or ""), quick=bool(data.get("quick")))
        if problem:
            return jsonify({"error": problem}), 400
    try:
        devices, device_error = cable_sync.list_devices(), ""
    except cable_sync.CableError as e:
        devices, device_error = [], str(e)
    # simulators：开发开关（SPARK_CABLE_SIMULATORS=1）开没开，没开时设置页不显示模拟器相关的入口
    return jsonify(dict(cable_sync.status(), devices=devices, device_error=device_error,
                        simulators=cable_sync.simulators_allowed()))


@hub.route("/cleanup")
def cleanup_page():
    return send_from_directory(os.path.join(ROOT, "static"), "cleanup.html")


@hub.route("/api/cleanup")
def api_cleanup():
    """数据清理：设置、上次结果、最近一次扫描、在跑的后台任务。"""
    try:
        return jsonify(cleanup.status())
    except cleanup.CleanupError as e:
        return jsonify({"error": str(e)}), 500


@hub.route("/api/cleanup/config", methods=["POST"])
def api_cleanup_config():
    data = request.get_json(silent=True) or {}
    try:
        cleanup.set_config(str(data.get("schedule") or ""))
    except cleanup.CleanupError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(cleanup.status())


@hub.route("/api/cleanup/confirm", methods=["POST"])
def api_cleanup_confirm():
    """数据清理的记录坏过：你在页面上确认之后，定期清理接着做。"""
    return jsonify(cleanup.confirm_state())


@hub.route("/api/cleanup/confirm_edits", methods=["POST"])
def api_cleanup_confirm_edits():
    """修改记录坏过：你确认「手机废纸篓里的文章可能失去图片保护，仍要继续」之后，清理才接着移图片。"""
    return jsonify(cleanup.confirm_edits())


@hub.route("/api/cleanup/release", methods=["POST"])
def api_cleanup_release():
    """POST {"doc": 相对路径}：手机上已经没有这篇了，去掉墓碑里它记着的图片（不移走图片）。"""
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(cleanup.release_held(str(data.get("doc") or "")))
    except cleanup.CleanupError as e:
        return jsonify({"error": str(e)}), 400


@hub.route("/api/cleanup/run", methods=["POST"])
def api_cleanup_run():
    """POST {"kind": "scan"} 深度扫描；{"kind": "regular"} 现在做一次定期清理；
    {"kind": "apply", "choices": {...}} 按选择清理（见 core/cleanup.apply）。都在后台跑。"""
    data = request.get_json(silent=True) or {}
    kind = data.get("kind")
    if kind not in ("scan", "regular", "apply"):
        return jsonify({"error": "kind 只能是 scan / regular / apply"}), 400
    choices = data.get("choices") if isinstance(data.get("choices"), dict) else {}
    try:
        cleanup.start_job(kind, choices)
    except cleanup.CleanupError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify(cleanup.status())


@hub.route("/api/cleanup/image")
def api_cleanup_image():
    """清理页的缩略图：只给 attachments/ 里的图片。"""
    from flask import send_file
    from core import vault
    root = os.path.realpath(vault.vault_root())
    full = cleanup._safe_target(root, str(request.args.get("path") or ""))
    if not full or full.lower().endswith(".svg"):
        return jsonify({"error": "没有这张图"}), 404
    return send_file(full, max_age=0)


@hub.route("/api/model_catalog", methods=["GET", "POST"])
def api_model_catalog():
    """模型下拉框的 Anthropic 模型目录。GET 用缓存（后台每天刷新）；POST 立即联网刷新一次。"""
    if request.method == "POST":
        model_catalog.refresh()
    return jsonify(model_catalog.catalog(allow_fetch=not os.path.exists(model_catalog.cache_path())))


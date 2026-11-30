"""
notes2insight 本地 GUI 服务。

平时由仓库根目录的 spark.py 统一挂在 /notes 下启动（python3 spark.py）。
只调试这一个 app 时在仓库根目录跑：
    python3 -m apps.notes2insight.server
然后打开浏览器访问 http://127.0.0.1:8766
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import uuid

from flask import Flask, jsonify, redirect, request, send_from_directory

from . import activity
from . import deck
from . import deck_theme
from . import link_import
from . import llm
from . import pipeline
from . import search
from . import uploads
from . import vault
from core import fs_browse
from core import github_sync
from core import llm_gate
from core import web_guard
from core import common_static
from core import jobs as jobs_util
from core import keys as core_keys
from core import llm_config
from core import model_catalog
from core import settings as core_settings
from core import vault as core_vault

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
# 没有设置时的内置默认；运行时一律用下面两个函数取，设置页改了立刻生效、不用重启
DEFAULT_OUTPUT_DIR = os.path.join(vault.DEFAULT_VAULT, "output")


def _default_root() -> str:
    """笔记库：环境变量 SPARK_VAULT > 设置 > 默认位置（core/vault.py）。"""
    return core_vault.vault_root()


def _default_output_dir() -> str:
    """报告目录：设置里的笔记洞察报告目录 > 笔记库/output。"""
    return core_settings.output_dir("notes")
PORT = int(os.environ.get("NOTES2INSIGHT_PORT", "8766"))

app = Flask(__name__, static_folder=None)


def _deck_csp(path: str):
    """演示页是刻意做成自包含的单文件（拷到哪都能开），它的脚本只能内联；
    只在这一种页面放宽 script-src，并且比主界面更窄（默认全禁，不许发请求），不影响主界面。"""
    if path.startswith("/deck/"):
        return {"default-src": "'none'", "script-src": "'unsafe-inline'",
                "style-src": "'unsafe-inline'", "connect-src": None}
    return None


web_guard.install(app, csp_for_path=_deck_csp)
common_static.register(app)
# 每个文件已经在 uploads.py 里限了 30MB，但那道检查是读完整个文件之后才做的；
# 这里在请求层再挡一道，防止有人一次拖几百 MB 进来把内存吃满才发现超限。
# 300MB 留了够用的余量（正常一批不超过十来个 PDF）。
app.config["MAX_CONTENT_LENGTH"] = 300 * 1024 * 1024


@app.errorhandler(413)
def _too_large(_e):
    # 默认会返回一个 HTML 错误页；这个 app 的前端一律 await r.json()，不处理会在
    # 解析 JSON 那一步报一个无关的错误，看不出真正原因是文件太大了。
    return jsonify({"error": "这批文件加起来太大了（超过 300MB），分批拖入"}), 413

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
JOB_RETENTION_SECONDS = 24 * 3600
MAX_COMPLETED_JOBS = 20
# 生成报告、检索、导入链接这几种要跑好几分钟、一路调模型或抓网页的任务，同时
# 最多跑这么多个；多了只会互相抢模型额度和网络，谁都跑不快。生成演示只调一次
# 模型，不占名额。
MAX_RUNNING_JOBS = 3
HEAVY_JOBS = jobs_util.JobSlots(MAX_RUNNING_JOBS)
# 任务注册表（core/jobs.REGISTRY）：报告、检索、导入链接、演示都登记成 notes 这一类；/api/activity 从那里数。
# table 每次现取（测试会整个换掉 JOBS）；JOBS_LOCK 别整个替换，注册表在登记时就固定了这把锁。
jobs_util.REGISTRY.register("notes", table=lambda: JOBS, lock=JOBS_LOCK)


def _prune_jobs_locked(now: float | None = None, table: dict | None = None) -> None:
    """已完成的按类型各留 MAX_COMPLETED_JOBS 个：以前混在一起留 20 个，做几次检索 / 导入 /
    演示就把报告任务挤出去了，报告的「打开演示」「下载」链接（按 job_id）跟着 404，
    而文件其实还在。调用方负责加锁（REGISTRY.start 的 admit 在 JOBS_LOCK 里调）。table 不给就是 JOBS。"""
    table = JOBS if table is None else table
    by_kind: dict[str, dict[str, dict]] = {}
    for jid, job in table.items():
        by_kind.setdefault(job.get("kind") or "", {})[jid] = job
    for group in by_kind.values():
        before = set(group)
        jobs_util.prune_finished(group, retention_seconds=JOB_RETENTION_SECONDS,
                                 max_completed=MAX_COMPLETED_JOBS, now=now)
        for jid in before - set(group):
            table.pop(jid, None)


def _admit(table: dict) -> None:
    """REGISTRY.start 的 admit：放进新记录前清旧记录。出报告这边不在这里查忙，名额由 HEAVY_JOBS 管。"""
    _prune_jobs_locked(table=table)


def _job(job_id: str) -> jobs_util.JobHandle:
    return jobs_util.REGISTRY.handle("notes", job_id)


def _stop_flag(job_id: str):
    """当 stop_flag 传：任务记录里 stop_requested 为真就该停；记录不在表里当不停。"""
    return _job(job_id).should_stop


def _busy_response():
    return jsonify({"error": HEAVY_JOBS.busy_message()}), 429


@app.route("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/static/<path:fname>")
def static_files(fname):
    return send_from_directory(STATIC_DIR, fname)


@app.route("/api/model_catalog")
def api_model_catalog():
    """模型下拉框里的 Anthropic 模型（官方 / OpenRouter），后台每天刷新，见 core/model_catalog。
    还没有缓存（第一次用）时现拉一次。"""
    return jsonify(model_catalog.catalog(allow_fetch=not os.path.exists(model_catalog.cache_path())))


@app.route("/api/env")
def api_env():
    return jsonify({
        "claude_cli_found": shutil.which("claude") is not None,
        "anthropic_installed": _anthropic_installed(),
        "env_api_key": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "keys_dir": llm.KEYS_DIR,
        "key_file_anthropic": bool(llm.read_key_file("anthropic")),
        "key_file_openrouter": bool(llm.read_key_file("openrouter")),
        "default_vault": _default_root(),
        "default_output": _default_output_dir(),
        # 设置页（/settings）里保存的默认值；from_settings 标出哪些是明确存过的——
        # 这些项不再让浏览器里记住的上次值盖过去
        "defaults": core_settings.app_defaults("cli", ("notes",)),
        "ollama_models": llm.list_ollama_models(),
        "max_notes": pipeline.MAX_NOTES,
        "depths": [{"key": k, "label": v["label"], "words": v["words"], "clusters": v["clusters"]}
                   for k, v in pipeline.DEPTH_PRESETS.items()],
        # 前端估算调用次数用的常量，跟 pipeline.estimate_calls() 同一套
        "estimate": {"chunk_chars": pipeline.CHUNK_CHARS,
                     "framework_batch_chars": pipeline.FRAMEWORK_BATCH_CHARS,
                     "card_chars": pipeline.EST_CARD_CHARS},
    })


def _anthropic_installed() -> bool:
    try:
        import anthropic  # noqa: F401
        return True
    except ImportError:
        return False


@app.route("/api/browse_dir", methods=["POST"])
def api_browse_dir():
    data = request.get_json(force=True) or {}
    path = data.get("path") or ""
    try:
        entries = fs_browse.browse_dir_suggestions(path)
    except Exception:  # noqa: BLE001
        entries = []
    return jsonify({"entries": entries})


@app.route("/api/dir_plausible", methods=["POST"])
def api_dir_plausible():
    data = request.get_json(force=True) or {}
    path = data.get("path") or ""
    try:
        plausible = fs_browse.dir_plausible(path)
    except Exception:  # noqa: BLE001
        plausible = False
    return jsonify({"plausible": plausible})


@app.route("/api/notes")
def api_notes():
    refresh = request.args.get("refresh") == "1"
    try:
        root = _root_dir(request.args)
        notes = vault.scan(root, use_cache=not refresh)
    except (FileNotFoundError, ValueError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({
        "root": root,
        "count": len(notes),
        "folders": vault.folder_tree(notes),
        "notes": notes,
    })


_SESSION_ID_RE = re.compile(r"^[0-9a-f]{32}$")


@app.route("/api/upload", methods=["POST"])
def api_upload():
    """拖入文件生成报告的入口：files 落到一个临时目录，返回的 notes 跟
    /api/notes 扫描出来的笔记长得一样，前端可以直接勾选、直接喂给 /api/run——
    只是 root 换成了这个临时目录，不是真正的笔记库，所以这批文件不会进库。

    session 由前端在同一个页面会话里复用，好让分几次拖拽的文件落进同一批；
    只在它确实是我们之前发过的那种 32 位十六进制字符串时才信任，否则一律
    现开一个新的——这个值最终会拼进磁盘路径，不能让客户端随便指定。
    """
    session_id = request.form.get("session", "")
    if not _SESSION_ID_RE.match(session_id):
        session_id = uuid.uuid4().hex

    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "没有收到文件"}), 400

    batch = [(f.filename or "未命名文件", f.read()) for f in files]
    uploads.prune_old_batches()
    dest_dir = os.path.join(uploads.UPLOADS_ROOT, session_id)
    try:
        notes, errors = uploads.save_batch(dest_dir, batch)
    except uploads.UploadError as e:
        return jsonify({"error": str(e)}), 400

    return jsonify({
        "session": session_id,
        "root": dest_dir,
        "notes": notes,
        "errors": errors,
    })


@app.route("/api/import_links", methods=["POST"])
def api_import_links():
    """从一段自由文本（或者就是一个链接）里批量提取链接，抓取成笔记——跟
    /api/upload 是同一个 session/临时目录，返回形状也一样，前端可以合并到
    同一份列表里，不用区分"这篇笔记是拖进来的还是导进来的"。
    """
    data = request.get_json(force=True) or {}
    session_id = data.get("session", "")
    if not _SESSION_ID_RE.match(session_id):
        session_id = uuid.uuid4().hex

    text = data.get("text") or ""
    if not text.strip():
        return jsonify({"error": "请粘贴包含链接的文字"}), 400
    try:
        urls = link_import.extract_import_urls(text)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400

    youtube_root = None
    hosts = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"}
    if any((urllib.parse.urlsplit(u).hostname or "").lower() in hosts for u in urls):
        try:
            youtube_root = link_import.youtube_import.materials_directory(
                _out_dir(data),
                (data.get("topic") or "").strip())
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

    uploads.prune_old_batches()
    dest_dir = os.path.join(uploads.UPLOADS_ROOT, session_id)
    # 最多 40 条链接、每条订阅源最多 20 篇，逐篇抓正文可能要好几分钟——放到后台跑，
    # 前端轮询 /api/progress 看进度，完成后从 /api/result 取回 notes/errors
    if not HEAVY_JOBS.try_acquire():
        return _busy_response()
    job_id = _new_job("import_links", len(urls), f"准备抓取 {len(urls)} 条链接")

    def work():
        progress = _progress_fn(job_id)

        stop_flag = _stop_flag(job_id)

        try:
            notes, errors = link_import.import_urls(dest_dir, urls, progress, stop_flag=stop_flag, youtube_root=youtube_root)
            progress("done", len(urls), len(urls), f"导入完成：{len(notes)} 篇")
            _finish(job_id, ok=True, result={
                "session": session_id, "root": dest_dir, "notes": notes, "errors": errors,
                "youtube_materials_dir": youtube_root,
            })
        except link_import.Stopped:
            _finish(job_id, ok=False, stopped=True)
        except Exception as e:  # noqa: BLE001
            _finish(job_id, ok=False, error=str(e)[:800])

    HEAVY_JOBS.start(work)
    return jsonify({"job_id": job_id, "session": session_id, "root": dest_dir})


@app.route("/api/preview")
def api_preview():
    """预览一篇笔记的开头，方便勾选前确认内容。"""
    rel = request.args.get("path", "")
    try:
        root = _root_dir(request.args)
        text = vault.read_note(root, rel, max_chars=3000)
    except (OSError, ValueError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"path": rel, "text": text})


def _material_items(root: str, paths: list[str]) -> list[dict]:
    """任务记录里的材料清单：路径 + 标题。只读这几篇的开头取标题（不扫整个库，
    几百篇也就几毫秒）；读不到的用文件名顶上。"""
    try:
        titles = vault.note_titles(root, paths)
    except Exception:  # noqa: BLE001 —— 只是为了显示，读不到就用文件名，别耽误任务本身
        titles = {}
    return [{"path": p, "title": titles.get(p) or os.path.splitext(os.path.basename(p))[0]}
            for p in paths]


def _run_job(job_id: str, cfg: pipeline.RunConfig) -> None:
    stop_flag = _stop_flag(job_id)

    cfg.stop_flag = stop_flag
    progress = _progress_fn(job_id)
    try:
        with llm_gate.hold_for(
            cfg.backend, cfg.api_base, stop_flag,
            on_wait=lambda: progress("wait", 0, 1, f"⏳ {llm_gate.WAIT_MESSAGE}"),
        ):
            result = pipeline.run(cfg, progress)
        _finish(job_id, ok=True, result=result)
    except llm.Stopped:
        _finish(job_id, ok=False, stopped=True)
    except Exception as e:
        _finish(job_id, ok=False, error=str(e)[:800])


def _resolve_llm(data: dict):
    """解析后端 / Key / Base（规则见 core/llm_config，与 summit2md 共用）。
    返回 (params, None) 或 (None, (payload, status))。"""
    try:
        return llm_config.resolve(data, default_backend="cli"), None
    except llm_config.ConfigError as e:
        return None, (jsonify({"error": str(e)}), 400)


_FOCUS_FROM_TOPIC_PROMPT = """你在帮一个人把一句话主题，展开成一段"报告关注点"说明，
用来指导后续从笔记里摘取内容、写技术洞察报告。

主题：{topic}
{contexts}
写一段 2-4 句的中文关注点说明，具体到：报告应该覆盖哪几个角度/维度，
重点辨析哪些分歧或争议，应该回答读者的什么疑问。不要复述主题本身，
不要加标题、编号或 Markdown 格式，只输出这段说明文字。"""


@app.route("/api/focus_from_topic", methods=["POST"])
def api_focus_from_topic():
    """根据一句话主题自动生成一段更具体的关注点说明。这是单次模型调用、几秒钟就
    出结果，做成同步接口、不给停止/暂停按钮——前端在用户填完主题后自动触发，
    用户等一下就好，跟点"生成"那种要跑几分钟的任务不是一回事。"""
    data = request.get_json(silent=True) or {}
    topic = (data.get("topic") or "").strip()
    if not topic:
        return jsonify({"error": "主题为空"}), 400

    llm_params, err = _resolve_llm(data)
    if err:
        return err

    meaning = str(data.get("meaning") or "").strip()[:200]
    # 主题词在库里的原文片段：RSI 这类缩写光看字面会被理解成别的领域（相对强弱指标）
    contexts = ""
    if meaning:
        # 用户已经点选了含义：以它为准，不再给库里的片段，免得模型又按库里多数用法改回去
        contexts = f"用户确认这个主题指的是：{meaning}。就按这个含义写，不要改成别的意思。\n"
    else:
        try:
            root = _root_dir(data)
            out = _out_dir(data)
            exclude = os.path.relpath(out, root) if out.startswith(root + os.sep) else ""
            notes = [n for n in vault.scan(root)
                     if not (exclude and (n["folder"] == exclude or n["folder"].startswith(exclude + "/")))]
            snippets = search.topic_contexts(root, topic, notes)
        except BadDir as e:
            return jsonify({"error": str(e)}), 400
        except (OSError, ValueError):
            snippets = []
        if snippets:
            contexts = ("\n笔记库里出现这个词的原文片段：\n" + "\n".join(f"- {c}" for c in snippets) +
                        "\n主题是缩写或有多种含义时，按笔记库的语境理解（参考上面的原文片段），"
                        "不要套用别的领域的常见含义。\n")

    held = llm_gate.try_hold_for(llm_params["backend"], llm_params["api_base"])
    if held is None:
        return jsonify({"error": llm_gate.BUSY_MESSAGE}), 409
    try:
        with held:
            text = llm.complete(
                _FOCUS_FROM_TOPIC_PROMPT.format(topic=topic, contexts=contexts),
                llm_params["backend"],
                api_key=llm_params["api_key"],
                model=llm_params["model"],
                api_base=llm_params["api_base"],
                max_tokens=400,
                timeout=60,
            )
    except llm.LLMError as e:
        return jsonify({"error": str(e)}), 502

    return jsonify({"focus": text.strip()})


class BadParam(ValueError):
    pass


@app.errorhandler(BadParam)
def _bad_param(e):
    return jsonify({"error": str(e)}), 400


def _int_param(data: dict, key: str, default: int, lo: int, hi: int) -> int:
    """前端传来的数字参数：空着用默认值，填得不是数字就给一句能看懂的 400，
    不要让 int() 直接抛成 500；超出范围的收到边界上。"""
    raw = data.get(key)
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise BadParam(f"参数 {key} 应该是整数，收到的是 {raw!r}") from None
    return min(max(value, lo), hi)


def _norm(path: str) -> str:
    """路径比较用的键：realpath，再 NFC，再 casefold。macOS 的文件系统不分大小写，
    realpath 只改写软链那几段，/Private/etc 和 /private/etc 要当成同一个。
    只用来比较；要返回、要打开的路径保持请求里原来的写法。"""
    return unicodedata.normalize("NFC", os.path.realpath(os.path.expanduser(path))).casefold()


def _within(path: str, base: str) -> bool:
    """path 等于 base 或在 base 里面。比较前都先 _norm，且按目录边界比：
    /vault-evil 不算在 /vault 里面。"""
    p, b = _norm(path), _norm(base)
    return p == b or p.startswith(b.rstrip(os.sep) + os.sep)


# 请求里的笔记库 / 输出目录不能落在这些系统目录里（含目录本身）。
# 按 realpath 比较，所以 /etc、/var、/tmp 这些指向 /private 的软链也被挡住。
_SYSTEM_DIRS = ("/etc", "/private", "/var", "/usr", "/bin", "/sbin", "/System",
                "/Library", "/dev")
# 外置盘挂载点：/Volumes 本身和它下面第一层（盘的根目录）不行，盘里更深的目录可以
_VOLUMES = "/Volumes"


class BadDir(ValueError):
    """请求里的笔记库 / 输出目录没通过底线检查。"""


def _check_dir(raw: str, *, create: bool = False) -> str:
    """请求里传来的笔记库（root）或输出目录（output_dir）的底线检查，返回 realpath。
    不通过抛 ValueError，信息是一句中文加完整路径。规则按顺序：
    1. expanduser 后取 realpath（软链接先解开再判断）。
    2. 不能是文件系统根目录 "/"，不能是用户主目录本身（主目录下面的子目录可以）。
    3. 不能是 _VOLUMES 本身或它下面第一层（盘的根目录），盘里更深的目录可以。
       不能是 _SYSTEM_DIRS 里的目录或它们下面的路径。后者的例外只有两处，都是可核对的：
       服务自己建的上传目录 uploads.UPLOADS_ROOT 之下，和 tempfile.gettempdir() 之下
       （本机当前用户的临时目录，macOS 上在 /private/var/folders 里，测试的 tmp_path 也在这）。
    4. 必须是已存在的目录。create=True（会新建输出目录的场景：生成报告、检索、演示）
       时目录可以还不存在，但它的上一级必须是已存在的目录。"""
    real = os.path.realpath(os.path.expanduser((raw or "").strip()))
    shown = real
    if real == os.sep or _norm(real) == _norm("~"):
        raise BadDir(f"不能把根目录或用户主目录本身当作目录：{shown}")
    volumes = _norm(_VOLUMES)
    if _norm(real) == volumes or _norm(os.path.dirname(real)) == volumes:
        raise BadDir(f"不能使用系统目录（{_VOLUMES} 本身或盘的根目录）：{shown}")
    exempt = (_strictly_within(real, uploads.UPLOADS_ROOT)
              or _strictly_within(real, tempfile.gettempdir()))
    if not exempt and any(_within(real, d) for d in _SYSTEM_DIRS):
        raise BadDir(f"不能使用系统目录：{shown}")
    if os.path.isdir(real):
        return real
    if create and os.path.isdir(os.path.dirname(real)):
        return real
    raise BadDir(f"目录不存在：{shown}")


def _check_request_dir(raw: str, configured: str, *, create: bool = False) -> str:
    """请求里的目录等于设置里配好的那个（_norm 后相同）就放行：那是用户自己在设置页
    定的，不是请求参数新开的口子，目录还没建出来也照常。其余的走 _check_dir。
    返回 realpath（保持请求里的大小写）。"""
    if _norm(raw) == _norm(configured):
        return os.path.realpath(os.path.expanduser(raw))
    return _check_dir(raw, create=create)


def _strictly_within(path: str, base: str) -> bool:
    """path 在 base 里面且不等于 base。"""
    return _norm(path) != _norm(base) and _within(path, base)


def _out_dir(data: dict) -> str:
    # 展开 ~：不然 "~/报告" 会在服务的当前目录下建出一个字面叫 "~" 的文件夹
    # 先去空白再兜底：只填了空格也要落回默认目录，而不是 abspath("") 变成服务的当前目录
    raw = (data.get("output_dir") or "").strip() or _default_output_dir()
    _check_request_dir(raw, _default_output_dir(), create=True)
    return os.path.abspath(os.path.expanduser(raw))


def _root_dir(data: dict) -> str:
    """请求里的笔记库：空就用设置里的库，过一遍 _check_dir（必须已存在）。
    返回值保持原来的写法（abspath，不解软链），前端靠它跟材料来源的 root 比对。"""
    raw = (data.get("root") or "").strip() or _default_root()
    _check_request_dir(raw, _default_root())
    return os.path.abspath(os.path.expanduser(raw))


@app.route("/api/run", methods=["POST"])
def api_run():
    data = request.get_json(silent=True) or {}
    notes = data.get("notes") or []
    if not isinstance(notes, list) or not notes:
        return jsonify({"error": "没有勾选任何笔记"}), 400
    if len(notes) > pipeline.MAX_NOTES:
        return jsonify({"error": f"一次最多处理 {pipeline.MAX_NOTES} 篇，当前 {len(notes)} 篇"}), 400

    llm_params, err = _resolve_llm(data)
    if err:
        return err

    try:
        run_root, run_out = _root_dir(data), _out_dir(data)
    except BadDir as e:
        return jsonify({"error": str(e)}), 400

    focus = (data.get("focus") or "").strip() or (data.get("topic") or "").strip()
    cfg = pipeline.RunConfig(
        vault_root=run_root,
        notes=[str(p) for p in notes],
        focus=focus,
        depth=data.get("depth") or "standard",
        backend=llm_params["backend"],
        model=llm_params["model"],
        api_key=llm_params["api_key"],
        api_base=llm_params["api_base"],
        concurrency=_int_param(data, "concurrency", 3, 1, 16),
        timeout=_int_param(data, "timeout", 900, 30, 7200),
        output_dir=run_out,
        use_cache=bool(data.get("use_cache", True)),
        topic=(data.get("topic") or "").strip(),
        retrieval=data.get("retrieval") if isinstance(data.get("retrieval"), dict) else None,
        model_digest=(data.get("model_digest") or "").strip(),
        model_compose=(data.get("model_compose") or "").strip(),
        max_note_chars=_int_param(data, "max_note_chars", 0, 0, 10_000_000),
    )

    source = data.get("source") if data.get("source") in _MATERIAL_SOURCES else ""
    items = _material_items(cfg.vault_root, cfg.notes)
    if not HEAVY_JOBS.try_acquire():
        return _busy_response()
    job_id = uuid.uuid4().hex
    try:
        _register_report_job(job_id, cfg, notes, source, items)
        HEAVY_JOBS.start(_run_job, job_id, cfg)   # 线程起不来时它自己归还名额
    except BaseException:
        # 名额已经占了：登记任务时出任何意外都先还回去，不然泄漏够 limit 次就再也起不了任务
        with JOBS_LOCK:
            JOBS.pop(job_id, None)
        HEAVY_JOBS.release()
        raise
    return jsonify({"job_id": job_id})


def _register_report_job(job_id: str, cfg, notes: list, source: str, items: list) -> None:
    jobs_util.REGISTRY.start("notes", job_id, {
        "created_at": time.time(), "done": False, "ok": False, "kind": "report",
        "stage": "queued", "current": 0, "total": len(notes),
        "message": "任务已排队", "log": [], "note_count": len(notes),
        "topic": cfg.topic, "focus": cfg.focus, "depth": cfg.depth,
        # 这次用了哪些材料、怎么配的：刷新页面（?job=）或失败后重试时要能说清楚
        # 处理的是哪一批。只记路径、模型名这类，API Key / Base URL 一律不进任务记录。
        "materials": {
            "count": len(cfg.notes),
            "root": os.path.abspath(os.path.expanduser(cfg.vault_root)),
            "source": source,
            "items": items,
        },
        "retrieval": cfg.retrieval,
        "settings": {
            "backend": cfg.backend, "model": cfg.model,
            "model_digest": cfg.model_digest, "model_compose": cfg.model_compose,
            "depth": cfg.depth, "output_dir": cfg.output_dir,
            "use_cache": cfg.use_cache, "max_note_chars": cfg.max_note_chars,
        },
    }, admit=_admit)


# 前端「选笔记的方式」：按主题 / 手动勾选 / 本次导入（拖入文件、粘贴链接）。
# 别的页面（比如 Podcast 跟进）发起的任务不带这个字段，记成空字符串。
_MATERIAL_SOURCES = ("topic", "manual", "imported")
# 进度接口每 1.5 秒轮询一次，只带材料的前几篇；完整清单走 /api/job/<id>/materials
_MATERIALS_SAMPLE = 8


def _materials_summary(job: dict) -> dict | None:
    mats = job.get("materials")
    if not mats:
        return None
    return {"count": mats["count"], "root": mats["root"], "source": mats["source"],
            "sample": [dict(x) for x in mats["items"][:_MATERIALS_SAMPLE]]}


def _new_job(kind: str, total: int, msg: str) -> str:
    job_id = uuid.uuid4().hex
    jobs_util.REGISTRY.start("notes", job_id, {
        "created_at": time.time(), "done": False, "ok": False, "kind": kind,
        "stage": "queued", "current": 0, "total": total, "message": msg, "log": [],
    }, admit=_admit)
    return job_id


def _progress_fn(job_id: str):
    handle = _job(job_id)

    def progress(stage: str, cur: int, total: int, msg: str) -> None:
        def apply(job: dict) -> None:
            job["stage"] = stage
            job["current"] = cur
            job["total"] = total
            job["message"] = msg
            job["log"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
            del job["log"][:-200]
        handle.edit(apply)   # 记录已经不在表里就什么都不做（同原来）
    return progress


def _finish(job_id: str, *, ok: bool, result=None, error: str = "", stopped: bool = False) -> None:
    now = time.time()
    _job(job_id).edit(lambda job: job.update(done=True, ok=ok, result=result, error=error, stopped=stopped,
                                             finished_at=now))   # 记录已经不在表里就不记（同原来）
    github_sync.after_task()


@app.route("/api/search", methods=["POST"])
def api_search():
    data = request.get_json(silent=True) or {}
    topic = (data.get("topic") or "").strip()
    if not topic:
        return jsonify({"error": "请先填写主题"}), 400

    llm_params, err = _resolve_llm(data)
    if err:
        return err

    try:
        search_root, search_out = _root_dir(data), _out_dir(data)
    except BadDir as e:
        return jsonify({"error": str(e)}), 400

    params = {
        "root": search_root,
        "topic": topic,
        "backend": llm_params["backend"],
        "api_key": llm_params["api_key"],
        "model": llm_params["model"],
        "api_base": llm_params["api_base"],
        "date_from": (data.get("date_from") or "").strip(),
        "folder": (data.get("folder") or "").strip(),
        "candidates": _int_param(data, "candidates", search.DEFAULT_CANDIDATES, 1, 500),
        "do_screen": bool(data.get("screen", True)),
        "timeout": _int_param(data, "timeout", 300, 30, 7200),
        # 工具自己生成的报告默认不作为检索素材，免得越滚越自我引用
        "exclude_output": bool(data.get("exclude_output", True)),
        "output_dir": search_out,
    }

    try:
        params["sense"] = _parse_sense(data.get("sense")) if data.get("sense") else None
        params["senses"] = ([_parse_sense(x) for x in data.get("senses")[:4]]
                            if isinstance(data.get("senses"), list) and params["sense"] else None)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if not HEAVY_JOBS.try_acquire():
        return _busy_response()
    job_id = _new_job("search", 1, "检索任务已排队")

    stop_flag = _stop_flag(job_id)

    def work():
        try:
            progress = _progress_fn(job_id)
            root = os.path.abspath(os.path.expanduser(params["root"]))
            exclude = ""
            if params["exclude_output"]:
                out = os.path.abspath(os.path.expanduser(params["output_dir"]))
                if _within(out, root):
                    exclude = os.path.relpath(os.path.realpath(out), os.path.realpath(root))
            with llm_gate.hold_for(
                params["backend"], params["api_base"], stop_flag,
                on_wait=lambda: progress("wait", 0, 1, f"⏳ {llm_gate.WAIT_MESSAGE}"),
            ):
                result = search.find(
                    root, params["topic"], backend=params["backend"], api_key=params["api_key"],
                    model=params["model"], api_base=params["api_base"], date_from=params["date_from"],
                    folder=params["folder"], candidates=params["candidates"],
                    do_screen=params["do_screen"], timeout=params["timeout"],
                    exclude_folder=exclude, progress=progress, stop_flag=stop_flag,
                    activity=activity.recent_activity(os.path.abspath(os.path.expanduser(params["output_dir"]))),
                    sense=params["sense"], senses=params["senses"],
                )
            if result.get("need_choice"):
                progress("done", 1, 1, "主题有几种含义，请选一个")
            else:
                chosen = next((x for x in result.get("senses") or [] if x["key"] == result.get("chosen")), None)
                activity.record_search(params["topic"], chosen["label"] if chosen else "",
                                       result.get("meaning", ""), manual=bool(params["sense"]))
                progress("done", 1, 1, f"检索完成：{len(result['candidates'])} 篇候选")
            _finish(job_id, ok=True, result=result)
        except llm.Stopped:
            _finish(job_id, ok=False, stopped=True)
        except Exception as e:
            _finish(job_id, ok=False, error=str(e)[:800])

    HEAVY_JOBS.start(work)
    return jsonify({"job_id": job_id})


def _parse_sense(obj) -> dict:
    """前端回传的含义（用户点选的那个）：只认几个字段，检索词限量限长。"""
    if not isinstance(obj, dict):
        raise ValueError("sense 格式不对")
    terms = []
    for t in (obj.get("terms") or [])[:40]:
        if not isinstance(t, dict):
            raise ValueError("sense.terms 格式不对")
        term, weight = str(t.get("term") or "").strip(), t.get("weight")
        if isinstance(weight, bool) or weight not in (1, 2, 3):
            raise ValueError("sense.terms 的权重只能是 1、2、3")
        if 1 < len(term) <= 40:
            terms.append({"term": term, "weight": weight})
    if not terms:
        raise ValueError("sense 里没有检索词")

    def num(v):
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0

    return {"key": str(obj.get("key") or "A")[:2], "label": str(obj.get("label") or "")[:30],
            "meaning": str(obj.get("meaning") or "")[:200], "terms": terms,
            "est_recent": num(obj.get("est_recent")), "est_older": num(obj.get("est_older"))}


def _safe_report_path(raw: str, root: str, output_dir: str) -> str:
    """只允许读笔记库或输出目录里的 .md：这个服务虽然只监听 127.0.0.1，
    也不该让一个请求参数就能翻出任意文件。
    笔记库范围按设置里的库（不是请求里的 root——那个也是请求参数，传 "/" 就什么都能读）；
    请求里的输出目录兼容直接存放的旧报告，以及下一层主题目录中按规范命名的报告；
    不递归放行更深的目录。"""
    p = os.path.realpath(os.path.expanduser((raw or "").strip()))
    if not p.endswith(".md") or not os.path.isfile(p):
        raise ValueError("请选择一份 .md 报告")
    vault = os.path.realpath(os.path.expanduser(_default_root()))
    in_vault = p == vault or p.startswith(vault + os.sep)
    out = _check_request_dir(output_dir, _default_output_dir(), create=True) if output_dir else ""
    direct_output = bool(out) and os.path.dirname(p) == out
    topic_output = (bool(out) and os.path.dirname(os.path.dirname(p)) == out
                    and not os.path.basename(os.path.dirname(p)).startswith(".")
                    and os.path.basename(p).startswith("技术洞察报告_"))
    in_output = direct_output or topic_output
    if not (in_vault or in_output):
        raise ValueError("只能读取笔记库或输出目录里的报告")
    return p


@app.route("/api/reports")
def api_reports():
    """输出目录里已有的报告，供"为已有报告生成演示"用。"""
    try:
        out_dir = _out_dir(request.args)
    except BadDir as e:
        return jsonify({"error": str(e)}), 400
    rows = []
    try:
        files = []
        for name in os.listdir(out_dir):
            full = os.path.join(out_dir, name)
            if os.path.isdir(full) and not name.startswith(".") and not os.path.islink(full):
                files.extend(os.path.join(full, f) for f in os.listdir(full)
                             if f.startswith("技术洞察报告_") and f.endswith(".md"))
            elif name.endswith(".md"):
                files.append(full)
        for full in files:
            if not os.path.isfile(full) or os.path.islink(full):
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            rows.append({"name": os.path.relpath(full, out_dir), "path": full, "size": st.st_size, "mtime": st.st_mtime,
                         "has_deck": os.path.exists(full[:-3] + ".deck.html"),
                         "has_pptx": os.path.exists(full[:-3] + ".pptx")})
    except OSError as e:
        return jsonify({"error": f"读不到输出目录：{e}"}), 400
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return jsonify({"output_dir": out_dir, "reports": rows})


@app.route("/api/deck", methods=["POST"])
def api_deck():
    data = request.get_json(silent=True) or {}
    try:
        root = _root_dir(data)
        output_dir = _out_dir(data)
        md_path = _safe_report_path(data.get("path", ""), root, output_dir)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    # 排版要从整份报告里挑重点、写成一页页的数字和对比，默认跟成文模型走（便宜档写出来明显差一截）。
    # 先定下用哪个模型再交给 _resolve_llm 校验，否则"没填模型名"会指着一个这里根本不用的字段报错。
    model = ((data.get("model_deck") or "").strip() or (data.get("model") or "").strip()
             or (data.get("model_digest") or "").strip())
    llm_params, err = _resolve_llm({**data, "model": model})
    if err:
        return err
    model = llm_params["model"]
    timeout = _int_param(data, "timeout", 600, 30, 7200)
    vault_name = os.path.basename(os.path.realpath(os.path.expanduser(root)).rstrip(os.sep))
    want_pptx = bool(data.get("pptx"))
    reuse = bool(data.get("reuse"))
    if reuse and not os.path.exists(md_path[:-3] + ".deck.html"):
        return jsonify({"error": "这份报告还没有生成过演示，没法复用，请先生成一次"}), 400
    # 演示风格：一句话描述，空着就用默认的瑞士网格（复用已有演示时空着 = 沿用那份演示原来的风格）
    style_desc = str(data.get("style") or "").strip()[:500]

    job_id = _new_job("deck", 3, "演示生成已排队")
    _job(job_id).update(stop_requested=False)
    stop_flag = _stop_flag(job_id)

    def work():
        progress = _progress_fn(job_id)
        try:
            html_path = md_path[:-3] + ".deck.html"
            theme = None
            need_llm = (not reuse) or bool(style_desc)
            gate_ctx = (
                llm_gate.hold_for(
                    llm_params["backend"], llm_params["api_base"], stop_flag,
                    on_wait=lambda: progress("slides", 0, 3, f"⏳ {llm_gate.WAIT_MESSAGE}"),
                )
                if need_llm else contextlib.nullcontext()
            )
            with gate_ctx:
                if style_desc:
                    progress("slides", 0, 3, "按描述定演示风格")
                    theme = deck_theme.theme_from_description(
                        style_desc, backend=llm_params["backend"], api_key=llm_params["api_key"],
                        model=model, api_base=llm_params["api_base"], stop_flag=stop_flag)
                if reuse:
                    # 已经有演示了就把内嵌的幻灯片脚本读回来，补格式、换风格都不该再花一次写稿的调用
                    progress("slides", 1, 3, f"复用已有演示：{os.path.basename(html_path)}")
                    d = deck.load_deck_from_html(html_path)
                    if theme:
                        d["theme"] = theme
                    html = deck.render_html(d, vault_name=vault_name,
                                            report_filename=os.path.basename(md_path))
                else:
                    with open(md_path, "r", encoding="utf-8") as f:
                        md = f.read()
                    html, d = deck.generate(
                        md, backend=llm_params["backend"], api_key=llm_params["api_key"], model=model,
                        api_base=llm_params["api_base"], timeout=timeout,
                        vault_name=vault_name, report_filename=os.path.basename(md_path),
                        stop_flag=stop_flag, theme=theme,
                        # 先规划、再分组写稿，组数要规划完才知道；最后留一步渲染
                        progress=lambda done, total, msg: progress("slides", done, total + 1, msg),
                    )
            progress("slides", 2, 3, f"{len(d['slides'])} 页，正在渲染")
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html)

            result = {
                "path": html_path, "filename": os.path.basename(html_path),
                "report": os.path.basename(md_path), "title": d.get("title", ""),
                "slide_count": len(d["slides"]) + 1 + (1 if d.get("sources") else 0),
                "source_count": len(d.get("sources") or []),
                "outline_chars": d.get("outline_chars", 0),
                "model": "（复用已有脚本，未调用模型）" if reuse else (model or "（后端默认）"),
                "reused": reuse,
                "report_path": md_path,
                "theme": deck_theme.describe(d.get("theme")),
            }
            if want_pptx:
                progress("slides", 2, 3, "渲染 PPTX")
                pptx_path = md_path[:-3] + ".pptx"
                deck.render_pptx(d, pptx_path, vault_name=vault_name,
                                 report_filename=os.path.basename(md_path))
                result["pptx_path"] = pptx_path
                result["pptx_filename"] = os.path.basename(pptx_path)
            progress("done", 3, 3, "演示已生成：" + "、".join(
                x for x in (result["filename"], result.get("pptx_filename")) if x)
                + f"（风格：{deck_theme.clean_theme(d.get('theme'))['name']}）")
            _finish(job_id, ok=True, result=result)
        except llm.Stopped:
            _finish(job_id, ok=False, stopped=True)
        except Exception as e:
            _finish(job_id, ok=False, error=str(e)[:800])

    # 带上调用线程的闸门持有者身份（同 core/jobs.JobSlots.start）
    threading.Thread(target=llm_gate.carry(work), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/stop/<job_id>", methods=["POST"])
def api_stop_job(job_id):
    """只支持"停止"，不支持"暂停"——生成演示这类任务里能停的步骤本质是一次
    模型调用，暂停了再恢复跟重新发一次没区别，不给这个假选项。生成报告和生成
    演示的任务都会在每次模型调用前检查 stop_requested。"""
    # 不用 JobHandle.cancel：它对已结束的任务返回 False、还会多写 paused；这里照旧只标 stop_requested
    if not _job(job_id).edit(lambda job: job.update(stop_requested=True) or True, False):
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({"ok": True})


def _job_file(job_id: str, key: str) -> str:
    with JOBS_LOCK:
        job = JOBS.get(job_id) or {}
        result = job.get("result")
    return (result or {}).get(key, "") if isinstance(result, dict) else ""


def _job_deck_path(job_id: str) -> str:
    """任务对应的演示文件：演示任务就是它生成的那份；报告任务是报告旁边的同名 .deck.html。"""
    path = _job_file(job_id, "path")
    if path.endswith(".md"):
        path = path[:-3] + ".deck.html"
    return path if path.endswith(".deck.html") and os.path.isfile(path) else ""


# 老版本的演示带过 AI 配图，放在旁边的 x.deck.assets/ 里；新版不再配图，但老演示还得能显示
_DECK_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")


def _deck_assets_dirname(deck_name: str) -> str:
    return deck_name[:-len(".html")] + ".assets" if deck_name.endswith(".html") else deck_name + ".assets"


@app.route("/deck/<job_id>")
@app.route("/deck/<job_id>/")
def serve_deck(job_id: str):
    """在浏览器里直接打开演示（输出目录不在阅读页范围里时用这个）。落到
    /deck/<job>/<文件名> 上，演示里相对引用的配图（x.deck.assets/…）才解析得到。"""
    path = _job_deck_path(job_id)
    if not path:
        return "演示不存在或已过期，请到输出目录里直接打开 .deck.html", 404
    return redirect(f"{request.script_root}/deck/{job_id}/{urllib.parse.quote(os.path.basename(path))}")


@app.route("/deck/<job_id>/<path:sub>")
def serve_deck_file(job_id: str, sub: str):
    """演示本身，或者它旁边 .deck.assets/ 里的配图（只认图片后缀、不许跳出这个文件夹）。"""
    path = _job_deck_path(job_id)
    if not path:
        return "演示不存在或已过期，请到输出目录里直接打开 .deck.html", 404
    folder = os.path.dirname(path)
    name = os.path.basename(path)
    if sub == name:
        return send_from_directory(folder, name)
    assets = _deck_assets_dirname(name)
    head, _, fname = sub.partition("/")
    if head != assets or "/" in fname or not fname.lower().endswith(_DECK_IMAGE_EXTS) \
            or fname.startswith("."):
        return "找不到这个文件", 404
    return send_from_directory(os.path.join(folder, assets), fname)


@app.route("/deck/<job_id>/pptx")
def serve_deck_pptx(job_id: str):
    path = _job_file(job_id, "pptx_path")
    if not path or not os.path.isfile(path):
        return "这个任务没有生成 PPTX", 404
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=True)


@app.route("/api/jobs")
def api_jobs():
    """最近的任务，供页面刷新后恢复现场。"""
    try:
        limit = min(max(int(request.args.get("limit", 5)), 1), 20)
    except ValueError:
        limit = 5
    with JOBS_LOCK:
        rows = sorted(JOBS.items(), key=lambda kv: kv[1].get("created_at", 0), reverse=True)[:limit]
        out = []
        for jid, job in rows:
            item = {
                "job_id": jid,
                "kind": job.get("kind", "report"),
                "stage": job.get("stage"),
                "done": job.get("done"),
                "ok": job.get("ok"),
                "message": job.get("message", ""),
                "current": job.get("current", 0),
                "total": job.get("total", 0),
                "created_at": job.get("created_at", 0),
                "note_count": job.get("note_count", 0),
                "topic": job.get("topic", ""),
                "error": (job.get("error") or "")[:200],
            }
            r = job.get("result")
            if job.get("done") and job.get("ok") and isinstance(r, dict):
                item["title"] = r.get("title") or r.get("topic") or ""
                item["filename"] = r.get("filename", "")
            out.append(item)
    return jsonify({"jobs": out})


@app.route("/api/progress/<job_id>")
def api_progress(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "任务不存在或已过期"}), 404
        payload = {k: v for k, v in job.items() if k not in ("result", "materials", "retrieval")}
        if job.get("materials"):
            payload["materials"] = _materials_summary(job)
        if job.get("done") and job.get("ok") and isinstance(job.get("result"), dict):
            r = job["result"]
            payload["result"] = {k: v for k, v in r.items() if k not in ("content", "candidates")}
    # 结果页的链接要指对文件：报告 / 演示在不在、阅读页打不打得开。每次现查——
    # 演示可能是后来才生成的，输出目录的设置也可能改过
    res = payload.get("result")
    if isinstance(res, dict) and job.get("kind") in ("report", "deck"):
        md = res.get("report_path") or res.get("path") or ""
        if md.endswith(".md"):
            res["artifacts"] = _artifacts(md)
    return jsonify(payload)


def _reader_reachable(path: str) -> bool:
    """阅读页（/read）只读笔记库里 Spark/ 和 output/ 下的文件，路径里不能有点开头的目录。
    跟 apps/reader/server.py 的 open_path 同一套规则。"""
    real = os.path.realpath(path)
    for base in (core_vault.reports_dir(), core_vault.spark_dir()):
        b = os.path.realpath(base)
        if real.startswith(b + os.sep) and not any(
                p.startswith(".") for p in os.path.relpath(real, b).split(os.sep)):
            return True
    return False


def _artifacts(md_path: str) -> dict:
    deck_path = md_path[:-3] + ".deck.html"
    return {
        "report": {"path": md_path, "exists": os.path.isfile(md_path), "in_reader": _reader_reachable(md_path)},
        "deck": {"path": deck_path, "exists": os.path.isfile(deck_path),
                 "in_reader": _reader_reachable(deck_path)},
    }


@app.route("/api/job/<job_id>/download/<kind>")
def api_job_download(job_id: str, kind: str):
    """下载报告（.md）或它的演示（.deck.html）。文件路径只从任务记录里取，不收客户端传的路径。"""
    path = _job_file(job_id, "report_path") or _job_file(job_id, "path")
    if path.endswith(".deck.html"):
        path = path[:-len(".deck.html")] + ".md"
    if kind == "deck":
        path = path[:-3] + ".deck.html" if path.endswith(".md") else ""
    elif kind != "md":
        return jsonify({"error": "不支持的类型"}), 400
    if not path or not os.path.isfile(path):
        return jsonify({"error": "文件不存在（可能被移动或删除了）"}), 404
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=True)


@app.route("/api/job/<job_id>/materials")
def api_job_materials(job_id: str):
    """一个报告任务用到的完整材料清单和当时的设置：失败后「用同一批材料重试」、
    刷新后看这次处理的是哪些，都从这里取。"""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or not job.get("materials"):
            return jsonify({"error": "任务不存在或已过期"}), 404
        mats = job["materials"]
        return jsonify({
            "count": mats["count"], "root": mats["root"], "source": mats["source"],
            "items": [dict(x) for x in mats["items"]],
            "topic": job.get("topic", ""), "focus": job.get("focus", ""),
            "retrieval": job.get("retrieval"), "settings": dict(job.get("settings") or {}),
        })


@app.route("/api/result/<job_id>")
def api_result(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or not job.get("done") or not job.get("ok"):
            return jsonify({"error": "结果尚未就绪"}), 404
        return jsonify(job["result"])


def main() -> None:
    os.makedirs(STATIC_DIR, exist_ok=True)
    print(f"notes2insight 已启动：http://127.0.0.1:{PORT}")
    print(f"笔记库：{_default_root()}")
    try:
        app.run(host="127.0.0.1", port=PORT, threaded=True)
    except OSError as e:
        if getattr(e, "errno", None) in (48, 98):  # EADDRINUSE
            print(f"\n端口 {PORT} 已被占用。")
            print("如果是出报告页自己在跑，直接打开 http://127.0.0.1:%d 即可；" % PORT)
            print("否则换个端口：NOTES2INSIGHT_PORT=9000 python3 -m apps.notes2insight.server")
            raise SystemExit(1) from e
        raise


if __name__ == "__main__":
    main()

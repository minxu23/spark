"""
复盘（/review/）：阅读复盘、主题来龙去脉、观点检验。生成逻辑在 core/review.py，这里只有页面和任务表。
一次只跑一份复盘（每份要调一两次长文模型）。
"""

from __future__ import annotations

import os
import threading
import time
import uuid

from flask import Flask, jsonify, request, send_from_directory

from core import clip_capture
from core import clips
from core import common_static
from core import discuss
from core import jobs as core_jobs
from core import paper_read
from core import readlog
from core import review
from core import vault as core_vault
from core import web_guard
from core import services
from core.errors import ServiceError
from core.services import review_run

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
JOB_RETENTION_SECONDS = 6 * 3600

app = Flask(__name__, static_folder=None)
web_guard.install(app)
common_static.register(app)

JOBS: dict[str, dict] = {}
LOCK = threading.Lock()
# 一问一答的任务：讨论、论文的追问（core/paper_read.py，阅读页里发过来）。两种共用一个位子，不跟生成复盘抢
CHAT_KINDS = review_run.CHAT_KINDS
# 任务注册表（core/jobs.REGISTRY）：复盘、讨论、追问都登记成 review 这一类；/api/activity 和
# clip_capture.review_jobs 从那里数。table 每次现取（测试会换掉 JOBS）；LOCK 别整个替换，登记时就固定了。
core_jobs.REGISTRY.register("review", table=lambda: JOBS, lock=LOCK)


class _Refused(Exception):
    """admit 不让启动：带着返回给页面的提示。"""


def _prune(table: dict) -> None:
    for jid in [j for j, job in table.items() if job["done"] and time.time() - job["finished_at"] > JOB_RETENTION_SECONDS]:
        table.pop(jid, None)


def _admit(kind: str, params: dict, refuse) -> tuple:
    """在 LOCK 里（REGISTRY.start 的 admit）：清旧记录，refuse(表) 返回提示就不让启动，再占模型闸门。
    返回 (句柄, 闸门)；不让启动时抛 _Refused（带给页面的提示）。
    锁的顺序同原来：LOCK 在外；_one_at_a_time 里数剪藏任务位（clips 的锁）、占闸门都在 LOCK 里。"""
    from core import llm_gate
    got: dict = {}

    def admit(table: dict) -> None:
        _prune(table)
        message = refuse(table)
        if message:
            raise _Refused(message)
        held = llm_gate.try_hold_for(*llm_gate.default_target())
        if held is None:
            raise _Refused(llm_gate.BUSY_MESSAGE)
        got["held"] = held

    job_id = uuid.uuid4().hex[:12]
    handle = core_jobs.REGISTRY.start("review", job_id, {
        "id": job_id, "kind": kind, "params": params, "done": False, "ok": False, "stage": "排队",
        "error": "", "result": None, "created_at": time.time(), "finished_at": 0}, admit=admit)
    return handle, got["held"]


def _admit_and_start(kind: str, params: dict, refuse) -> tuple:
    """同 _admit：返回 (句柄, 闸门)；不让启动时返回 (None, 给页面的 429 回复)。讨论、追问用。"""
    try:
        return _admit(kind, params, refuse)
    except _Refused as e:
        return None, (jsonify({"error": str(e)}), 429)


def _run_in_thread(handle, held, fn, thread_name: str) -> None:
    """后台线程跑 fn(progress) → 结果，进度和收尾走句柄。线程起不来时放开闸门、记上错误，再抛出去。
    都用 handle.edit 不用 update：记录被删掉（测试清表）时什么都不做、不抛，同改前写闭包里的字典从不抛。"""
    def set_(**values) -> None:
        handle.edit(lambda job: job.update(values))

    def progress(text: str) -> None:
        set_(stage=text)

    def work() -> None:
        try:
            with held:
                result = fn(progress)
            set_(ok=True, result=result)
        except review.ReviewError as e:
            set_(error=str(e))
        except Exception as e:  # noqa: BLE001
            set_(error=f"意外错误：{e}")
        finally:
            set_(done=True, finished_at=time.time(), stage="")

    try:
        threading.Thread(target=work, daemon=True, name=thread_name).start()
    except BaseException:
        held.__exit__(None, None, None)
        set_(done=True, finished_at=time.time(), stage="", error="启动后台线程失败")
        raise


@app.route("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/static/<path:fname>")
def static_files(fname):
    return send_from_directory(STATIC_DIR, fname)


def _reader_url(path: str) -> str:
    """阅读页里打开这份复盘的地址：output/ 下的文件走 /read/r/…；迁移过（报告根在 Spark/报告/）走 /read/f/报告/…。"""
    from urllib.parse import quote
    spark = os.path.realpath(core_vault.spark_dir())
    real = os.path.realpath(path)
    if real.startswith(spark + os.sep):
        return f"/read/f/{quote(os.path.relpath(real, spark).replace(os.sep, '/'))}"
    rel = os.path.relpath(path, core_vault.reports_dir()).replace(os.sep, "/")
    return f"/read/r/{quote(rel)}"


@app.route("/api/list")
def api_list():
    """已经生成过的复盘，新的在前。"""
    d = review.out_dir()
    out = []
    for name in os.listdir(d) if os.path.isdir(d) else []:
        if not name.endswith(".md") or name.startswith("."):
            continue
        p = os.path.join(d, name)
        try:
            with open(p, encoding="utf-8") as f:
                first = f.readline().lstrip("# ").strip()
        except OSError:
            continue
        kind = "discuss" if name.startswith("复盘_讨论_") else next((k for k, label in (("reading", "_阅读_"), ("clips", "_剪藏_"), ("picked", "_综合_"), ("tag", "_主题综述_"), ("topic", "_主题_"), ("claims", "_观点检验_")) if label in name), "")
        out.append({"title": first or name[:-3], "kind": kind, "mtime": os.path.getmtime(p), "url": _reader_url(p)})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return jsonify(out[:50])


@app.route("/api/clips")
def api_clips():
    """综合小结要挑的剪藏，新存的在前。"""
    items = clips.load_clips()
    items.sort(key=lambda c: (c["clipped"], c["name"]), reverse=True)
    return jsonify([{"path": f"{clips.CLIPS_DIR}/{c['name']}", "title": c["title"], "source": c["source"],
                     "clipped": c["clipped"], "tags": c["tags"]} for c in items])


@app.route("/api/stats")
def api_stats():
    """表单旁边的提示：近 N 天电脑和手机上各读了多少篇。"""
    try:
        days = max(1, min(366, int(request.args.get("days") or 7)))
    except ValueError:
        days = 7
    events = readlog.load(time.time() - days * 86400)
    keys = {}
    for ev in events:
        k = (ev.get("show"), ev.get("entry")) if ev.get("show") else ev.get("path")
        keys.setdefault(k, set()).add(ev["source"])
    return jsonify({"days": days, "total": len(keys),
                    "desktop": sum(1 for s in keys.values() if "desktop" in s),
                    "phone": sum(1 for s in keys.values() if "phone" in s)})


def _one_at_a_time() -> bool:
    """模型后端是本地 Ollama 时，复盘和讨论不能同时跑（Ollama 同时收两个请求会把内存顶满）。"""
    try:
        return review.llm_config.resolve({}, default_backend="api")["backend"] == "ollama"
    except review.llm_config.ConfigError:
        return False


def _model_busy_elsewhere() -> bool:
    """本地 Ollama 时，阅读页那边（core/clip_capture：收剪藏、收论文、补摘要和翻译）有任务在跑也算占着模型。"""
    return clip_capture.active_count() > 0


@app.route("/api/run", methods=["POST"])
def api_run():
    # 逻辑在 core/services/review_run.run（手机任务也直接调它）；任务表、闸门、后台线程由下面的 _ReviewHost 提供
    try:
        return jsonify(review_run.run(request.get_json(silent=True)))
    except ServiceError as e:
        body, status = services.to_response(e)
        return jsonify(body), status


@app.route("/api/progress/<job_id>")
def api_progress(job_id: str):
    # 逻辑在 core/services/review_run.progress（手机任务也直接调它）；讨论、追问的任务也在这张表里，同一条路查
    try:
        return jsonify(review_run.progress(job_id))
    except ServiceError as e:
        body, status = services.to_response(e)
        return jsonify(body), status


# ---------------------------------------------------------------- 讨论（core/discuss.py）：任务表和轮询同 /api/run，
# 但和生成复盘分开计：一问一答几十秒，不该被一份在跑的复盘挡住；讨论自己一次只跑一个。

@app.route("/api/discuss", methods=["POST"])
def api_discuss():
    data = request.get_json(silent=True) or {}
    try:
        question = discuss.check_question(data.get("question"))
        history = discuss.clean_history(data.get("history"))
    except review.ReviewError as e:
        return jsonify({"error": str(e)}), 400
    tag = data.get("tag")
    if tag not in (None, "") and (not isinstance(tag, str) or len(tag.strip()) > 100):
        return jsonify({"error": "tag 应该是一个标签名"}), 400
    tag = (tag or "").strip()
    return _start_chat("discuss", lambda progress: _with_html(discuss.ask(question, history, tag, progress)))


def _with_html(result: dict) -> dict:
    """回答另带一份排好的 HTML（answer_html），对话框按 Markdown 显示（12-04：原来按纯文本，代码块的 ``` 露在外面）。
    用阅读页同一个 Markdown 排版（apps/read/server.render_markdown：原始 HTML 一律转义、危险链接改掉）；排不出来就不带，页面退回纯文本。"""
    try:
        from apps.read import server as read_server
        result = dict(result, answer_html=read_server.render_markdown(result.get("answer") or "", read_server._root())[1])
    except Exception:  # noqa: BLE001
        pass
    return result


def _start_chat(kind: str, ask) -> tuple:
    """一问一答的任务（讨论、追问）：同一时间只跑一个；本地模型时还要等复盘生成完。ask(progress) → 结果。"""
    def refuse(table: dict) -> str:
        if any(not job["done"] and job["kind"] in CHAT_KINDS for job in table.values()):
            return "上一个问题还在回答，等它结束再问"
        if _one_at_a_time() and any(not job["done"] for job in table.values()):
            return "有一份复盘在生成，本地模型一次只跑一件事，等它结束再问"
        if _one_at_a_time() and _model_busy_elsewhere():
            return "阅读页有剪藏、论文在写摘要或翻译，本地模型一次只跑一件事，等它结束再问"
        return ""

    handle, held = _admit_and_start(kind, {}, refuse)
    if handle is None:
        return held
    _run_in_thread(handle, held, ask, f"spark-{kind}")
    return jsonify({"job_id": handle.id}), 200


@app.route("/api/paper_ask", methods=["POST"])
def api_paper_ask():
    """论文的追问（阅读页发来）：path 是相对笔记库的「Spark/论文/x.md」，历史由页面带。任务表、轮询、互斥同讨论。
    存进本文不在这里：阅读页自己的 /read/api/paper_ask/save 写文件、重排正文。"""
    data = request.get_json(silent=True) or {}
    rel = data.get("path")
    try:
        question = discuss.check_question(data.get("question"))
        history = discuss.clean_history(data.get("history"))
        paper_read._paper_path(rel)
    except review.ReviewError as e:
        return jsonify({"error": str(e)}), 400
    return _start_chat("paper_ask", lambda progress: _with_html(paper_read.ask(rel, question, history, progress)))


@app.route("/api/discuss/save", methods=["POST"])
def api_discuss_save():
    """整段讨论存成一篇复盘：写到哪由服务端定（<报告根>/复盘/复盘_讨论_….md），请求里的只是内容。"""
    data = request.get_json(silent=True) or {}
    try:
        path = discuss.save(data.get("tag") or "", data.get("turns"))
    except review.ReviewError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        return jsonify({"error": f"写文件失败：{e}"}), 500
    return jsonify({"path": path, "url": _reader_url(path),
                    "rel": os.path.relpath(path, core_vault.vault_root()).replace(os.sep, "/")})


class _ReviewHost:
    """core/services/review_run 要的实现（ReviewHost）。每个方法现取本模块的全局：
    测试会换掉 JOBS、_one_at_a_time、_model_busy_elsewhere 这些。"""

    def one_at_a_time(self):
        return _one_at_a_time()

    def model_busy_elsewhere(self):
        return _model_busy_elsewhere()

    def admit_and_start(self, kind, params, refuse):
        try:
            return _admit(kind, params, refuse)
        except _Refused as e:   # 同改前：429 和那句话
            raise ServiceError(str(e), "busy") from e

    def run_in_thread(self, handle, held, fn, thread_name):
        _run_in_thread(handle, held, fn, thread_name)

    def reader_url(self, path):
        return _reader_url(path)


review_run.register(_ReviewHost())

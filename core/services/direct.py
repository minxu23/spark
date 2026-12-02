"""手机任务调服务函数的入口（决定 6，C6 第 5 小批：替掉原来 spark.py 里模拟 HTTP 请求的 local_call）。

core/remote_tasks.Runner 跑手机任务（GitHub Issue、数据线发件箱）、复盘的主题检索（core/review._search）都经这里。
每个方法对应原来的一条接口，返回跟走那个路由时一样的 (状态码, 内容)（core/services.call_direct）：
Runner 按状态码判断名额满（409、429）、出错（>= 400 时取 error 那句话），这套规矩和那句话都不变。

请求体怎么读、字段类型不对回几，跟各自的路由一致：
- summit2md：POST 是 get_json(force=True) or {}（没有请求体回 400），订阅列表、检查订阅是 get_json(silent=True)；
  app 把 TypeError/ValueError/AttributeError 转成 400 和那句话（GET 的状态接口也一样）。
- notes2insight、复盘：get_json(silent=True)，字段类型不对没有转成 400（走 HTTP 是 500）。

Ollama 闸门：服务函数在调用方的线程里跑；后台线程由名额对象起（core/jobs.JobSlots.start），带上调用线程的闸门
持有者身份（llm_gate.carry）。占着闸门的任务（复盘）在本线程里起的检索任务不会去等自己占着的闸门。
"""

from __future__ import annotations

import functools
from typing import Any, Optional

from core import services
from core.services import meeting_run, notes_run, review_run, subscription_run, transcribe_run

# notes2insight、复盘的路由：get_json(silent=True) or {}，字段类型不对没有转成 400
_SILENT_500 = {"body_mode": "silent", "bad_field_status": 500}


def _get(fn, *args, bad_field_status: int = 400) -> "tuple[int, Any]":
    """GET 类接口（状态、进度、结果）：没有请求体，参数在路径里。"""
    return services.call_direct(lambda _body: fn(*args), None, body_mode="silent", bad_field_status=bad_field_status)


class DirectServices:
    """原来手机任务经 local_call 调的那些接口，每个方法一条。方法名是 Runner 认的名字；测试换成假的时照这些名字实现。"""

    # ---- summit2md：读链接、会议任务
    def discover(self, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /summit/api/discover"""
        return services.call_direct(meeting_run.discover, body)

    def run_meeting(self, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /summit/api/run"""
        return services.call_direct(meeting_run.start, body)

    def meeting_status(self, job_id: str) -> "tuple[int, Any]":
        """GET /summit/api/status/<id>"""
        return _get(meeting_run.status, job_id)

    # ---- summit2md：订阅、信息跟进
    def subscriptions(self, kind: Any) -> "tuple[int, Any]":
        """GET /summit/api/subscriptions?kind="""
        return services.call_direct(lambda _body: subscription_run.list_subscriptions(kind), None, body_mode="silent")

    def check_subscription(self, sub_id: str, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /summit/api/subscriptions/<id>/check"""
        return services.call_direct(functools.partial(subscription_run.check, sub_id), body, body_mode="silent")

    def update_podcast(self, sub_id: str, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /summit/api/subscriptions/<id>/update"""
        return services.call_direct(functools.partial(subscription_run.update_podcast, sub_id), body)

    def track_run(self, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /summit/api/track/run"""
        return services.call_direct(subscription_run.track_run, body)

    def track_status(self, job_id: str) -> "tuple[int, Any]":
        """GET /summit/api/track/status/<id>"""
        return _get(subscription_run.track_status, job_id)

    # ---- notes2insight：检索、出报告
    def notes_search(self, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /insight/api/search"""
        return services.call_direct(notes_run.search, body, **_SILENT_500)

    def notes_run(self, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /insight/api/run"""
        return services.call_direct(notes_run.run, body, **_SILENT_500)

    def notes_progress(self, job_id: str) -> "tuple[int, Any]":
        """GET /insight/api/progress/<id>"""
        return _get(notes_run.progress, job_id, bad_field_status=500)

    def notes_result(self, job_id: str) -> "tuple[int, Any]":
        """GET /insight/api/result/<id>"""
        return _get(notes_run.result, job_id, bad_field_status=500)

    # ---- 复盘
    def review_run(self, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /review/api/run"""
        return services.call_direct(review_run.run, body, **_SILENT_500)

    def review_progress(self, job_id: str) -> "tuple[int, Any]":
        """GET /review/api/progress/<id>"""
        return _get(review_run.progress, job_id, bad_field_status=500)

    # ---- E3：手机交来的组合任务、转写批次（只有 /api/v1/tasks 用；core/remote_tasks.Runner 不调这几个）
    def remote_start(self, task_type: str, params: dict) -> "tuple[int, Any]":
        """POST /api/v1/tasks（link、check、report、image_cleanup）"""
        from core.services import remote_run   # 延迟导入：remote_run 导入 remote_tasks，remote_tasks 又延迟导入本模块
        return services.call_direct(lambda body: remote_run.start(task_type, body), params)

    def remote_progress(self, job_id: str) -> "tuple[int, Any]":
        from core.services import remote_run
        return _get(remote_run.progress, job_id)

    def transcribe_start(self, body: Optional[dict]) -> "tuple[int, Any]":
        """POST /summit/api/transcribe_queue/start；/api/v1/ 另外先查语音识别配没配好（require_asr）"""
        return services.call_direct(lambda _body: transcribe_run.start(require_asr=True), body, body_mode="silent")

    def transcribe_status(self, job_id: str) -> "tuple[int, Any]":
        """GET /summit/api/transcribe_queue/status/<id>"""
        return _get(transcribe_run.status, job_id)


DIRECT = DirectServices()

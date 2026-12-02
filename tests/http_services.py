"""测试用：照 core/services/direct.DirectServices 的方法名，每个方法走一次真的路由（werkzeug 测试客户端打整个 Spark）。

对照「直接调服务函数」和「走路由」返回的 (状态码, 内容) 一样。改前手机任务的 spark.local_call 没抽完的接口就是这样走的，
所以它也是「改前的行为」的参照。
"""

from __future__ import annotations

import urllib.parse


def via_http(method, path, body):
    """打一次 Spark 的路由，返回 (状态码, 取到的 JSON)。同改前的 local_call 走 werkzeug 那条路。"""
    import spark
    from werkzeug.test import Client
    resp = Client(spark.application).open(path, method=method, json=body)
    return resp.status_code, resp.get_json(silent=True)


def _q(value) -> str:
    return urllib.parse.quote(str(value), safe="")


class HttpServices:
    """方法名、参数同 DirectServices；每个方法走对应的路由。"""

    def discover(self, body):
        return via_http("POST", "/summit/api/discover", body)

    def run_meeting(self, body):
        return via_http("POST", "/summit/api/run", body)

    def meeting_status(self, job_id):
        return via_http("GET", f"/summit/api/status/{_q(job_id)}", None)

    def subscriptions(self, kind):
        return via_http("GET", "/summit/api/subscriptions" + ("" if kind is None else f"?kind={_q(kind)}"), None)

    def check_subscription(self, sub_id, body):
        return via_http("POST", f"/summit/api/subscriptions/{_q(sub_id)}/check", body)

    def update_podcast(self, sub_id, body):
        return via_http("POST", f"/summit/api/subscriptions/{_q(sub_id)}/update", body)

    def track_run(self, body):
        return via_http("POST", "/summit/api/track/run", body)

    def track_status(self, job_id):
        return via_http("GET", f"/summit/api/track/status/{_q(job_id)}", None)

    def notes_search(self, body):
        return via_http("POST", "/insight/api/search", body)

    def notes_run(self, body):
        return via_http("POST", "/insight/api/run", body)

    def notes_progress(self, job_id):
        return via_http("GET", f"/insight/api/progress/{_q(job_id)}", None)

    def notes_result(self, job_id):
        return via_http("GET", f"/insight/api/result/{_q(job_id)}", None)

    def review_run(self, body):
        return via_http("POST", "/review/api/run", body)

    def review_progress(self, job_id):
        return via_http("GET", f"/review/api/progress/{_q(job_id)}", None)


HTTP = HttpServices()

"""服务函数层（docs/电脑端演进方案.md 决定 6，C6）。

「开一个会议任务」这类逻辑写成普通函数：输入输出是普通的 dict，不认识 Flask，也不认识 HTTP。
网页的路由、手机任务都调同一个函数。拒绝请求时抛 core.errors.ServiceError，路由层按 HTTP_STATUS 转状态码。
手机任务（core/remote_tasks.Runner）经 core/services/direct 调这些函数，拿到跟走路由时一样的 (状态码, 内容)。

core/ 不 import apps/：服务函数要用 apps/ 里的实现（流水线、渲染、任务表）时，走 Hook 登记。
apps/ 的模块导入时把实现登记进来；没登记就调用直接抛 NotRegistered，不悄悄走空。
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable, Generic, Optional, TypeVar

from core import jobs
from core.errors import NotRegistered, ServiceError

_log = logging.getLogger("spark.services")

# ServiceError.kind → 路由返回的状态码。只有这一份，网页路由和手机任务（core/services/direct）都按它转。
HTTP_STATUS = {"invalid": 400, "not_found": 404, "conflict": 409, "busy": 429, "failed": 500}
_KIND_BY_STATUS = {status: kind for kind, status in HTTP_STATUS.items()}

T = TypeVar("T")


class Hook(Generic[T]):
    """一个由 apps/ 在启动时登记实现的接口。get() 没登记时抛 NotRegistered。"""

    def __init__(self, name: str, provider: str) -> None:
        self.name = name            # 这个接口是做什么的，报错时用
        self.provider = provider    # 该由谁登记，报错时用
        self._impl: Optional[T] = None
        self._lock = threading.Lock()

    def register(self, impl: T) -> None:
        """登记实现。同一个接口再登记就替换（模块被重新导入时）。"""
        if impl is None:
            raise ValueError(f"「{self.name}」不能登记成 None")
        with self._lock:
            self._impl = impl

    def unregister(self) -> Optional[T]:
        """去掉登记，返回原来的实现（测试用来验证没登记时报错）。"""
        with self._lock:
            impl, self._impl = self._impl, None
        return impl

    def get(self) -> T:
        with self._lock:
            impl = self._impl
        if impl is None:
            raise NotRegistered(f"「{self.name}」没有登记实现：{self.provider} 要在启动时登记")
        return impl


def to_response(err: ServiceError) -> tuple[dict, int]:
    """ServiceError → (返回内容, 状态码)。路由层用。带了 http_status 的原样回它。"""
    return err.body(), err.http_status or HTTP_STATUS[err.kind]


def error_from_response(body: dict, status: int) -> ServiceError:
    """apps/ 里原有的 (返回内容, 状态码) → ServiceError，状态码按 HTTP_STATUS 反查。实现登记进来时用。
    状态码对不上任何 kind 时：kind 记成 failed，http_status 留原状态码，返回内容和状态码都不变。"""
    kind = _KIND_BY_STATUS.get(status)
    extra = {k: v for k, v in body.items() if k != "error"}
    if kind is None:
        return ServiceError(body.get("error", ""), "failed", http_status=status, **extra)
    return ServiceError(body.get("error", ""), kind, **extra)


def _round_trip(value: Any) -> Any:
    """跟走 HTTP 一样过一遍 JSON：调用方和服务函数之间不共用对象，元组变列表、键变字符串。"""
    return json.loads(json.dumps(value))


def call_direct(fn: Callable[[Any], Any], body: Any, *, body_mode: str = "force",
                bad_field_status: int = 400) -> tuple[int, Any]:
    """手机任务（core/services/direct）直接调服务函数，返回跟走 HTTP 路由时一样的 (状态码, 内容)。

    对照的是 summit2md 路由的写法。请求体按 body_mode 读，跟那个路由一致：
    - "force"：`request.get_json(force=True) or {}`，没有请求体回 400；
    - "silent"：`request.get_json(silent=True)`，没有请求体就是 None，原样交给服务函数。
    ServiceError 按 HTTP_STATUS 转；TypeError/ValueError/AttributeError 是请求字段类型不对，回 400 和同一句话；
    别的异常回 500、内容 None（走 HTTP 时是 500 页面，取 JSON 拿到 None）。NotRegistered 不吞，直接抛。
    bad_field_status=500：那个 app 没有把字段类型不对转成 400（notes2insight），这三类异常也回 500、内容 None。"""
    if body_mode not in ("force", "silent"):
        raise ValueError(f"body_mode 只能是 force 或 silent，收到 {body_mode!r}")
    if bad_field_status not in (400, 500):
        raise ValueError(f"bad_field_status 只能是 400 或 500，收到 {bad_field_status!r}")
    if body_mode == "silent":
        data = None if body is None else _round_trip(body)
    elif body is None:
        return 400, None   # 走 HTTP 时空请求体被 Flask 拒成 400 页面，取 JSON 是 None
    else:
        data = _round_trip(body) or {}
    try:
        result = fn(data)
    except ServiceError as e:
        out, status = to_response(e)
        return status, _round_trip(out)
    except NotRegistered:
        raise
    except (TypeError, ValueError, AttributeError) as e:
        if bad_field_status == 500:
            _log.exception("服务函数出错：%s", getattr(fn, "__qualname__", fn))
            return 500, None
        # 同 summit2md 的 app.logger.exception：服务端真 bug 也走这里，堆栈要记下来
        _log.exception("服务函数处理失败：%s", getattr(fn, "__qualname__", fn))
        return 400, {"error": f"请求参数格式不对：{type(e).__name__}: {str(e)[:200]}"}
    except Exception:  # noqa: BLE001  同走 HTTP：记一笔日志，回 500
        _log.exception("服务函数出错：%s", getattr(fn, "__qualname__", fn))
        return 500, None
    return 200, _round_trip(result)


def read_job(kind: str, job_id: str, view: Callable[[dict], Any], missing: str) -> Any:
    """状态、进度这类轮询接口用：在这类任务的锁里对记录调 view(记录)，返回过一遍 JSON 的副本
    （同路由在锁里 jsonify：调用方拿到的东西跟任务表不共用对象）。
    记录不在表里或是空的（同改前的 `if not job`）抛 ServiceError(missing, not_found)。
    view 自己也可以抛 ServiceError（比如结果还没好）。"""
    sentinel = object()
    got = jobs.REGISTRY.handle(kind, job_id).edit(lambda job: _round_trip(view(job)) if job else sentinel, sentinel)
    if got is sentinel:
        raise ServiceError(missing, "not_found")
    return got

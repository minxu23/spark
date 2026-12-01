"""错误类型：任务本身有问题、重任务名额满了。（从 core/remote_tasks.py 搬来，原处转出。）"""

from __future__ import annotations


class TaskError(Exception):
    """任务本身有问题或跑失败了：原因写进 Issue。kind 带回手机（结果、状态评论里）：
    conflict 电脑上也改过、手机这一版存进了 note-conflicts；gone 电脑上已经没有这篇了；rejected 内容不合规、电脑收不了。"""

    def __init__(self, message: str = "", kind: str = "rejected"):
        super().__init__(message)
        self.kind = kind


class Busy(Exception):
    """重任务名额满了：这次先不接，过一会儿再来。"""


class ServiceError(Exception):
    """服务函数（core/services/）不接这个请求。message 是给人看的那句话，kind 是哪一类，extra 是一并带回的字段。

    kind：invalid 请求不对；not_found 要的东西不在了；conflict 跟眼下的状态冲突；busy 名额满了；failed 服务端没办成。
    服务函数不管 HTTP；路由层按 kind 转状态码（core/services.HTTP_STATUS），返回内容是 body()。"""

    KINDS = ("invalid", "not_found", "conflict", "busy", "failed")

    def __init__(self, message: str, kind: str = "invalid", *, http_status: int | None = None, **extra):
        if kind not in self.KINDS:
            raise ValueError(f"ServiceError 的 kind 只能是 {self.KINDS}，收到 {kind!r}")
        super().__init__(message)
        self.message = message
        self.kind = kind
        # 只在从 apps/ 原有的 (内容, 状态码) 转来、而状态码对不上任何 kind 时才有：路由层原样回这个状态码
        self.http_status = http_status
        self.extra = extra

    def body(self) -> dict:
        return {"error": self.message, **self.extra}


class NotRegistered(RuntimeError):
    """core/ 定义的接口没有登记实现就被调用了（实现在 apps/ 里，启动时登记）。直接报错，不悄悄走空。"""

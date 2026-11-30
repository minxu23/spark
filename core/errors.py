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

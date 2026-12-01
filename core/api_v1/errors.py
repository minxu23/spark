"""/api/v1/ 的统一错误格式（docs/电脑端演进方案.md 决定 8）。

所有错误都是 {"error": {"code": "...", "message": "..."}}。
code 给程序判断，message 给人看。message 不带路径、令牌、异常原文。
"""

from __future__ import annotations

from flask import jsonify


class ApiError(Exception):
    """接口里抛这个，就按统一格式回给客户端。"""

    def __init__(self, status: int, code: str, message: str, headers: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = dict(headers or {})


def error_response(status: int, code: str, message: str, headers: dict | None = None):
    resp = jsonify({"error": {"code": code, "message": message}})
    resp.status_code = status
    for k, v in (headers or {}).items():
        resp.headers[k] = v
    return resp


def from_api_error(e: ApiError):
    return error_response(e.status, e.code, e.message, e.headers)


# werkzeug 自带的 HTTP 错误（404、405 等）换成统一格式时用的 code 和话。
HTTP_CODES: dict[int, tuple[str, str]] = {
    400: ("bad_request", "请求格式不对"),
    401: ("unauthorized", "需要有效的令牌"),
    403: ("forbidden", "不允许这个请求"),
    404: ("not_found", "没有这个接口"),
    405: ("method_not_allowed", "这个接口不支持这个请求方法"),
    409: ("conflict", "请求和当前状态冲突"),
    413: ("payload_too_large", "请求太大"),
    415: ("unsupported_media_type", "不支持这种请求内容"),
    422: ("unprocessable", "请求内容无法处理"),
}


def for_http_status(status: int) -> tuple[str, str]:
    return HTTP_CODES.get(status, ("http_error" if status < 500 else "internal_error",
                                   "请求出错" if status < 500 else "服务端出错"))

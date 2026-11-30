"""只接受本机页面发来的请求。

服务只监听 127.0.0.1，但这挡不住两类来自浏览器的攻击：
- 你打开的任何网页都能对 http://127.0.0.1:8760 发一个"盲" POST（no-cors，
  浏览器不做预检），借本机服务读 key 文件、发起模型调用、写笔记库；
- DNS 重绑定：恶意域名解析到 127.0.0.1 后，页面就能以"同源"身份读接口返回。

对策：Host 必须是本机地址（重绑定时 Host 是对方域名）；会改动状态的请求如果
带了 Origin，就必须和当前 Host 同源（浏览器跨站请求一定会带 Origin；curl、
测试客户端不带 Origin，照常放行）。

另外 install 还给每个响应统一加安全响应头（CSP、nosniff、Referrer-Policy）。
默认值是现有所有页面都能用的最严的一套；某个 app 或某类页面确实要放宽，
只通过 install 的参数写出差别，别在各 app 里另写 after_request。
"""

from __future__ import annotations

from typing import Callable, Mapping

from flask import Flask, jsonify, request

_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _hostname(host: str) -> str:
    host = (host or "").strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def rejection():
    """不合规就返回 (响应, 403)，合规返回 None。"""
    host = request.host or ""
    if _hostname(host) not in _LOCAL_HOSTNAMES:
        return jsonify({"error": "只接受本机访问"}), 403
    if request.method in _UNSAFE_METHODS:
        origin = request.headers.get("Origin")
        if origin is not None and origin.rstrip("/").lower() != f"{request.scheme}://{host}".lower():
            return jsonify({"error": "拒绝来自其它网站的请求"}), 403
    return None


# 默认 CSP：页面脚本只能来自本站文件，样式允许内联，图片允许本站和 data:，
# 不许被别的页面嵌进去。顺序就是输出顺序。
DEFAULT_CSP: dict[str, str] = {
    "default-src": "'self'",
    "script-src": "'self'",
    "style-src": "'self' 'unsafe-inline'",
    "img-src": "'self' data:",
    "connect-src": "'self'",
    "object-src": "'none'",
    "base-uri": "'none'",
    "frame-ancestors": "'none'",
}


def build_csp(*overrides: Mapping[str, str | None] | None) -> str:
    """默认 CSP 依次套上各组覆盖。覆盖里值为 None 的指令整条去掉，其余按指令名替换。"""
    merged = dict(DEFAULT_CSP)
    for ov in overrides:
        for name, value in (ov or {}).items():
            if value is None:
                merged.pop(name, None)
            else:
                merged[name] = value
    return "; ".join(f"{name} {value}" for name, value in merged.items())


def install(app: Flask, *, csp: Mapping[str, str | None] | None = None,
            csp_for_path: Callable[[str], Mapping[str, str | None] | None] | None = None) -> None:
    """装上来源检查和安全响应头。

    csp：这个 app 整体跟默认值不同的指令（例如阅读页允许 https 图片）。
    csp_for_path：按请求路径（不含挂载前缀）返回只对这一类页面生效的指令，没有就返回 None
    （例如演示页自带内联脚本）。值为 None 表示去掉这条指令。
    """
    app.before_request(rejection)

    @app.after_request
    def _security_headers(resp):
        extra = csp_for_path(request.path) if csp_for_path else None
        resp.headers["Content-Security-Policy"] = build_csp(csp, extra)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

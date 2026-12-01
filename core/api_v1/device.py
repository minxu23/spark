"""设备入口（决定 8）：局域网、另一个端口、默认不开、只有 /api/v1/、必须带令牌、只走 TLS。

开关：settings.json 的 device_entry.enabled（默认 false）。改了要重启服务才生效。
端口：环境变量 SPARK_DEVICE_PORT，没设就是 DEFAULT_PORT。
监听地址：环境变量 SPARK_DEVICE_HOST，没设就是 0.0.0.0（局域网）。

TLS 握手放在每个连接自己的线程里做。werkzeug 自带的做法是在监听套接字上包 TLS，
握手发生在接受连接的主循环里，一个只连不说话的客户端就能卡住整个入口。
同时处理的连接有上限，握手加读请求头有整体时限（见 TLSServer），慢速连接耗不尽线程。
"""

from __future__ import annotations

import os
import socket
import ssl
import sys
import threading
import time

from flask import Flask
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler

from core.api_v1 import credentials
from core.api_v1.app import DEVICE, create_app
from core.api_v1.errors import error_response

DEFAULT_PORT = 8761
DEFAULT_HOST = "0.0.0.0"
PORT_ENV = "SPARK_DEVICE_PORT"
HOST_ENV = "SPARK_DEVICE_HOST"
HANDSHAKE_TIMEOUT = 10.0     # 握手和每次读的超时（秒）
MAX_CONNECTIONS = 32         # 同时处理的连接上限，超出的立刻关掉
HEADER_DEADLINE = 15.0       # 从接受连接起，握手加读完请求头的整体时限（秒）
WATCHDOG_INTERVAL = 0.2      # 看门狗多久查一次到期的连接（秒）

_server = None
_server_lock = threading.Lock()


def enabled() -> bool:
    from core import settings
    return bool(settings.get("device_entry.enabled"))


def port() -> int:
    raw = (os.environ.get(PORT_ENV) or "").strip()
    return int(raw) if raw else DEFAULT_PORT


def host() -> str:
    return (os.environ.get(HOST_ENV) or "").strip() or DEFAULT_HOST


def _not_found_app() -> Flask:
    app = Flask("spark_device_not_found", static_folder=None)

    @app.route("/", defaults={"_p": ""}, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    @app.route("/<path:_p>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    def _nothing(_p):
        return error_response(404, "not_found", "没有这个接口")

    return app


def wsgi_app(api_app=None):
    """设备入口的整个 WSGI 应用：只有 /api/v1，别的路径一律 404。"""
    return DispatcherMiddleware(_not_found_app(), {"/api/v1": api_app or create_app(DEVICE)})


class _DeviceRequestHandler(WSGIRequestHandler):
    """一个连接只处理一个请求（HTTP/1.0），读完请求头就撤掉这个连接的整体时限。"""

    protocol_version = "HTTP/1.0"

    def parse_request(self) -> bool:
        ok = super().parse_request()   # 请求行和请求头到这里已经读完
        if ok:
            self.server._clear_deadline()
        return ok


class TLSServer(ThreadedWSGIServer):
    """监听套接字不加密；每个连接在自己的线程里做 TLS 握手，握手失败直接断开。

    慢速连接的防护：
    - 同时处理的连接不超过 max_connections，超出的在接受后立刻关掉；
    - 从接受连接起，握手加读完请求头不超过 header_deadline 秒，超时由看门狗线程断开；
    - 每次读的超时是 HANDSHAKE_TIMEOUT 秒。
    """

    def __init__(self, host: str, port: int, app, ssl_context: ssl.SSLContext, *,
                 max_connections: int | None = None, header_deadline: float | None = None):
        super().__init__(host, port, app, handler=_DeviceRequestHandler)
        self._tls = ssl_context
        self.ssl_context = ssl_context   # werkzeug 据此把 wsgi.url_scheme 设成 https
        self.max_connections = max_connections or MAX_CONNECTIONS
        self.header_deadline = header_deadline or HEADER_DEADLINE
        self._slots = threading.BoundedSemaphore(self.max_connections)
        self._deadlines: dict[int, tuple[float, socket.socket]] = {}   # 线程 id -> (到期时刻, 连接的副本)
        self._deadline_lock = threading.Lock()
        self._closed = threading.Event()
        threading.Thread(target=self._watchdog, name="spark-device-watchdog", daemon=True).start()

    # ---- 并发上限
    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)   # 满了：立刻关掉，不起线程
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            self.shutdown_request(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            self._set_deadline(request)
            try:
                request.settimeout(HANDSHAKE_TIMEOUT)
                tls_sock = self._tls.wrap_socket(request, server_side=True)
            except (ssl.SSLError, OSError):
                # 不加密的连接、握手超时、握手失败：直接断开，不回任何 HTTP 内容
                self.shutdown_request(request)
                return
            super().process_request_thread(tls_sock, client_address)
        finally:
            self._clear_deadline()
            self._slots.release()

    # ---- 握手加请求头的整体时限
    def _set_deadline(self, request) -> None:
        # 存一个 dup 出来的副本：shutdown 作用在连接本身，wrap_socket 之后原对象会被摘掉
        dup = socket.socket(fileno=os.dup(request.fileno()))
        with self._deadline_lock:
            self._deadlines[threading.get_ident()] = (time.monotonic() + self.header_deadline, dup)

    def _clear_deadline(self) -> None:
        with self._deadline_lock:
            item = self._deadlines.pop(threading.get_ident(), None)
        if item is not None:
            item[1].close()

    def _watchdog(self) -> None:
        while not self._closed.wait(WATCHDOG_INTERVAL):
            now = time.monotonic()
            with self._deadline_lock:
                expired = [k for k, (due, _) in self._deadlines.items() if due <= now]
                items = [self._deadlines.pop(k) for k in expired]
            for _, dup in items:
                try:
                    dup.shutdown(socket.SHUT_RDWR)   # 工作线程里阻塞的读马上返回，连接随之结束
                except OSError:
                    pass
                dup.close()

    def server_close(self) -> None:
        self._closed.set()
        super().server_close()


def make_server(host: str, port: int, app=None, ssl_context: ssl.SSLContext | None = None,
                **limits) -> TLSServer:
    """limits：max_connections、header_deadline，只给测试调小用。"""
    return TLSServer(host, port, app or wsgi_app(), ssl_context or credentials.server_ssl_context(), **limits)


def start(force: bool = False) -> TLSServer | None:
    """设置里开了才起设备入口（force 只给测试用）。起来了返回服务器；没开或起不来返回 None。"""
    global _server
    if not force and not enabled():
        return None
    with _server_lock:
        if _server is not None:
            return _server
        try:
            credentials.device_token()   # 首次开启时生成令牌，不打印
            srv = make_server(host(), port())
        except (OSError, credentials.CertError, ValueError) as e:
            print(f"设备入口没启动：{e}", file=sys.stderr)
            return None
        threading.Thread(target=srv.serve_forever, name="spark-device-entry", daemon=True).start()
        _server = srv
    print(f"设备入口：https://{host()}:{port()}/api/v1/（证书指纹 {credentials.fingerprint()}）")
    return srv


def stop() -> None:
    global _server
    with _server_lock:
        srv, _server = _server, None
    if srv is not None:
        srv.shutdown()
        srv.server_close()

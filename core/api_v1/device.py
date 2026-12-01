"""设备入口（决定 8）：局域网、另一个端口、默认不开、只有 /api/v1/、必须带令牌、只走 TLS。

开关：settings.json 的 device_entry.enabled（默认 false）。改了要重启服务才生效。
端口：环境变量 SPARK_DEVICE_PORT，没设就是 DEFAULT_PORT。
监听地址：环境变量 SPARK_DEVICE_HOST，没设就是 0.0.0.0（局域网）。
来源：只接受局域网和本机地址（is_lan_address）。别的来源在 TLS 握手前就关掉，不占并发名额。
起不来（端口被占、证书生成失败等）：只记一行日志，不影响 8760 的主服务；状态见 status()。

TLS 握手放在每个连接自己的线程里做。werkzeug 自带的做法是在监听套接字上包 TLS，
握手发生在接受连接的主循环里，一个只连不说话的客户端就能卡住整个入口。
同时处理的连接有上限，握手加读请求头有整体时限（见 TLSServer），慢速连接耗不尽线程。
"""

from __future__ import annotations

import errno
import ipaddress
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

DEFAULT_PORT = 8770         # 8761 被本机别的服务占着（2026-12-01 改）
DEFAULT_HOST = "0.0.0.0"
PORT_ENV = "SPARK_DEVICE_PORT"
HOST_ENV = "SPARK_DEVICE_HOST"
HANDSHAKE_TIMEOUT = 10.0     # 握手和每次读的超时（秒）
MAX_CONNECTIONS = 32         # 同时处理的连接上限，超出的立刻关掉
HEADER_DEADLINE = 15.0       # 从接受连接起，握手加读完请求头的整体时限（秒）
WATCHDOG_INTERVAL = 0.2      # 看门狗多久查一次到期的连接（秒）

_server = None
_server_lock = threading.Lock()
# 这次进程里设备入口的状态：off = 没尝试启动（设置没开）；running；failed（error 里是原因）
_status: dict = {"state": "off", "error": "", "port": None}

# 放行的来源：私有网段、链路本地、本机回环
_LAN_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8",
    "fc00::/7", "fe80::/10", "::1/128",
))


def is_lan_address(ip) -> bool:
    """来源 IP 是局域网或本机地址才返回 True。IPv4 映射的 IPv6（::ffff:a.b.c.d）按 IPv4 判断。
    写法不对的一律 False。"""
    if not isinstance(ip, str):
        return False
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])   # 去掉 IPv6 的接口后缀，如 fe80::1%en0
    except ValueError:
        return False
    if addr.version == 6 and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _LAN_NETS if net.version == addr.version)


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


class BindError(Exception):
    """监听端口失败（端口被占、地址不可用等）。故意不继承 OSError，见 TLSServer.server_bind。"""

    def __init__(self, err: int | None, message: str):
        super().__init__(message)
        self.errno = err
        self.strerror = message


class TLSServer(ThreadedWSGIServer):
    """监听套接字不加密；每个连接在自己的线程里做 TLS 握手，握手失败直接断开。

    慢速连接的防护：
    - 同时处理的连接不超过 max_connections，超出的在接受后立刻关掉；
    - 从接受连接起，握手加读完请求头不超过 header_deadline 秒，超时由看门狗线程断开；
    - 每次读的超时是 HANDSHAKE_TIMEOUT 秒。
    """

    def __init__(self, host: str, port: int, app, ssl_context: ssl.SSLContext, *,
                 max_connections: int | None = None, header_deadline: float | None = None):
        self._closed = threading.Event()   # 绑定失败时 server_close 会用到，要在 super().__init__ 之前建
        super().__init__(host, port, app, handler=_DeviceRequestHandler)
        self._tls = ssl_context
        self.ssl_context = ssl_context   # werkzeug 据此把 wsgi.url_scheme 设成 https
        self.max_connections = max_connections or MAX_CONNECTIONS
        self.header_deadline = header_deadline or HEADER_DEADLINE
        self._slots = threading.BoundedSemaphore(self.max_connections)
        self._deadlines: dict[int, tuple[float, socket.socket]] = {}   # 线程 id -> (到期时刻, 连接的副本)
        self._deadline_lock = threading.Lock()
        threading.Thread(target=self._watchdog, name="spark-device-watchdog", daemon=True).start()

    # ---- 绑定端口：werkzeug 在绑定失败（OSError）时会 sys.exit(1)，会把整个 Spark 进程带走。
    # 这里把 OSError 换成 BindError（不是 OSError 的子类），werkzeug 只关掉套接字再原样抛出。
    def server_bind(self) -> None:
        try:
            super().server_bind()
        except OSError as e:
            raise BindError(e.errno, e.strerror or str(e)) from e

    def server_activate(self) -> None:
        try:
            super().server_activate()
        except OSError as e:
            raise BindError(e.errno, e.strerror or str(e)) from e

    # ---- 来源过滤：在 process_request（占名额、起线程）之前调用，握手前就关掉
    def verify_request(self, request, client_address) -> bool:
        host_ip = client_address[0] if isinstance(client_address, tuple) and client_address else None
        return is_lan_address(host_ip)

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
            try:
                self._set_deadline(request)
            except OSError:
                return   # 拿不到文件描述符（如 EMFILE）：_set_deadline 已关掉连接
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
        try:
            dup = socket.socket(fileno=os.dup(request.fileno()))
        except OSError:
            self.shutdown_request(request)   # dup 失败（如 EMFILE）：连接不能漏
            raise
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
    """设置里开了才起设备入口（force 只给测试用）。起来了返回服务器；没开或起不来返回 None。
    任何错误都不往外抛：设备入口起不来不能让主服务起不来。"""
    global _server
    if not force and not enabled():
        return None
    with _server_lock:
        if _server is not None:
            return _server
        try:
            p = port()
        except ValueError:
            return _failed(None, f"环境变量 {PORT_ENV} 不是整数")
        h = host()
        addr = f"[{h}]:{p}" if ":" in h else f"{h}:{p}"
        srv = None
        try:
            credentials.device_token()   # 首次开启时生成令牌，不打印
            srv = make_server(h, p)
            fp = credentials.fingerprint()   # 证书读不出来也算没起来，记进状态
        except BindError as e:
            if e.errno == errno.EADDRINUSE:
                msg = f"监听 {addr} 失败：端口 {p} 被占用"
            else:
                msg = f"监听 {addr} 失败：{e.strerror}"
            return _failed(p, msg)
        except credentials.CertError as e:
            _close_quietly(srv)
            return _failed(p, str(e))
        except OSError as e:
            _close_quietly(srv)
            return _failed(p, f"监听 {addr} 或读写设备入口的令牌、证书失败：{e.strerror or type(e).__name__}")
        except (Exception, SystemExit) as e:   # noqa: BLE001  任何意外都不能让主服务起不来
            _close_quietly(srv)
            return _failed(p, f"监听 {addr} 时出错：{type(e).__name__}")
        threading.Thread(target=srv.serve_forever, name="spark-device-entry", daemon=True).start()
        _server = srv
        _status.update(state="running", error="", port=p)
    print(f"设备入口：https://{addr}/api/v1/（证书指纹 {fp}）")
    return srv


def _close_quietly(srv) -> None:
    if srv is None:
        return
    try:
        srv.server_close()
    except Exception:   # noqa: BLE001
        pass


def _failed(p: int | None, msg: str) -> None:
    _status.update(state="failed", error=msg, port=p)
    print(f"设备入口没启动：{msg}。主服务照常运行", file=sys.stderr)
    return None


def status() -> dict:
    """给设置页看的状态。不含令牌，不含私钥；证书指纹只在证书已经生成时给，不顺手生成。"""
    try:
        p = port()
    except ValueError:
        p = None
    fp = ""
    try:
        if os.path.exists(credentials.cert_path()):
            fp = credentials.fingerprint()
    except (OSError, ValueError):
        fp = ""
    return {"state": _status["state"], "error": _status["error"],
            "port": _status["port"] if _status["port"] is not None else p, "fingerprint": fp}


def stop() -> None:
    global _server
    with _server_lock:
        srv, _server = _server, None
        if srv is not None:
            _status.update(state="off", error="", port=None)
    if srv is not None:
        srv.shutdown()
        srv.server_close()

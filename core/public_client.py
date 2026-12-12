"""公共服务器的 HTTP 客户端（M8，docs/云端规格/v0.8-个人版连接.md）。

- 只用 http.client：它从不自动跟随重定向，所以令牌不会被带到别的域名；收到 3xx 一律当错误，也就没有降级到 http 的路。
- 地址只许 https；本机（127.0.0.1、localhost）测试可以 http。
- 超时：连接 10 秒，连上以后每次读 60 秒。UA 只写 Spark/1.0。
- 令牌只放在内存里（self._token），不落盘、不写日志。日志和异常文字里没有密码、令牌、正文。
- 401：不是登录接口时，用 password_provider() 给的密码重新登录一次再重试；还是 401 就抛 LoginFailed，不循环。
- 403 account_closing 抛 AccountClosing。
- transport 可以注入（测试把请求直接交给云端 Flask app 的 test_client，请求和响应的形状是真的）。
"""
from __future__ import annotations

import http.client
import json
import socket
import ssl
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Optional

from core.user_agent import SPARK_UA

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 60
TOTAL_TIMEOUT = 120                         # 一个普通请求从连接到读完的总时限（秒）
DOWNLOAD_TIMEOUT = 600                      # 一个文件下载的总时限（秒）
STOP_CHECK: Optional[Callable[[], bool]] = None   # 返回 True 就中止正在读的响应（断开后尽快停）
MAX_JSON_BYTES = 16 * 1024 * 1024           # 清单最多 20000 项、每项约 200 字节，加余量
API_PREFIX = "/api/v1"
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class ClientError(RuntimeError):
    """基类。message 是给人看的话，不含密码、令牌、笔记内容。"""


class NetworkError(ClientError):
    """连不上、超时、证书不对、对方回了不认识的东西。可以退避重试。"""


class LoginFailed(ClientError):
    """邮箱或密码不对（登录 401），或令牌失效后重新登录仍然失败。不重试。"""


class AccountClosing(ClientError):
    """403 account_closing：账号在注销中。不重试。"""


class TooLarge(ClientError):
    pass


class ApiError(ClientError):
    def __init__(self, status: int, code: str, message: str, retry_after: float = 0.0, extra: Optional[dict] = None):
        super().__init__(f"{status} {code}：{message}")
        self.status, self.code, self.message = status, code, message
        self.retry_after = retry_after
        self.extra = extra or {}


@dataclass
class Response:
    status: int
    headers: dict = field(default_factory=dict)        # 键小写
    body: bytes = b""
    written: int = 0                                   # 下载到文件时写了多少字节


def check_base(url: str) -> tuple[str, str, int]:
    """(scheme, host, port)。不合规抛 NetworkError。"""
    p = urllib.parse.urlsplit(url or "")
    host = (p.hostname or "").lower()
    if p.scheme == "https" and host:
        pass
    elif p.scheme == "http" and host in _LOCAL_HOSTS:
        pass
    else:
        raise NetworkError("公共服务器地址必须是 https（本机测试除外）")
    if p.username or p.password or p.path.strip("/") or p.query or p.fragment:
        raise NetworkError("公共服务器地址不合规")
    return p.scheme, host, p.port or (443 if p.scheme == "https" else 80)


def default_transport(method: str, url: str, headers: dict, body: Optional[bytes], sink: Optional[str] = None,
                      max_bytes: int = MAX_JSON_BYTES) -> Response:
    """发一个请求。sink 是文件路径时把响应体写进去（超过 max_bytes 抛 TooLarge，文件由调用方清理）。"""
    p = urllib.parse.urlsplit(url)
    scheme, host, port = check_base(f"{p.scheme}://{p.netloc}")
    target = p.path + (f"?{p.query}" if p.query else "")
    if scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, timeout=CONNECT_TIMEOUT, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=CONNECT_TIMEOUT)
    started = time.monotonic()
    limit = DOWNLOAD_TIMEOUT if sink is not None else TOTAL_TIMEOUT

    def check() -> None:
        if time.monotonic() - started > limit:
            raise NetworkError("公共服务器响应太慢，已放弃这个请求")
        if STOP_CHECK is not None and STOP_CHECK():
            raise NetworkError("同步已停止")

    try:
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(READ_TIMEOUT)
        conn.request(method, target, body=body, headers={"User-Agent": SPARK_UA, **headers})
        resp = conn.getresponse()
        check()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        if 300 <= resp.status < 400:
            return Response(resp.status, hdrs)             # 不跟随：调用方当错误
        if sink is None or resp.status != 200:
            buf = bytearray()
            while len(buf) <= MAX_JSON_BYTES:
                chunk = resp.read1(1 << 16)
                if not chunk:
                    break
                buf += chunk
                check()
            if len(buf) > MAX_JSON_BYTES:
                raise TooLarge("服务器回的内容太大")
            return Response(resp.status, hdrs, bytes(buf))
        n = 0
        with open(sink, "wb") as f:
            while True:
                chunk = resp.read1(1 << 16)
                if not chunk:
                    break
                n += len(chunk)
                if n > max_bytes:
                    raise TooLarge("文件超过大小上限")
                f.write(chunk)
                check()
        return Response(resp.status, hdrs, b"", n)
    except (socket.timeout, TimeoutError) as e:
        raise NetworkError("连接公共服务器超时") from e
    except ssl.SSLError as e:
        raise NetworkError("和公共服务器的 TLS 连接失败（证书不对？）") from e
    except (OSError, http.client.HTTPException) as e:
        raise NetworkError(f"连不上公共服务器（{type(e).__name__}）") from e
    finally:
        conn.close()


class PublicClient:
    def __init__(self, base_url: str, email: str, password_provider: Callable[[], Optional[str]],
                 transport: Optional[Callable] = None):
        check_base(base_url)
        self.base = base_url.rstrip("/")
        self.email = email
        self._password = password_provider
        self._transport = transport or default_transport
        self._token = ""                    # 只在内存里
        self.expires_at = 0

    # ---- 底层
    def _url(self, path: str, query: Optional[dict] = None) -> str:
        q = ("?" + urllib.parse.urlencode(query)) if query else ""
        return f"{self.base}{API_PREFIX}{path}{q}"

    def _send(self, method: str, path: str, *, query: Optional[dict] = None, json_body=None,
              raw: Optional[bytes] = None, auth: bool = True, sink: Optional[str] = None,
              max_bytes: int = MAX_JSON_BYTES) -> Response:
        headers = {"Accept": "application/json"}
        body = None
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif raw is not None:
            body = raw
            headers["Content-Type"] = "application/octet-stream"
        if auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        resp = self._transport(method, self._url(path, query), headers, body, sink, max_bytes)
        if 300 <= resp.status < 400:
            raise NetworkError("公共服务器要求跳转，已拒绝（不跟随重定向）")
        return resp

    @staticmethod
    def _error(resp: Response) -> ApiError:
        code, message, extra = "http_error", f"HTTP {resp.status}", {}
        try:
            data = json.loads(resp.body.decode("utf-8")) if resp.body else {}
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                code = str(err.get("code") or code)[:60]
                message = str(err.get("message") or message)[:200]
            if isinstance(data, dict):
                extra = {k: v for k, v in data.items() if k != "error"}
            if isinstance(err, dict):                      # already_public 的 sub_id 在 error 里
                extra.update({k: v for k, v in err.items() if k not in ("code", "message")})
        except (ValueError, UnicodeDecodeError):
            pass
        try:
            wait = float(resp.headers.get("retry-after") or 0)
        except ValueError:
            wait = 0.0
        return ApiError(resp.status, code, message, wait, extra)

    def _json(self, resp: Response):
        try:
            return json.loads(resp.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise NetworkError("公共服务器回的不是 JSON") from e

    # ---- 登录
    def login(self) -> None:
        password = self._password()
        if not password:
            raise LoginFailed("钥匙串里没有公共服务器的密码，请重新连接")
        resp = self._send("POST", "/auth/login", auth=False,
                          json_body={"email": self.email, "password": password, "device_name": "Spark"})
        if resp.status == 401:
            raise LoginFailed("邮箱或密码不对")
        if resp.status != 200:
            raise self._error(resp)
        data = self._json(resp)
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise NetworkError("登录回应里没有令牌")
        self._token = token
        self.expires_at = int(data.get("expires_at") or 0)

    def logout(self) -> None:
        """尽力退出（断开时用）。出错不抛。"""
        if not self._token:
            return
        try:
            self._send("POST", "/auth/logout", json_body={})
        except ClientError:
            pass
        self._token = ""

    def _authed(self, method: str, path: str, **kw) -> Response:
        if not self._token:
            self.login()
        resp = self._send(method, path, **kw)
        if resp.status == 401:
            self._token = ""
            self.login()                                   # 重新登录一次；失败直接抛 LoginFailed
            resp = self._send(method, path, **kw)
            if resp.status == 401:
                raise LoginFailed("重新登录后仍然被拒绝")
        if resp.status == 403:
            err = self._error(resp)
            if err.code == "account_closing":
                raise AccountClosing("账号在注销中")
            raise err
        return resp

    def _ok(self, resp: Response, *statuses: int):
        if resp.status not in (statuses or (200,)):
            raise self._error(resp)
        return resp

    # ---- 下行
    def tree(self) -> dict:
        return self._json(self._ok(self._authed("GET", "/follows/tree")))

    def public_subscriptions(self) -> list[dict]:
        data = self._json(self._ok(self._authed("GET", "/public/subscriptions")))
        items = data.get("subscriptions") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def download(self, path: str, dest: str, max_bytes: int) -> int:
        """把一个公共文件下载到 dest（调用方给的临时路径）。返回字节数。"""
        resp = self._authed("GET", "/public/file", query={"path": path}, sink=dest, max_bytes=max_bytes)
        self._ok(resp)
        return resp.written

    # ---- 上行：划线人数
    def put_highlights(self, path: str, highlights: list[dict]) -> dict:
        data = self._json(self._ok(self._authed("PUT", "/public-notes/highlights",
                                                json_body={"path": path, "highlights": highlights})))
        return data if isinstance(data, dict) else {}

    def put_social(self, count_highlights: bool) -> bool:
        data = self._json(self._ok(self._authed("PUT", "/account/social",
                                                json_body={"count_highlights": bool(count_highlights)})))
        return bool(data.get("count_highlights")) if isinstance(data, dict) else bool(count_highlights)

    # ---- 上行：其余三样（这一批只有封装，没有界面）
    def suggest(self, kind: str, url: str, title: str = "", reason: str = "", from_feed_id: str = "") -> dict:
        """POST /suggestions → 201 {id, status…}。已在公共目录里回 409 already_public（extra 里有 sub_id）。"""
        body: dict = {"kind": kind, "url": url, "title": title, "reason": reason}
        if from_feed_id:
            body = {"kind": kind, "from_feed_id": from_feed_id, "title": title, "reason": reason}
        return self._json(self._ok(self._authed("POST", "/suggestions", json_body=body), 201))

    def list_suggestions(self) -> list:
        """GET /suggestions → {items:[{id, kind, title, reason, status, decision_note, created_at, decided_at, transfer_status}]}。"""
        data = self._json(self._ok(self._authed("GET", "/suggestions")))
        items = data.get("items") if isinstance(data, dict) else None
        return [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []

    def withdraw_suggestion(self, suggestion_id: str) -> dict:
        """DELETE /suggestions/<id>：只能撤回还在处理的；已处理的 409 already_decided。"""
        return self._json(self._ok(self._authed("DELETE", f"/suggestions/{urllib.parse.quote(suggestion_id, safe='')}")))

    def post_note(self, path: str, kind: str, *, quote: str = "", before: str = "", text: str = "") -> dict:
        """POST /public-notes → 201。kind：highlight、note、reflection。批注带 quote/before/text，读后感只带 text。"""
        body: dict = {"path": path, "kind": kind}
        if kind in ("highlight", "note"):
            body["quote"], body["before"] = quote, before
        if kind in ("note", "reflection"):
            body["text"] = text
        return self._json(self._ok(self._authed("POST", "/public-notes", json_body=body), 201))

    def set_note_visibility(self, note_id: str, visibility: str, text: Optional[str] = None) -> dict:
        """PUT /public-notes/<id>：visibility 为 private 或 public（划线只能 private）。"""
        body: dict = {"visibility": visibility}
        if text is not None:
            body["text"] = text
        return self._json(self._ok(self._authed("PUT", f"/public-notes/{urllib.parse.quote(note_id, safe='')}",
                                                json_body=body)))

    def delete_note(self, note_id: str) -> None:
        """DELETE /public-notes/<id> → 204。"""
        self._ok(self._authed("DELETE", f"/public-notes/{urllib.parse.quote(note_id, safe='')}"), 204)

    def clip_create(self, markdown: str, note: str = "", images: Optional[list[dict]] = None) -> dict:
        """广场剪藏第 1 步：POST /square/clips {markdown, note, images:[{name, sha256, size}]} → {id, path, need, existing}。
        markdown 要先去掉划线、批注、读后感（core.annotations.strip_notes）。"""
        return self._json(self._ok(self._authed("POST", "/square/clips", json_body={
            "markdown": markdown, "note": note, "images": images or []})))

    def clip_image(self, draft_id: str, name: str, data: bytes) -> dict:
        """第 2 步：PUT /square/clips/<id>/images/<name>（原始字节）→ {name, sha256}。只传 clip_create 的 need 里列出的。"""
        path = f"/square/clips/{urllib.parse.quote(draft_id, safe='')}/images/{urllib.parse.quote(name, safe='')}"
        return self._json(self._ok(self._authed("PUT", path, raw=data)))

    def clip_publish(self, draft_id: str) -> dict:
        """第 3 步：POST /square/clips/<id>/publish → {path, rec_count}。"""
        return self._json(self._ok(self._authed(
            "POST", f"/square/clips/{urllib.parse.quote(draft_id, safe='')}/publish", json_body={})))


def backoff_seconds(fails: int, cap: float) -> float:
    """网络错误的退避：60 秒起每次翻倍，不超过 cap（一轮的间隔）。"""
    return min(float(cap), 60.0 * (2 ** max(0, fails - 1)))


now = time.time

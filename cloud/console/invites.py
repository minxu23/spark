"""管理后台：邀请码页（云端第 2 步方案 4.4 节第 1 行）。

- GET  /invites           列表（邮箱、状态、发放时间、到期时间）和发邀请码的表单。不显示哈希。
- POST /invites/create    填邮箱和有效天数，发一个邀请码。审计 invite.create，actor 是管理员的账号 id
                          （cloud/accounts/invites.create 写，detail 只有邀请码的 id）。
- GET  /invites/created   结果页：邀请码原文只在这里出现一次。
- POST /invites/revoke    作废一个没用过的邀请码（表单里带 invite_id）。审计 invite.revoke。

邀请码原文只出现一次：
- 发完以后 303 跳到结果页（POST → 重定向 → GET），刷新结果页不会再发一个。
- 原文放在本进程内存里的一个格子（OneTimeCodes），键是随机值，跟当前会话绑定，10 分钟过期。
  结果页第一次打开就把格子取走；再打开（刷新、后退再前进）只说「已经显示过」。
- 网址里只有格子的键（随机值），不含原文；访问日志只记路径，不带网址参数。
- 原文不进库、不进审计、不进日志。进程重启格子就没了：管理员作废这个码、再发一个。
这一步的 GET 会取走内存里的格子；它不改库里任何管理状态。HEAD 不取（直接回空响应）。
"""

from __future__ import annotations

import secrets
import threading
import time
from typing import Optional

from flask import make_response, redirect, request

from cloud.accounts import invites
from cloud.accounts.common import EmailError
from cloud.console.web import admin, db, error_page, form_text, page

SLOT_TTL = 600
MAX_SLOTS = 100
MAX_KEY = 64

MESSAGES = {"revoked": "邀请码已作废"}


class OneTimeCodes:
    """发出去的邀请码原文，等结果页取走一次。键是随机值；取的时候还要对得上会话 id。"""

    def __init__(self, ttl: int = SLOT_TTL, clock=time.monotonic):
        self._lock = threading.Lock()
        self._slots: dict[str, tuple[str, float, dict]] = {}
        self._ttl = ttl
        self._clock = clock

    def _prune(self, now: float) -> None:
        for k in [k for k, (_sid, t, _v) in self._slots.items() if now - t >= self._ttl]:
            del self._slots[k]
        while len(self._slots) >= MAX_SLOTS:
            oldest = min(self._slots, key=lambda k: self._slots[k][1])
            del self._slots[oldest]

    def put(self, session_id: str, value: dict) -> str:
        key = secrets.token_urlsafe(24)
        with self._lock:
            now = self._clock()
            self._prune(now)
            self._slots[key] = (session_id, now, value)
        return key

    def take(self, session_id: str, key: str) -> Optional[dict]:
        """取走格子。键不对、会话不对、过期了都返回 None。会话不对时格子留着（不让别人顶掉）。"""
        if not isinstance(key, str) or not key or len(key) > MAX_KEY:
            return None
        with self._lock:
            now = self._clock()
            slot = self._slots.get(key)
            if slot is None:
                return None
            sid, t, value = slot
            if not secrets.compare_digest(sid, session_id):
                return None
            del self._slots[key]
            if now - t >= self._ttl:
                return None
            return value

    def __len__(self) -> int:
        with self._lock:
            return len(self._slots)


def _codes() -> OneTimeCodes:
    from flask import current_app
    return current_app.extensions["spark_console_codes"]


def _list_page(code: int = 200, *, error: str = "", email: str = "", days: str = ""):
    rows = invites.list_all(db())
    msg = MESSAGES.get(request.args.get("msg", ""), "")
    return page("invites.html", code, invites=rows, error=error, message=msg, email=email,
                days=days or str(invites.DEFAULT_DAYS), max_days=invites.MAX_DAYS)


def list_invites():
    return _list_page()


def create_invite():
    email = form_text("email", 300)
    days_text = form_text("days", 10)
    try:
        days = int(days_text)
    except ValueError:
        return _list_page(400, error=f"有效天数要是 1 到 {invites.MAX_DAYS} 之间的整数", email=email,
                          days=days_text)
    try:
        created = invites.create(db(), email, days=days, created_by=admin().account_id)
    except EmailError:
        return _list_page(400, error="邮箱格式不对", email=email, days=days_text)
    except ValueError:
        return _list_page(400, error=f"有效天数要是 1 到 {invites.MAX_DAYS} 之间的整数", email=email,
                          days=days_text)
    key = _codes().put(admin().session_id, {"code": created.code, "email": created.email,
                                             "expires_at": created.expires_at})
    return redirect(f"/invites/created?k={key}", code=303)


def created_invite():
    if request.method == "HEAD":        # Flask 给 GET 路由自动加 HEAD；HEAD 不取走格子
        return make_response("", 200)
    value = _codes().take(admin().session_id, request.args.get("k", ""))
    if value is None:
        return page("invite_created.html", 410, shown=False)
    return page("invite_created.html", 200, shown=True, invite_code=value["code"], email=value["email"],
                expires_at=value["expires_at"])


def revoke_invite():
    iid = form_text("invite_id", 64)
    if not iid:
        return error_page(400, "缺邀请码的 id")
    if not invites.revoke(db(), iid, actor=admin().account_id):
        return _list_page(409, error="这个邀请码不存在，或已经用过、作废过")
    return redirect("/invites?msg=revoked", code=303)


ROUTES = [
    ("/invites", "invites_list", list_invites, ["GET"]),
    ("/invites/create", "invites_create", create_invite, ["POST"]),
    ("/invites/created", "invites_created", created_invite, ["GET"]),
    ("/invites/revoke", "invites_revoke", revoke_invite, ["POST"]),
]

"""/api/v1/auth/*：注册、登录、退出、查会话、改密码（云端第 1 步方案 5.2、5.4 节）。

账号的流程只经 cloud/accounts/service（和发令牌、作废会话的 sessions），这里不写 SQL。

- 邮箱不存在、密码不对、账号已停用：一律 401 login_failed「邮箱或密码不对」。
- 限速：429 rate_limited，带 Retry-After。两层：同一来源 15 分钟内登录加注册总数（guard.SourceLimiter），
  同一来源加邮箱 15 分钟内错 5 次（cloud/accounts/ratelimit）。
- 要算密码哈希的三个接口先过哈希闸门（guard.AuthGate），满了回 503 busy。
- 改密码：第 4 批会作废这个账号的全部会话，包括当前这个；改完给当前设备另发一个新令牌，放在返回里。
- 忘记密码（发邮件那一批，cloud/accounts/resets）：
  - POST /password/forgot：只往库里写一行请求（账号是在用的普通用户时），不生成验证码、不联网；
    验证码由发信进程 mailer 生成并发出。账号有没有、停用、是管理员，返回都一样：202 加同一句话。
    cloud.json 的 mail 没开（create_app 的 mail_enabled 为假）时一律回 503 reset_unavailable
    「现在不能自助找回密码，请联系管理员」，不查账号、不写库。
  - POST /password/reset：邮箱、验证码、新密码。错一律 400 code_invalid「验证码无效」。成功后作废全部会话，
    不发新令牌（用新密码登录）。
"""

from __future__ import annotations

import functools

from flask import Blueprint, current_app, g, jsonify, request

from core.api_v1.errors import ApiError
from cloud.accounts import nicknames, resets, service, sessions
from cloud.accounts.common import EmailError
from cloud.accounts.invites import InviteInvalid
from cloud.accounts.passwords import PasswordPolicyError
from cloud.accounts.ratelimit import RETRY_MESSAGE, RateLimited
from cloud.api import guard
from cloud.api.app import db

bp = Blueprint("auth", __name__)

WRONG_OLD_PASSWORD = "旧密码不对"


def _rate_limited(retry_after: int) -> ApiError:
    return ApiError(429, "rate_limited", RETRY_MESSAGE, {"Retry-After": str(max(1, int(retry_after)))})


def _body(*required: str, optional: tuple[str, ...] = ()) -> dict:
    """请求体：JSON 对象，列出的字段都是文字。不认识的字段不管。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "请求体要是 JSON 对象")
    out = {}
    for name in required:
        v = data.get(name)
        if not isinstance(v, str) or not v:
            raise ApiError(400, "bad_request", f"缺少 {name}，或它不是文字")
        out[name] = v
    for name in optional:
        v = data.get(name, "")
        if v is None:
            v = ""
        if not isinstance(v, str):
            raise ApiError(400, "bad_request", f"{name} 要是文字")
        out[name] = v
    return out


def _count_source() -> None:
    wait = current_app.extensions["spark_source_limiter"].hit(guard.rate_source(g.source))
    if wait is not None:
        raise _rate_limited(wait)


def hashing(view):
    """要算密码哈希的接口：先过闸门，满了马上回 503。"""
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        gate = current_app.extensions["spark_auth_gate"]
        if not gate.try_enter():
            raise ApiError(503, "busy", "服务忙，请稍后再试", {"Retry-After": "2"})
        try:
            return view(*args, **kwargs)
        finally:
            gate.leave()
    return wrapper


def _account(acct: dict) -> dict:
    return {"id": acct["id"], "email": acct["email"], "role": acct["role"], "nickname": acct.get("nickname")}


def _issued(acct: dict, issued: sessions.Issued) -> dict:
    return {"token": issued.token, "expires_at": issued.expires_at, "account": _account(acct)}


@bp.route("/register", methods=["POST"], provide_automatic_options=False)
def register():
    body = _body("invite_code", "email", "password", optional=("device_name", "nickname"))
    return _register(body)


@hashing
def _register(body: dict):
    _count_source()                     # 过了闸门才计数：被 503 挡回的不算一次
    try:
        acct, issued = service.register(db(), body["invite_code"], body["email"], body["password"],
                                        body["device_name"], source=guard.rate_source(g.source),
                                        nickname=body["nickname"])
    except RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    except nicknames.NicknameError as e:
        raise ApiError(400, "bad_nickname", str(e)) from None
    except nicknames.NicknameTaken:
        raise ApiError(409, "nickname_taken", nicknames.TAKEN_MESSAGE) from None
    except InviteInvalid:
        raise ApiError(400, "invite_invalid", "邀请码无效") from None
    except EmailError:
        raise ApiError(400, "bad_email", "邮箱格式不对") from None
    except PasswordPolicyError as e:
        raise ApiError(400, "weak_password", str(e)) from None
    resp = jsonify(_issued(acct, issued))
    resp.status_code = 201
    return resp


@bp.route("/login", methods=["POST"], provide_automatic_options=False)
def login():
    body = _body("email", "password", optional=("device_name",))
    return _login(body)


@hashing
def _login(body: dict):
    _count_source()
    try:
        acct, issued = service.login(db(), body["email"], body["password"], body["device_name"],
                                     source=guard.rate_source(g.source))
    except RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    except service.LoginFailed:
        raise ApiError(401, "login_failed", service.LOGIN_FAILED_MESSAGE) from None
    return jsonify(_issued(acct, issued))


@bp.route("/logout", methods=["POST"], provide_automatic_options=False)
def logout():
    sessions.revoke(db(), g.session.session_id)
    return jsonify({"ok": True})


@bp.route("/session", methods=["GET"], provide_automatic_options=False)
def session():
    s = g.session
    return jsonify({"account": {"id": s.account_id, "email": s.email, "role": s.role,
                                "nickname": nicknames.get(db(), s.account_id)},
                    "device_name": s.device_name, "expires_at": s.expires_at})


@bp.route("/password", methods=["POST"], provide_automatic_options=False)
@hashing
def change_password():
    body = _body("old_password", "new_password")
    s = g.session
    conn = db()
    try:
        revoked = service.change_password(conn, s.account_id, body["old_password"], body["new_password"],
                                          source=guard.rate_source(g.source))
    except RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    except PasswordPolicyError as e:
        raise ApiError(400, "weak_password", str(e)) from None
    except service.LoginFailed:
        raise ApiError(403, "wrong_password", WRONG_OLD_PASSWORD) from None
    try:
        issued = sessions.issue(conn, s.account_id, s.device_name)
    except ValueError:                  # 改完以后账号刚被停用
        raise ApiError(401, "unauthorized", "需要有效的令牌", {"WWW-Authenticate": "Bearer"}) from None
    return jsonify({"token": issued.token, "expires_at": issued.expires_at, "sessions_revoked": revoked})


def _mail_enabled() -> None:
    if not current_app.config.get("SPARK_MAIL_ENABLED"):
        raise ApiError(503, "reset_unavailable", resets.UNAVAILABLE_MESSAGE)


@bp.route("/password/forgot", methods=["POST"], provide_automatic_options=False)
def forgot_password():
    _mail_enabled()
    body = _body("email")
    try:
        resets.request(db(), body["email"], source=guard.rate_source(g.source))
    except RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    except EmailError:
        raise ApiError(400, "bad_email", "邮箱格式不对") from None
    resp = jsonify({"ok": True, "message": resets.FORGOT_MESSAGE})
    resp.status_code = 202
    return resp


@bp.route("/password/reset", methods=["POST"], provide_automatic_options=False)
def reset_password():
    _mail_enabled()
    body = _body("email", "code", "new_password")
    return _reset(body)


@hashing
def _reset(body: dict):
    _count_source()                     # 按来源限流（跟 login 共用）：换着邮箱试的，超过上限在算 scrypt 之前就回 429
    try:
        revoked = resets.reset_with_code(db(), body["email"], body["code"], body["new_password"],
                                         source=guard.rate_source(g.source))
    except RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    except PasswordPolicyError as e:
        raise ApiError(400, "weak_password", str(e)) from None
    except resets.CodeInvalid:
        raise ApiError(400, "code_invalid", resets.CODE_INVALID_MESSAGE) from None
    return jsonify({"ok": True, "sessions_revoked": revoked})

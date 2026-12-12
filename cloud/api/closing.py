"""账号注销的接口（v0.7 批 7c，docs/云端规格/v0.7-社交与数据主权.md 第五节）。

GET  /api/v1/account                  本人的账号信息；注销中多一项 closing: {at, purge_at, by}
POST /api/v1/account/closing          {password} 申请注销：30 天后清除。本人别的会话作废，这一个保留
POST /api/v1/account/closing/cancel   {password} 取消注销（清除开始后 409 already_purging）
账号一律取自令牌。注销中的账号只能用这几个、导出、登出（门在 cloud/api/app.py 的 before_request，白名单）。
"""

from __future__ import annotations

from flask import Blueprint, g, jsonify

from cloud.accounts import closing, nicknames
from cloud.accounts.ratelimit import RateLimited
from cloud.api import guard
from cloud.api.app import db
from cloud.api.auth import _body, _rate_limited, hashing
from core.api_v1.errors import ApiError

bp = Blueprint("closing", __name__)


def _error(e: closing.ClosingError) -> ApiError:
    return ApiError(e.status, e.code, e.message)


@bp.route("/account", methods=["GET"], provide_automatic_options=False)
def get_account():
    s = g.session
    conn = db()
    out = {"id": s.account_id, "email": s.email, "role": s.role, "nickname": nicknames.get(conn, s.account_id)}
    state = closing.info(conn, s.account_id)
    if state is not None:
        out["closing"] = state
    return jsonify(out)


@bp.route("/account/closing", methods=["POST"], provide_automatic_options=False)
@hashing
def request_closing():
    body = _body("password")
    s = g.session
    conn = db()
    try:
        closing.confirm_password(conn, s.account_id, body["password"], source=guard.rate_source(g.source))
        state = closing.request(conn, s.account_id, actor_id=s.account_id, keep_session=s.session_id)
    except RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    except closing.ClosingError as e:
        raise _error(e) from None
    return jsonify({"closing": state})


@bp.route("/account/closing/cancel", methods=["POST"], provide_automatic_options=False)
@hashing
def cancel_closing():
    body = _body("password")
    s = g.session
    conn = db()
    try:
        closing.confirm_password(conn, s.account_id, body["password"], source=guard.rate_source(g.source))
        closing.cancel(conn, s.account_id, actor_id=s.account_id)
    except RateLimited as e:
        raise _rate_limited(e.retry_after) from None
    except closing.ClosingError as e:
        raise _error(e) from None
    return jsonify({"ok": True})

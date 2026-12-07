"""/api/v1/account/*：本人的账号设置。目前只有昵称（Spark Cloud v0.3；规则见 cloud/accounts/nicknames.py）。

PUT /account/nickname  {"nickname": "…"} → {"nickname": "…"}
- 400 bad_nickname：不合规（长度、字符、保留名、全数字，也包括缺了、空了：设了不能清空）。
- 409 nickname_taken：重名（按 nickname_key 比：NFKC、不分大小写、去空格）。
- 429 rate_limited：滚动 24 小时改了 3 次，带 Retry-After。
- 新昵称跟现在的一样（按 nickname_key 比）：直接 200，不算次数。
账号一律取自令牌。
"""

from __future__ import annotations

from flask import Blueprint, g, jsonify, request

from core.api_v1.errors import ApiError
from cloud.accounts import nicknames
from cloud.api.app import db
from cloud.api.auth import _rate_limited

bp = Blueprint("account", __name__)


@bp.route("/nickname", methods=["PUT"], provide_automatic_options=False)
def put_nickname():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "请求体要是 JSON 对象")
    raw = data.get("nickname")
    try:
        text = nicknames.change(db(), g.session.account_id, raw)
    except nicknames.NicknameError as e:
        raise ApiError(400, "bad_nickname", str(e)) from None
    except nicknames.NicknameTaken:
        raise ApiError(409, "nickname_taken", nicknames.TAKEN_MESSAGE) from None
    except nicknames.NicknameLimited as e:
        raise _rate_limited(e.retry_after) from None
    return jsonify({"nickname": text})

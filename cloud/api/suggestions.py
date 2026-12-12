"""/api/v1/suggestions：订阅建议（v0.6 批 6a，docs/云端规格/v0.6-内容流转.md 第三节）。

- POST   /suggestions        {kind, url, title, reason?, from_feed_id?} → 201 {id, status}
- GET    /suggestions        我提过的，含状态和处理意见（不含链接和别人的）
- DELETE /suggestions/<id>   撤回自己还在处理的；已处理的 409；别人的、不存在的 404
- GET    /merge-offers       我的合并询问（v0.6 批 6c，只列还在等我回答的；别人的看不到）
- POST   /merge-offers/<id>  {accept: true|false}：同意就停用我的私人订阅、改关注公共订阅，不复制任何文件；
                             别人的、不存在的 404；已回答或已过期 409

已经在公共目录里的链接回 409 already_public，带该订阅的 id，客户端可以直接去关注。
带个人令牌、账号密码的链接回 400 bad_link。每人最多同时 10 条在处理，超出 409 too_many。
"""

from __future__ import annotations

from flask import Blueprint, current_app, g, jsonify, request

from cloud.accounts import merge_offers, suggestions
from cloud.private import feeds as private_feeds
from cloud.api.app import db
from cloud.public import linkrules
from cloud.public import subscriptions as public_subs
from cloud.public.library import locate as locate_library
from core.api_v1.errors import ApiError

bp = Blueprint("suggestions", __name__)


def _public_identities() -> dict:
    """{规整链接的哈希: 公共订阅 id}。订阅列表读不出来按 503 回，不当作「没有」。"""
    try:
        items = public_subs.list_all(locate_library(current_app.config["SPARK_DATA_ROOT"]))
    except public_subs.StoreCorrupt:
        raise ApiError(503, "subscriptions_unavailable", "公共订阅列表读不出来") from None
    out: dict = {}
    for item in items:
        url, sub_id = item.get("url"), item.get("id")
        if not isinstance(url, str) or not isinstance(sub_id, str):
            continue
        try:
            out.setdefault(linkrules.link_identity(url), sub_id)
        except ValueError:
            continue
    return out


def _from_feed(feed_id, kind, title):
    """从自己的私人订阅取链接、种类、名字。不是自己的、不存在的一律 404。链接在这里解密，不回给客户端。"""
    cipher = current_app.extensions["spark_report_cipher"]
    if cipher is None:
        raise ApiError(503, "workbench_unavailable", "云端工作台暂未启用")
    if not isinstance(feed_id, str) or not feed_id or len(feed_id) > 64:
        raise ApiError(404, "not_found", "没有这个私人订阅")
    row = db().execute("SELECT * FROM private_feeds WHERE id = ? AND account_id = ?",
                       (feed_id, g.session.account_id)).fetchone()
    if row is None or not len(row["config"]):
        raise ApiError(404, "not_found", "没有这个私人订阅")
    try:
        url = private_feeds.config(cipher, dict(row))["url"]
    except Exception:  # noqa: BLE001  解不开（钥匙换过、数据坏了）：不细说
        raise ApiError(404, "not_found", "没有这个私人订阅") from None
    return row["kind"], url, title if isinstance(title, str) and title.strip() else row["title"]


@bp.route("/suggestions", methods=["POST"], provide_automatic_options=False)
def create():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "请求体要是 JSON 对象")
    allowed = {"kind", "url", "title", "reason", "from_feed_id"}
    if set(data) - allowed:
        raise ApiError(400, "bad_request", "请求里有不认识的项")
    kind, url, title = data.get("kind"), data.get("url"), data.get("title")
    feed_id = data.get("from_feed_id")
    if feed_id is not None and url is None:
        kind, url, title = _from_feed(feed_id, kind, title)         # 「建议转公共」按钮：链接由服务端从私人订阅里取
    try:
        made = suggestions.create(
            db(), g.session.account_id, kind=kind, url=url, title=title,
            reason=data.get("reason", ""), from_feed_id=feed_id,
            public_identities=_public_identities())
    except suggestions.Invalid as e:
        raise ApiError(400, "bad_link" if "链接" in str(e) else "bad_request", str(e)) from None
    except suggestions.AlreadyPublic as e:
        resp = jsonify({"error": {"code": "already_public", "message": "这个订阅已经在公共目录里，直接关注就行",
                                  "sub_id": e.sub_id}})
        resp.status_code = 409
        return resp
    except suggestions.Duplicate:
        raise ApiError(409, "duplicate", "你已经为这个源提过建议，正在等管理员处理") from None
    except suggestions.TooMany:
        raise ApiError(409, "too_many", f"同时最多 {suggestions.MAX_OPEN_PER_ACCOUNT} 条建议在处理，请等处理完再提") from None
    return jsonify(made), 201


@bp.route("/suggestions", methods=["GET"], provide_automatic_options=False)
def mine():
    return jsonify({"items": suggestions.list_for_account(db(), g.session.account_id)})


@bp.route("/suggestions/<suggestion_id>", methods=["DELETE"], provide_automatic_options=False)
def withdraw(suggestion_id):
    if len(suggestion_id) > 64:
        raise ApiError(404, "not_found", "没有这条建议")
    try:
        suggestions.withdraw(db(), g.session.account_id, suggestion_id)
    except suggestions.NotFound:
        raise ApiError(404, "not_found", "没有这条建议") from None
    except suggestions.NotDecidable as e:
        raise ApiError(409, "already_decided", str(e)) from None
    return jsonify({"ok": True})


@bp.route("/merge-offers", methods=["GET"], provide_automatic_options=False)
def list_merge_offers():
    return jsonify({"items": merge_offers.list_for_account(db(), g.session.account_id)})


@bp.route("/merge-offers/<offer_id>", methods=["POST"], provide_automatic_options=False)
def answer_merge_offer(offer_id: str):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("accept"), bool):
        raise ApiError(400, "bad_request", "要写 accept: true 或 false")
    if len(offer_id) > 64:
        raise ApiError(404, "not_found", "没有这条询问")
    try:
        return jsonify(merge_offers.answer(db(), g.session.account_id, offer_id, body["accept"]))
    except merge_offers.NotFound:
        raise ApiError(404, "not_found", "没有这条询问") from None
    except merge_offers.NotAsked:
        raise ApiError(409, "already_answered", "这条询问已经回答过或已过期") from None

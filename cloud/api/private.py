"""/api/v1/private/*：本人私有库的清单、读、写、删、用量（云端第 2 步方案 3.5 节、5.2 节；约定见 docs/cloud-api.md）。

都要登录（app.py 默认拒绝）。

账号从哪来（方案 5.2 节第 1 条）：
- 处理函数拿库的唯一办法是 private_root()。它只读 g.session.account_id（令牌验出来的会话），
  交出 (本人的库, 本人的缓存)。路径、网址参数、请求体、请求头里都没有「账号」，这里也一概不读。
- 网址参数只读 path（_path_arg）；请求头只读 If-Match、If-None-Match；请求体只在 PUT /private/file 里
  当文件正文原样读，不解析 JSON、表单。tests/test_cloud_isolation.py 有静态检查管着。

库和缓存：
- 库的位置只从 cloud/private/vaults.locate(数据根目录, 账号 id) 来。第一次访问时 vaults.ensure() 建骨架
  （在这个账号的库锁里，已有的不动）；建过的账号记在进程里，以后不再每次拿锁。
- 缓存一个账号一份（files.CacheRegistry），键就是令牌里的账号 id。处理函数只拿到本人的那一份。

文件操作全部交给 cloud/private/files（路径沙箱、dir_fd 加 O_NOFOLLOW、带条件写、删进回收区、名字规则、用量）。
路径放在网址参数里，访问日志不记网址参数，所以私有文件名不进日志。错误消息里不带路径。

请求体上限：只有 PUT /private/file 放大到单个文件的上限（app.py 按接口设），别的接口仍是 64 KB。
并发闸门（第 2 步第 9 批改）：PUT /private/file 先读请求体、后写盘，两道闸门都是拿不到马上回 503，不排队。
- 读请求体：同时最多 guard.MAX_PRIVATE_BODY_READS_IN_FLIGHT（8）个，控内存（每个最多 8 MB）。读完就放回。
- 写盘：读完请求体才进，同时最多 guard.MAX_PRIVATE_WRITES_IN_FLIGHT（4）个。
  慢慢传的客户端只占读的位置，占不住写的位置（Caddy 对这条路径不缓冲请求体，见 cloud/deploy/Caddyfile）。
"""

from __future__ import annotations

import re
import threading

from flask import Blueprint, current_app, g, jsonify, make_response, request

from core.api_v1.errors import ApiError
from cloud.private import files, vaults

bp = Blueprint("private", __name__)

PUT_ENDPOINT = "private.put_file"
MARKDOWN_MIMETYPE = "text/markdown; charset=utf-8"
_ETAG = re.compile(r'^(?:"([0-9a-f]{40})"|([0-9a-f]{40}))$')
_ensured_lock = threading.Lock()


# ---------------------------------------------------------------- 本人的库、缓存、上限

def limits() -> files.Limits:
    return current_app.extensions["spark_private_limits"]


def private_root() -> tuple[vaults.PrivateVault, files.AccountCache]:
    """本人的私有库和缓存。账号只取自令牌：g.session.account_id。第一次访问时建库骨架。"""
    account_id = g.session.account_id
    pv = vaults.locate(current_app.config["SPARK_DATA_ROOT"], account_id)
    ensured = current_app.extensions["spark_private_ensured"]
    with _ensured_lock:
        done = account_id in ensured
    if not done:
        try:
            vaults.ensure(pv)
        except vaults.LockTimeout:
            raise ApiError(503, "busy", "私有库正忙，请稍后再试", {"Retry-After": "2"}) from None
        except vaults.Unavailable:
            raise ApiError(503, "private_unavailable", "私有库还没建好") from None
        with _ensured_lock:
            ensured.add(account_id)
    return pv, current_app.extensions["spark_private_caches"].get(account_id)


# ---------------------------------------------------------------- 参数和条件

def _path_arg() -> str:
    """网址参数 path，只能给一个。"""
    values = request.args.getlist("path")
    if len(values) != 1:
        raise ApiError(400, "bad_path", "要给一个 path 参数")
    return values[0]


def _one_header(name: str):
    values = request.headers.getlist(name)
    if len(values) > 1:
        raise ApiError(400, "bad_precondition", f"{name} 只能给一个")
    return values[0].strip() if values else None


def _if_match():
    raw = _one_header("If-Match")
    if raw is None:
        return None
    m = _ETAG.match(raw)
    if not m:
        raise ApiError(400, "bad_precondition", "If-Match 要是一个 40 位小写十六进制的 sha（可以带双引号）")
    return m.group(1) or m.group(2)


def _if_none_match() -> bool:
    raw = _one_header("If-None-Match")
    if raw is None:
        return False
    if raw != "*":
        raise ApiError(400, "bad_precondition", "If-None-Match 只收 *（表示新建）")
    return True


@bp.errorhandler(files.PreconditionFailed)
def _precondition_failed(e: files.PreconditionFailed):
    """412：返回体里带上当前的 sha（文件不在时是 null），响应头 ETag 也有。"""
    resp = jsonify({"error": {"code": e.code, "message": e.message, "current_sha": e.current_sha}})
    resp.status_code = e.status
    for k, v in e.headers.items():
        resp.headers[k] = v
    return resp


def _etag(sha: str) -> str:
    return f'"{sha}"'


# ---------------------------------------------------------------- 接口

@bp.route("/tree", methods=["GET"], provide_automatic_options=False)
def tree():
    pv, cache = private_root()
    return jsonify(files.list_files(pv, cache))


@bp.route("/file", methods=["GET"], provide_automatic_options=False)
def get_file():
    rel = _path_arg()
    pv, cache = private_root()
    data, sha = files.read(pv, cache, rel)
    resp = make_response(data)
    name = rel.rsplit("/", 1)[-1]
    resp.headers["Content-Type"] = MARKDOWN_MIMETYPE if name.lower().endswith(".md") else "application/octet-stream"
    resp.headers["ETag"] = _etag(sha)
    return resp


@bp.route("/file", methods=["PUT"], provide_automatic_options=False)
def put_file():
    rel = _path_arg()
    if_match = _if_match()
    if_none_match = _if_none_match()
    read_gate = current_app.extensions["spark_private_read_gate"]
    if not read_gate.try_enter():
        raise ApiError(503, "busy", "同时在传的文件太多，请稍后再试", {"Retry-After": "2"})
    try:
        data = request.get_data(cache=False, parse_form_data=False)
    finally:
        read_gate.leave()
    gate = current_app.extensions["spark_private_write_gate"]
    if not gate.try_enter():
        raise ApiError(503, "busy", "同时在写的文件太多，请稍后再试", {"Retry-After": "2"})
    try:
        pv, cache = private_root()
        out = files.write(pv, cache, rel, data, if_match=if_match, if_none_match=if_none_match, limits=limits())
    finally:
        gate.leave()
    resp = jsonify(out)
    resp.status_code = 201 if out["created"] else 200
    resp.headers["ETag"] = _etag(out["sha"])
    return resp


@bp.route("/file", methods=["DELETE"], provide_automatic_options=False)
def delete_file():
    rel = _path_arg()
    if_match = _if_match()
    pv, cache = private_root()
    out = files.delete(pv, cache, rel, if_match=if_match)
    return jsonify({"path": out["path"], "sha": out["sha"], "trashed": True})


@bp.route("/usage", methods=["GET"], provide_automatic_options=False)
def usage():
    pv, cache = private_root()
    u = files.usage(pv, cache)
    lim = limits()
    return jsonify({"used_bytes": u.total, "vault_bytes": u.vault_bytes, "trash_bytes": u.trash_bytes,
                    "quota_bytes": lim.quota_bytes, "file_max_bytes": lim.file_max_bytes,
                    "entries": u.entries, "max_entries": lim.max_entries})

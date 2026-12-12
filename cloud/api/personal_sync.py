"""个人版连接用的下行清单（v0.8 批 8a，docs/云端规格/v0.8-个人版连接.md 3.1）。

GET /api/v1/follows/tree：我关注的订阅各自的文件清单（路径、git blob sha、大小）。路径可直接传给 GET /public/file。
只含账号关注、且还在目录里的订阅；过滤规则同 /public/tree（点开头、.log/.tmp/.partial、符号链接、管理员隐藏的剪藏都不列）。
一个订阅最多 MAX_FILES_PER_SUB 个文件、整个响应最多 MAX_FILES 个，超过的截断并带 truncated。不带账号信息。
"""

from __future__ import annotations

import os

from flask import Blueprint, current_app, g, jsonify

from cloud.accounts import follows
from cloud.api import catalog as catalog_api
from cloud.api import public as public_api
from cloud.api.app import db
from cloud.public import catalog as public_catalog
from cloud.public.library import locate as locate_library

bp = Blueprint("personal_sync", __name__)

MAX_FILES_PER_SUB = 5000
MAX_FILES = 20000


@bp.route("/follows/tree", methods=["GET"], provide_automatic_options=False)
def follows_tree():
    conn = db()
    ids = follows.following(conn, g.session.account_id)
    subs = catalog_api._read_subscriptions()
    lib = locate_library(current_app.config["SPARK_DATA_ROOT"])
    vault_real = os.path.realpath(lib.vault_root)
    wanted = []
    for sid in ids:
        row = public_catalog.get(conn, sid)
        if row is None or not catalog_api._listed(row, subs):          # 已拿掉的订阅不列
            continue
        item = subs[sid]
        folder = catalog_api._folder_of(lib, item, row)
        base = os.path.relpath(folder, vault_real).replace(os.sep, "/") if folder else None
        name = item.get("name") if isinstance(item.get("name"), str) else row["name"]
        kind = item.get("kind") if isinstance(item.get("kind"), str) else row["kind"]
        wanted.append({"id": sid, "name": name, "kind": kind, "folder": base, "files": []})
    if wanted:
        hidden = public_api._hidden()
        everything = [f for f in public_api.list_files(public_api._root(), current_app.extensions["spark_sha_cache"])
                      if f["path"] not in hidden]
    else:
        everything = []
    total = 0
    for entry in wanted:
        base = entry["folder"]
        if base is None:
            continue
        prefix = base + "/"
        for f in everything:
            if not f["path"].startswith(prefix):
                continue
            if len(entry["files"]) >= MAX_FILES_PER_SUB or total >= MAX_FILES:
                entry["truncated"] = True
                break
            entry["files"].append(f)
            total += 1
    return jsonify({"subscriptions": wanted, "count": len(wanted)})

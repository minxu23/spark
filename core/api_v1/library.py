"""/api/v1/ 的只读数据接口（D4）：订阅列表、标签索引、相关推荐。

只做阶段 E 手机要用的三样。手机今天读的是同步过来的文件：
- .spark-subscriptions.json（数据线同步时现写的副本）→ GET /subscriptions；
- Spark/.tags.json → GET /tags；
- Spark/.related.json → GET /related。
这三个文件里有两个以点开头，沙箱不让文件同步接口碰点开头的路径，所以手机要从这里取。
没有搜索接口：手机的搜索和主题检索都在手机本地跑，不用服务端的接口。
没有写接口：手机只读标签和推荐；检查订阅是任务（type "check"），走任务接口。

返回里的路径都是相对笔记库的路径，不含本机的绝对路径。
"""

from __future__ import annotations

import os

from flask import jsonify, request, send_file

from core import related_store, tags, vault
from core.api_v1 import sandbox
from core.api_v1.errors import ApiError
from core.services import covers as covers_service
from core.services import sources as sources_service

SPARK = vault.SPARK_DIRNAME + "/"


def _subscriptions():
    # 晚导入：cable_sync 很重，只有真的来要订阅列表时才载入
    from core import cable_sync
    return cable_sync.export_subscriptions(vault.vault_root())


def _main_key(rel: str) -> str | None:
    """笔记库相对路径 → .related.json 里用的键（相对 Spark/）。不在 Spark/ 下返回 None。"""
    return rel[len(SPARK):] if rel.startswith(SPARK) and len(rel) > len(SPARK) else None


def register(app) -> None:
    @app.get("/subscriptions")
    def subscriptions():
        """{"subscriptions": [...]}：跟数据线同步给手机的一样（core/cable_sync.export_subscriptions）。
        folder 是相对笔记库的路径；在笔记库外面的是空串。"""
        return jsonify({"subscriptions": _subscriptions()})

    @app.get("/sources")
    def sources():
        """{"sources": [...]}：上书架的来源目录（播客、信息源、会议等），含未读数、订阅分类、会议年份与封面状态。
        rel 相对 Spark/，不含本机绝对路径。"""
        return jsonify({"sources": sources_service.list_sources(vault.vault_root())})

    @app.get("/sources/cover")
    def source_cover():
        """返回缓存好的来源封面原图，带 Cache-Control；没有封面回 404。rel 相对 Spark/，走现有路径检查。"""
        rel = request.args.get("rel", "")
        sandbox.check_relative(rel)
        sandbox.vault_path(SPARK + rel)
        hit = covers_service.get_cover(rel)
        if hit is None:
            raise ApiError(404, "cover_not_found", "该来源没有缓存封面")
        file_path, content_type = hit
        resp = send_file(file_path, mimetype=content_type)
        resp.headers["Cache-Control"] = "private, max-age=86400"
        return resp

    @app.get("/agent/icons/candidates")
    def icon_candidates():
        """来源图标的三个候选：{"items":[{id, png(data URI), svg}]}。没装 Pillow 回 503。rel 要在来源列表里。"""
        from core.agent_ops import icons
        rel = request.args.get("rel", "")
        sandbox.check_relative(rel)
        try:
            return jsonify(icons.candidates_json(rel))
        except icons.IconError as e:
            if e.status == 503:
                raise ApiError(503, "pillow_missing", str(e)) from None
            raise ApiError(400, "invalid_request", str(e)) from None

    @app.get("/tags")
    def tags_index():
        """标签索引，格式同 Spark/.tags.json：{version, aliases, kinds, docs, sources}。
        文件没有或坏了：各表为空。docs 的键相对 Spark/。"""
        data = tags.load(vault.vault_root())
        return jsonify({"version": tags.VERSION, "aliases": data["aliases"], "kinds": data["kinds"],
                        "docs": data["docs"], "sources": data.get("sources") or {}})

    @app.get("/related")
    def related():
        """不带 path：整份相关推荐，格式同 Spark/.related.json：{version, docs}，键和 p 相对 Spark/。
        带 path（相对笔记库，例如 Spark/剪藏/x.md）：{path, items: [{path, reason}]}，
        items 里的 path 也相对笔记库；不是条目、没有推荐、推荐的那篇已经不在了，都是空列表。"""
        data = related_store.load(vault.vault_root())
        if "path" not in request.args:
            return jsonify(data)
        rel = request.args.get("path", "")
        sandbox.vault_path(rel)   # 写法不对或越出笔记库：400 bad_path
        key = _main_key(rel)
        items = []
        for r in data["docs"].get(key, []) if key else []:
            try:
                target = sandbox.vault_path(SPARK + r["p"])
            except ApiError:
                continue   # 推荐里的路径不合规：丢掉这一条
            if os.path.isfile(target):
                items.append({"path": SPARK + r["p"], "reason": r["r"]})
        return jsonify({"path": rel, "items": items})

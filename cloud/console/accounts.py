"""管理后台：账号页（云端第 2 步方案 4.4 节第 2 行，4.3 节「防越权」第 4 条）。

- GET  /accounts                  列表：邮箱、角色、状态、注册时间、私有库的文件数和字节数。
- POST /accounts/disable          停用（表单里带 account_id）。auth_epoch 加一，全部会话作废。审计 account.disable。
- POST /accounts/enable           恢复。旧会话不复活。审计 account.enable。
- POST /accounts/revoke-sessions  作废全部会话（接口令牌和后台会话都作废），不动密码。审计 session.revoke_all。
审计都由 cloud/accounts/store 写，actor 是当前管理员的账号 id。

不做的：
- 改角色、重设密码：只在主机上用命令（方案 8.2 第 10 条）。这里不显示也不接收任何密码。
- 对自己停用、恢复、作废会话：拒绝，免得把自己关在外面；要做请在主机上用命令。
- 停用、恢复只处理 role = 'user' 的账号。对象是管理员回 409，库不动、不写审计：后台被攻破时
  不能把停用的管理员恢复出来，也不能停用别的管理员（方案 4.3 节）。管理员账号只能用主机命令改。
  作废全部会话对管理员仍可用（只会让人重新登录，不给任何权限）。
- 看私有内容：没有「以某用户身份查看」，不列文件名。私有库只统计文件数和字节数：
  从数据根目录一级一级用 dir_fd 打开 users/<id>/vault，不跟随符号链接（cloud/private/vaults.open_parts），
  os.fwalk 只数普通文件。库不在、打不开显示「—」，不显示异常原文。
"""

from __future__ import annotations

import os
import stat
from typing import Optional

from flask import redirect, request

from cloud.accounts import store
from cloud.console.web import admin, data_root, db, error_page, form_text, page
from cloud.private import vaults

ADMIN_ONLY_CLI = "管理员账号只能用主机命令改（停用、恢复）"
MESSAGES = {"disabled": "账号已停用，全部会话已作废", "enabled": "账号已恢复（旧会话不会复活）",
            "revoked": "这个账号的全部会话已作废"}


def private_stats(root: str, account_id: str) -> Optional[tuple[int, int]]:
    """(文件数, 字节数)。私有库不在、打不开、id 不对：None。只数，不收集名字。"""
    try:
        pv = vaults.locate(root, account_id)
        fd = vaults.open_parts(pv.data_root, pv.vault_parts)
    except (ValueError, OSError):
        return None
    count = total = 0
    try:
        for _top, _dirs, files, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False):
            for name in files:
                try:
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    count += 1
                    total += st.st_size
    except OSError:
        return None
    finally:
        os.close(fd)
    return count, total


def _rows() -> list[dict]:
    root = data_root()
    out = []
    for a in store.list_all(db()):
        stats = private_stats(root, a["id"])
        out.append({"id": a["id"], "email": a["email"], "nickname": a["nickname"], "role": a["role"], "status": a["status"],
                    "created_at": a["created_at"], "disabled_at": a["disabled_at"],
                    "files": None if stats is None else stats[0], "bytes": None if stats is None else stats[1]})
    return out


def _list_page(code: int = 200, *, error: str = ""):
    msg = MESSAGES.get(request.args.get("msg", ""), "")
    return page("accounts.html", code, accounts=_rows(), error=error, message=msg,
                me=admin().account_id)


def list_accounts():
    return _list_page()


def _find(account_id: str):
    if not account_id:
        return None
    return db().execute("SELECT id, email, role FROM accounts WHERE id = ?", (account_id,)).fetchone()


def _act(kind: str):
    aid = form_text("account_id", 64)
    if not aid:
        return error_page(400, "缺账号的 id")
    row = _find(aid)
    if row is None:
        return _list_page(404, error="没有这个账号")
    me = admin()
    if row["id"] == me.account_id:
        return _list_page(409, error="不能对自己的账号做这个操作；要做请在主机上用命令")
    if kind in ("disable", "enable") and row["role"] != "user":
        return _list_page(409, error=ADMIN_ONLY_CLI)
    if kind == "disable":
        store.set_status(db(), row["email"], "disabled", actor=me.account_id)
        return redirect("/accounts?msg=disabled", code=303)
    if kind == "enable":
        store.set_status(db(), row["email"], "active", actor=me.account_id)
        return redirect("/accounts?msg=enabled", code=303)
    store.revoke_sessions(db(), row["email"], actor=me.account_id)
    return redirect("/accounts?msg=revoked", code=303)


def disable_account():
    return _act("disable")


def enable_account():
    return _act("enable")


def revoke_account_sessions():
    return _act("revoke")


ROUTES = [
    ("/accounts", "accounts_list", list_accounts, ["GET"]),
    ("/accounts/disable", "accounts_disable", disable_account, ["POST"]),
    ("/accounts/enable", "accounts_enable", enable_account, ["POST"]),
    ("/accounts/revoke-sessions", "accounts_revoke_sessions", revoke_account_sessions, ["POST"]),
]

"""admin site sync-domain：把 cloud.json 的 domain 改成站点设置里的新主域名（只改这一项，其余原样）。

站点设置（主域名、旧域名、部署名）在主机上只放 /etc/spark/site.env（cloud/config.SITE_ENV）。
cloud.json 的 domain 是 admin init 写下的旧记录，config.load 要求它是主域名或旧域名之一，否则接口进程拒绝启动。
spark-release set-domain 改完 site.env 以后调这条命令，免得去掉旧域名（--drop-alias）后两边对不上。
cloud.json 里没有 domain：什么都不做。写法同 admin mail set：数据根目录里 mkstemp、fchmod、fsync、os.replace；
cloud.json 是符号链接就拒绝；顺序同 mail set：开事务，插审计 site.sync_domain，原子换名，提交；
提交失败时用原内容把 cloud.json 还原，审计随回滚消失；以 root 跑直接拒绝（spark-release 用 runuser 以 spark 身份调它）。
"""

from __future__ import annotations

import os
import sqlite3

from cloud import config, db
from cloud.accounts.common import ADMIN_ACTOR, audit
from cloud.admin.mail import EXIT_FAIL, EXIT_OK, _read_original, _restore, _write_json_atomic


def run_sync_domain(args, data_root: str, out, err) -> int:
    where = "spark-cloud admin site sync-domain"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print(f"{where}：不以 root 跑。要以 spark 身份跑（spark-release set-domain 会这样调它）", file=err)
        return EXIT_FAIL
    raw = getattr(args, "domain", None)
    try:
        if not raw:
            raise config.ConfigError("要给 --domain <新主域名>")
        domain = config._domain(raw, "--domain")
        path = os.path.join(data_root, config.FILE_NAME)
        if os.path.islink(path):
            raise config.ConfigError(f"{path} 是符号链接，不改它")
        if not os.path.isfile(path):
            print(f"{path} 不存在：没有 domain 要同步", file=out)
            return EXIT_OK
        data = config.read_file(data_root)
        if data.get("domain") in (None, ""):
            print(f"{config.FILE_NAME} 里没有 domain：不用同步", file=out)
            return EXIT_OK
        if data["domain"] == domain:
            print(f"{config.FILE_NAME} 的 domain 已经是 {domain}", file=out)
            return EXIT_OK
        old = data["domain"]
        new = dict(data)
        new["domain"] = domain
        conn = db.open_db(data_root)
    except config.ConfigError as e:
        print(f"{where}：没改。{e}", file=err)
        return EXIT_FAIL
    except (OSError, sqlite3.Error) as e:      # FileNotFoundError（没有库）也是 OSError
        print(f"{where}：没改。{e.__class__.__name__}：{e}", file=err)
        return EXIT_FAIL
    replaced = False
    try:
        orig, orig_mode = _read_original(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            audit(conn, ADMIN_ACTOR, "site.sync_domain", "", f"domain {old} -> {domain}")
            _write_json_atomic(path, new)
            replaced = True            # 从这里起，文件已换成新的
            conn.execute("COMMIT")
            replaced = False
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if replaced:
                try:
                    _restore(path, orig, orig_mode)
                except OSError:
                    print(f"{where}：严重：提交失败，用原内容还原 {path} 也失败了。现在文件里是新内容，没有审计。人工核对", file=err)
                    raise
                replaced = False
            raise
    except sqlite3.Error as e:
        print(f"{where}：没改。数据库出错：{e.__class__.__name__}。{path} 保持原样，没有审计", file=err)
        return EXIT_FAIL
    except OSError as e:
        print(f"{where}：没改。写 {path} 出错：{e.__class__.__name__}", file=err)
        return EXIT_FAIL
    finally:
        conn.close()
    print(f"已把 {config.FILE_NAME} 的 domain 从 {old} 改成 {domain}", file=out)
    return EXIT_OK

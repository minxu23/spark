"""admin site sync-domain：把 cloud.json 的 domain 改成站点设置里的新主域名（只改这一项，其余原样）。

站点设置（主域名、旧域名、部署名）在主机上只放 /etc/spark/site.env（cloud/config.SITE_ENV）。
cloud.json 的 domain 是 admin init 写下的旧记录，config.load 要求它是主域名或旧域名之一，否则接口进程拒绝启动。
spark-release set-domain 改完 site.env 以后调这条命令，免得去掉旧域名（--drop-alias）后两边对不上。
cloud.json 里没有 domain：什么都不做。写法同 admin mail set：数据根目录里 mkstemp、fchmod、fsync、os.replace；
cloud.json 是符号链接就拒绝；以 root 跑直接拒绝（spark-release 用 runuser 以 spark 身份调它）。
"""

from __future__ import annotations

import os

from cloud import config
from cloud.admin.mail import EXIT_FAIL, EXIT_OK, _write_json_atomic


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
        _write_json_atomic(path, new)
    except config.ConfigError as e:
        print(f"{where}：没改。{e}", file=err)
        return EXIT_FAIL
    except OSError as e:
        print(f"{where}：没改。写 {path} 出错：{e.__class__.__name__}", file=err)
        return EXIT_FAIL
    print(f"已把 {config.FILE_NAME} 的 domain 从 {old} 改成 {domain}", file=out)
    return EXIT_OK

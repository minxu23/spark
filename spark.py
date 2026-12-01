"""
Spark：一个进程、一个端口、一个入口。

    python3 spark.py          （或双击「启动 Spark.command」）

D5 以后这是兼容壳：真正的启动入口是 bin/spark-server（spark_server/server.py）。
这里用同一份 build 和 run，配置全走默认来源（不读命令行参数；环境变量和 $SPARK_HOME/server.json 照读），
所以 `python3 spark.py` 跟以前一样：127.0.0.1:8760、全部 app、同样的后台服务。

落地页在 /（spark_server/hub.py），各 app 挂在 /summit/、/notes/、/read/、/review/ 下，/api/v1/ 是新接口。
用 WSGI 层的 DispatcherMiddleware 按前缀分发，每个 app 收到的仍然是自己原来的 /api/env 这种路径。

模块级的这些名字（application、hub、APPS、各 app 的 server 模块、各 core 模块）留给测试和老代码用。
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from apps.notes2insight import server as notes_server  # noqa: E402,F401
from apps.reader import server as reader_server  # noqa: E402,F401
from apps.review import server as review_server  # noqa: E402,F401
from apps.summit2md import server as summit_server  # noqa: E402,F401
from core import cable_sync  # noqa: E402,F401
from core.api_v1 import device as device_entry  # noqa: E402,F401
from core import cleanup  # noqa: E402,F401
from core import github_sync  # noqa: E402,F401
from core import model_catalog  # noqa: E402,F401
from core import related_store  # noqa: E402,F401
from core import remote_tasks  # noqa: E402,F401
from core import search_index  # noqa: E402,F401
from core import tags as core_tags  # noqa: E402,F401
from spark_server import config as server_config  # noqa: E402
from spark_server import server  # noqa: E402
from spark_server.hub import APPS, _job_count, _other_jobs, _syncing, hub  # noqa: E402,F401

CONFIG = server_config.load([])
PORT = CONFIG.port
BUILT = server.build(CONFIG)
application = BUILT.application


def main() -> None:
    server.run(CONFIG, BUILT)


if __name__ == "__main__":
    main()

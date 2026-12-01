"""python3 -m spark_server：跟 bin/spark-server 一样。"""

import sys

from spark_server.server import main

sys.exit(main())

"""别名：订阅存储搬到了 core/subscriptions_store.py（B9）。

老的 `from apps.summit2md import subscriptions_store` / `from . import subscriptions_store` 照样能用：
这里把模块表里的自己换成 core 那个模块，拿到的是同一个对象，测试里 patch STORE_PATH 也作用在真正干活的模块上。
新代码直接 `from core import subscriptions_store`。
"""

import sys

from core import subscriptions_store as _impl

sys.modules[__name__] = _impl

"""文件名、文件夹名的清洗规则。

sanitize_filename 原本在 apps/summit2md/pipeline.py（C6 第 4 小批搬来，那里转出同一个对象）。
节目文件夹名、订阅的默认文件夹（core/subscriptions_store.default_folder）都用它，规则只有这一份。
"""

from __future__ import annotations

import re


def sanitize_filename(name: str, maxlen: int = 120) -> str:
    name = (name or "untitled").strip()
    name = re.sub(r'[\\/:*?"<>|]', " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    # "." / ".." 当目录名会指向当前/上级目录；开头的点会变成隐藏文件
    name = name.lstrip(". ")
    if not name:
        name = "untitled"
    # 截断后可能刚好停在空格后面；不去掉的话再清洗一遍会得到另一个名字（少了末尾
    # 空格），订阅记下的文件夹和实际写入的文件夹就对不上了
    return name[:maxlen].rstrip()

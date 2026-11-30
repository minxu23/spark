"""
只读检查笔记库里所有处理记录（.manifest.json）：对每一份跑 core.manifest.problems，汇总打印。

    python3 tools/check_manifests.py <笔记库的 Spark 目录>
    python3 tools/check_manifests.py <笔记库的 Spark 目录> --json

只读：用普通的 json 读文件，不拿锁，不写任何东西，不在被扫描的目录里建任何文件。
名字以点开头的文件夹不进（.cache、.git 这类）。

打印：
- 每个有问题的文件夹的问题数；
- 按问题种类汇总（去掉「条目 xxx：」和具体的值，同一种的并在一起），每种给数量和最多 3 个例子文件夹；
- 合计：文件夹数、行数、ok 的行数；
- 顶层、行、条目里各出现过哪些字段、各出现了几次（看有哪些旧写法还在）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from typing import Optional

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from core import manifest  # noqa: E402

EXAMPLES = 3
_PREFIX = re.compile(r"^条目 .+?：")
_ENTRY_ID = re.compile(r"entry\.id 是 .+?，")


def kind_of(message: str) -> str:
    """去掉「条目 xxx：」和具体的值，同一种问题得到同一句话。多出来的字段名保留（要知道是哪个字段）。"""
    text = _PREFIX.sub("", message)
    text = _ENTRY_ID.sub("entry.id 是别的值，", text)
    if "定义里没有的字段：" in text:
        return text
    head, sep, _tail = text.rpartition("：")
    return head if sep else text


def find_manifests(root: str) -> list[str]:
    found = []
    for here, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        if manifest.NAME in files:
            found.append(here)
    return found


def _read(folder: str) -> tuple[Optional[object], str]:
    """(内容, 读不出来的原因)。只读打开。"""
    try:
        with open(manifest.path(folder), "r", encoding="utf-8") as f:
            return json.load(f), ""
    except (OSError, ValueError) as e:
        return None, f"读不出来：{e}"


def scan(root: str) -> dict:
    folders: dict[str, list[str]] = {}
    kinds: Counter = Counter()
    kind_folders: dict[str, list[str]] = {}
    top_keys: Counter = Counter()
    row_keys: Counter = Counter()
    entry_keys: Counter = Counter()
    rows = ok_rows = 0
    all_folders = find_manifests(root)
    for folder in all_folders:
        name = os.path.relpath(folder, root)
        data, why = _read(folder)
        found = [why] if why else manifest.problems(data, folder)
        if found:
            folders[name] = found
        for message in found:
            kind = "处理记录文件读不出来" if why else kind_of(message)
            kinds[kind] += 1
            names = kind_folders.setdefault(kind, [])
            if name not in names:
                names.append(name)
        if not isinstance(data, dict):
            continue
        top_keys.update(data.keys())
        entries = data.get("entries")
        for row in (entries.values() if isinstance(entries, dict) else []):
            rows += 1
            if not isinstance(row, dict):
                continue
            if row.get("ok") is True:
                ok_rows += 1
            row_keys.update(row.keys())
            if isinstance(row.get("entry"), dict):
                entry_keys.update(row["entry"].keys())
    return {
        "root": root,
        "folders": len(all_folders),
        "rows": rows,
        "ok_rows": ok_rows,
        "problem_folders": {name: len(msgs) for name, msgs in folders.items()},
        "problem_kinds": [{"kind": k, "count": n, "examples": kind_folders[k][:EXAMPLES]}
                          for k, n in kinds.most_common()],
        "top_keys": dict(sorted(top_keys.items())),
        "row_keys": dict(sorted(row_keys.items())),
        "entry_keys": dict(sorted(entry_keys.items())),
    }


def _counts(title: str, counts: dict) -> list[str]:
    return [title] + [f"  {k}：{n}" for k, n in counts.items()]


def render(report: dict) -> str:
    out = [f"目录：{report['root']}",
           f"文件夹 {report['folders']} 个，行 {report['rows']} 行，ok 的行 {report['ok_rows']} 行",
           f"有问题的文件夹 {len(report['problem_folders'])} 个", ""]
    if report["problem_folders"]:
        out.append("每个文件夹的问题数：")
        out += [f"  {n}  {name}" for name, n in sorted(report["problem_folders"].items(), key=lambda x: (-x[1], x[0]))]
        out.append("")
    if report["problem_kinds"]:
        out.append("按问题种类：")
        for item in report["problem_kinds"]:
            out.append(f"  {item['count']}  {item['kind']}")
            out += [f"      例：{name}" for name in item["examples"]]
        out.append("")
    out += _counts("顶层字段（出现几次）：", report["top_keys"]) + [""]
    out += _counts("行字段（出现几次）：", report["row_keys"]) + [""]
    out += _counts("条目字段（出现几次）：", report["entry_keys"])
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="只读检查笔记库里所有处理记录")
    parser.add_argument("root", help="笔记库的 Spark 目录")
    parser.add_argument("--json", action="store_true", help="用 JSON 打印")
    args = parser.parse_args(argv)
    if not os.path.isdir(args.root):
        print(f"不是文件夹：{args.root}", file=sys.stderr)
        return 2
    report = scan(args.root)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())

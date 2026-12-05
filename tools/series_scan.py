#!/usr/bin/env python3
"""只读：对笔记库里每个订阅文件夹跑「认系列」的候选和结构信号（core/series_fold.candidates、plan），不调模型、不写任何文件。

用法：python3 tools/series_scan.py [--vault 笔记库根目录] [--all] [--no-rules]
  --all：没有结构信号的候选也列出来。
  --no-rules：当作还没有折叠规则、没有记录，看看从零开始会认出哪些。
每个订阅打印：篇数；每条候选的开头、篇数、信号；会不会交给模型（→ 模型）、跳过的原因（已有规则、多数只建议）。
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import organize_rules, series_fold, tag_organize, vault  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--vault", default="", help="笔记库根目录（默认用设置里的）")
    ap.add_argument("--all", action="store_true", help="没有结构信号的候选也列出来")
    ap.add_argument("--no-rules", action="store_true", help="当作还没有折叠规则、没有记录（看看从零开始会认出哪些）")
    args = ap.parse_args(argv)
    root = os.path.expanduser(args.vault) if args.vault else vault.vault_root()
    rules = [] if args.no_rules else organize_rules.load(root)
    lib = tag_organize._library(root)
    folders = sorted({"/".join(e["path"].split("/")[:2]) for e in lib["entries"]
                      if e["path"].count("/") >= 2 and e["type"] == "track"})
    data = {} if (args.vault or args.no_rules) else series_fold._read()
    asked = 0
    for folder_rel in folders:
        name = folder_rel.split("/")[1]
        rows = series_fold._sub_rows(lib, folder_rel)
        cands = series_fold.candidates([r["title"] for r in rows])
        if not args.all:
            cands = [c for c in cands if c["signals"]]
        if not cands:
            continue
        todo = {p["where"]["title_contains"]: p for p in series_fold.plan(rows, folder_rel, rules, data)}
        print(f"## {name}（{len(rows)} 篇）")
        for c in cands:
            title = series_fold.rule_title(c["prefix"])
            where = {"source_contains": name, "title_contains": title}
            cover = series_fold._covered(where, name, rules, folder_rel)
            if title in todo:
                p = todo[title]
                state = "→ 模型（命中过半，只建议）" if p["majority"] else "→ 模型"
                asked += 1
            elif cover:
                state = f"跳过：已有规则「{cover['name']}」"
            elif not c["signals"]:
                state = "没有结构信号"
            else:
                state = "跳过"
            print(f"  「{title}」 {len(c['titles'])} 篇  信号：{'、'.join(c['signals']) or '无'}  {state}")
            for t in c["titles"][:3]:
                print(f"      {t}")
    print(f"\n共 {asked} 条会交给模型确认。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

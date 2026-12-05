"""tests/test_vault_pack_ios.py 的 Python 一侧：用电脑端 core/vault_safe.py 算期望值（B9）。

单独的进程，把工作树放在 sys.path 最前面（不把它拷进仓库，也不调 put_in）。
用法：python3 -I py_expect.py <工作树> < 请求.json > 结果.json
请求 {"op": "check_pack", "root", "rel", "added_at", "pack_b64"}：
  Python 照 _put_in 拼 item，跟 Swift 打的包比：vault_safe.unpack 能解、整个 item 相等（records 也用 ==）、
  每个文件逐字节等于磁盘原文件（file_bytes）。
请求 {"op": "units", "cases": {...}}：frontmatter、_meta_of、kind_of、附件名、摘录的期望值。
"""
import base64
import json
import os
import re
import sys
import urllib.parse

draft = sys.argv[1]
sys.path.insert(0, draft)
from core import clips, layout, vault_safe as vs  # noqa: E402

assert os.path.realpath(vs.__file__).startswith(os.path.realpath(draft)), vs.__file__


def python_item(root, rel, added_at):
    full = os.path.join(root, *rel.split("/"))
    g = vs._gather(root, rel, full)
    meta = vs._meta_of(g["text"], rel, (g["feed_row"] or {}).get("row"))
    # 照 vault_safe._put_in 拼 item 的那几行
    return {"format": vs.PACKAGE_FORMAT, "version": vs.PACKAGE_VERSION, "kind": vs.kind_of(rel), "path": rel, **meta,
            "added_at": added_at, "files": g["files"],
            "records": {"feed_row": g["feed_row"], "tags": g["tag_doc"], "excerpts": g["excerpts"]}}, g


def names_in(text):
    out = []
    for m in vs._ATTACH_RE.finditer(text):
        name = urllib.parse.unquote(m.group(1))
        if not name or name.startswith(".") or "/" in name or "\\" in name:
            continue
        out.append(name)
    return out


def check_pack(req):
    root, rel = req["root"], req["rel"]
    expected, g = python_item(root, rel, req["added_at"])
    raw = base64.b64decode(req["pack_b64"])
    item = vs.unpack(raw)
    res = {"unpack_ok": True, "equal": item == expected, "files_ok": True, "bad_files": []}
    if item != expected:
        res["diff_keys"] = [k for k in set(item) | set(expected) if item.get(k) != expected.get(k)]
    for f in item["files"]:
        with open(os.path.join(root, *f["path"].split("/")), "rb") as fh:
            if vs.file_bytes(f) != fh.read():
                res["files_ok"] = False
                res["bad_files"].append(f["path"])
    # 电脑端认的附件集合（不含缺的）：给测试核对「手机收进来的 == 电脑算的，缺的不在里面」
    res["python_attach"] = g["attach"]
    res["mentioned"] = names_in(g["text"])
    return res


def units(cases):
    out = {"frontmatter": [clips.frontmatter(t) for t in cases["frontmatter"]],
           "names": [names_in(t) for t in cases["names"]],
           "meta": [], "kind": [vs.kind_of(r) for r in cases["kind"]], "excerpts": [], "unquote": [urllib.parse.unquote(s) for s in cases["unquote"]]}
    for text, rel, row in cases["meta"]:
        out["meta"].append(vs._meta_of(text, rel, row))
    for text, rel in cases["excerpts"]:
        head, entries = vs._split_excerpts(text)
        out["excerpts"].append([e for e in entries if vs._excerpt_target(rel) in e])
    return out


req = json.load(sys.stdin)
json.dump({"check_pack": check_pack, "units": lambda r: units(r["cases"])}[req["op"]](req), sys.stdout, ensure_ascii=False)

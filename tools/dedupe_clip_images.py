#!/usr/bin/env python3
"""清理剪藏里已经存下来的重复图：同一篇里看起来一样的图（公众号重复上传，换了 id 和分辨率）只留分辨率最高的一张。
规则就是新剪藏用的 core/clips.merge_lookalikes（宽高比差 1% 以内、64×64 灰度平均差小于 3）。只在本机做，不联网，不调模型。

- 只处理 Spark/剪藏/ 里的 .md；只改正文里的图片引用，别的一字不动。
- 不删图片文件：合并掉的那几张留在 attachments/ 里（别的文章可能也用着）。
- 默认只出清单。带 --apply 才写，--apply 必须给 --backup-dir（不能在笔记库里面）：每篇写之前先拷一份，
  拷失败不写这一篇；写之前再读一次，内容跟第一次读的不一样（有人刚改过）就跳过。
- 写完调 vault_events.notify("cleanup", "edit")。单独跑的命令行里这个通知不起作用，跑完要在电脑上手动触发一次同步。

用法：
  python3 tools/dedupe_clip_images.py [--vault <库>] [--apply --backup-dir <目录>]
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import atomic, clips  # noqa: E402

DEFAULT_VAULT = "/Users/minxu/Documents/Obsidian/minxu"
_REF = re.compile(r"\]\((attachments/[^)\s]+)\)")


def _inside(path: str, folder: str) -> bool:
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return path == folder or path.startswith(folder + os.sep)


def run(vault: str, apply: bool = False, backup_dir: Optional[str] = None) -> list[dict]:
    if apply:
        if not backup_dir:
            raise ValueError("--apply 必须给 --backup-dir")
        if _inside(backup_dir, vault):
            raise ValueError("--backup-dir 不能在笔记库里面")
    folder = os.path.join(vault, *clips.CLIPS_DIR.split("/"))
    out = []
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".md") or name.startswith("."):
            continue
        path = os.path.join(folder, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            text = f.read()
        refs = list(dict.fromkeys(_REF.findall(text)))
        if len(refs) < 2:
            continue
        images = {f"{clips.CLIPS_DIR}/{r}": "" for r in refs}
        new, kept = clips.merge_lookalikes(text, images, vault)
        if new == text:
            continue
        row = {"file": name, "images": len(refs), "dropped": len(images) - len(kept), "written": False}
        if apply:
            row["written"] = _write(path, name, text, new, vault, backup_dir)
        out.append(row)
    if apply and any(r["written"] for r in out):
        from core import vault_events
        vault_events.notify("cleanup", "edit")
    return out


def _write(path: str, name: str, old: str, new: str, vault: str, backup_dir: str) -> bool:
    if not os.access(path, os.W_OK):
        return False
    dest = os.path.join(backup_dir, clips.CLIPS_DIR, name)
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(path, dest)
    except OSError:
        return False
    with open(path, encoding="utf-8") as f:
        if f.read() != old:     # 备份期间被改过，这篇不写
            return False
    st = os.stat(path)
    atomic.write_text(path, new)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    return True


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="清理剪藏里重复存的图（默认只出清单）")
    ap.add_argument("--vault", default=DEFAULT_VAULT, help="笔记库根目录（里面有 Spark/）")
    ap.add_argument("--apply", action="store_true", help="真的写文件；不带只出清单")
    ap.add_argument("--backup-dir", default=None, help="备份放在哪（带 --apply 时必须给，不能在笔记库里面）")
    a = ap.parse_args(argv)
    try:
        rows = run(a.vault, a.apply, a.backup_dir)
    except ValueError as e:
        ap.error(str(e))
    for r in rows:
        print(f"{r['file']}：{r['images']} 张图，去掉 {r['dropped']} 张" + ("，已写" if r["written"] else ""))
    total = sum(r["dropped"] for r in rows)
    print(f"共 {len(rows)} 篇，去掉 {total} 张重复图。" + ("" if a.apply else "（只是清单，没有改文件）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

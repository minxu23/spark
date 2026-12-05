"""重新生成保险箱「包」对照样例（tests/test_vault_pack_ios.py 的 B3 部分用）。

每个样例一个目录：vault/（迷你笔记库）、case.json（rel、added_at）、python_pack.json（电脑端 core/vault_safe.py 打的包）。
这个脚本只在改样例或电脑端的打包格式变了时才跑；跑出来的文件提交进仓库，测试不依赖电脑端代码。

  python3 make.py [电脑端 core/vault_safe.py 所在的工作树]
  工作树的选法（先到先用）：命令行参数；环境变量 SPARK_VAULT_SAFE_ROOT；默认是本仓库自己的 core/。
  参数写 --repo 表示用这个仓库自己的 core/（电脑第 2 步进 main 以后用）。

只读这个脚本里的内容，写这个目录自己；不碰真实笔记库。用电脑端的 _gather、_meta_of、kind_of、pack 照 _put_in 的写法拼包，
不调 put_in（那会把原文移进废纸篓）。
"""
import base64
import hashlib
import json
import os
import shutil
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.realpath(os.path.join(HERE, "..", "..", ".."))
DRAFT = os.environ.get("SPARK_VAULT_SAFE_ROOT") or REPO
if len(sys.argv) > 1:
    DRAFT = REPO if sys.argv[1] == "--repo" else sys.argv[1]
sys.path.insert(0, DRAFT)
from core import vault_safe as vs  # noqa: E402

assert os.path.realpath(vs.__file__).startswith(os.path.realpath(DRAFT)), vs.__file__


def png(w, h, seed):
    rows = b""
    for y in range(h):
        rows += b"\x00" + b"".join(bytes(((seed + 7 * x) % 256, (seed * 3 + 5 * y) % 256, (x * y + seed) % 256)) for x in range(w))

    def ch(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(rows, 9)) + ch(b"IEND", b"")


PDF = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n\x00\xff\xfe binary tail\n"

CLIP_HEAD = '---\ntitle: {title}\nsource: {source}\nurl: {url}\nclipped: {date}\n---\n\n'

CASES = {
    # 带图片、标签、摘录的剪藏
    "clip_image_tags_excerpts": {
        "rel": "Spark/剪藏/20261105_带图的剪藏.md",
        "added_at": "2026-12-01T09:00:00+0000",
        "files": {
            "Spark/剪藏/20261105_带图的剪藏.md": (CLIP_HEAD.format(title="带图的剪藏", source="example.com", url="https://example.com/a?x=1&y=2", date="2026-11-05")
                                                  + "## 摘要\n\n一句话。\n\n## 正文\n\n第一段。\n\n![图一](attachments/fig1.png)\n\n![图二](attachments/fig2.png)\n").encode(),
            "Spark/剪藏/attachments/fig1.png": png(16, 12, 1),
            "Spark/剪藏/attachments/fig2.png": png(9, 9, 2),
            "Spark/.tags.json": json.dumps({"version": 1, "aliases": {}, "kinds": {}, "sources": {},
                                            "docs": {"剪藏/20261105_带图的剪藏.md": ["天气", "示例"]}}, ensure_ascii=False).encode(),
            "Spark/摘录.md": ("# 摘录\n\n## 2026-11-06 08:30\n\n> 第一段。\n\n出处：[[Spark/剪藏/20261105_带图的剪藏|带图的剪藏]]\n\n"
                              "## 2026-11-07 09:00\n\n> 别的文章。\n\n出处：[[Spark/剪藏/别的|别的]]\n").encode(),
        },
    },
    # 带 BOM 和 CRLF 的文章（文件头认不出来，标题取第一个一级标题）
    "bom_crlf": {
        "rel": "Spark/剪藏/20261106_带BOM的文章.md",
        "added_at": "2026-12-01T09:01:00+0000",
        "files": {
            "Spark/剪藏/20261106_带BOM的文章.md": b"\xef\xbb\xbf---\r\ntitle: BOM Title\r\nsource: crlf.example\r\n---\r\n\r\n# CRLF \xe6\xa0\x87\xe9\xa2\x98\r\n\r\n\xe6\xad\xa3\xe6\x96\x87\xe4\xb8\x80\xe8\xa1\x8c\r\n\xe7\xac\xac\xe4\xba\x8c\xe8\xa1\x8c\r\n\xff\xfe\xe5\x9d\x8f\xe5\xad\x97\xe8\x8a\x82\r\n",
        },
    },
    # 标题带引号和 JSON 转义
    "title_escapes": {
        "rel": "Spark/剪藏/20261107_引号.md",
        "added_at": "2026-12-01T09:02:00+0000",
        "files": {
            "Spark/剪藏/20261107_引号.md": ('---\ntitle: "He said \\"hi\\" \\\\ 路径\\n第二行 \\u00e9 \\ud83d\\ude00 \\/ tab\\t"\nsource: "Q \\"S\\""\n'
                                           'url: https://example.com/q\npublished: 2026-11-07\n---\n\n正文 "引号" \\ 反斜杠 😀\n').encode(),
        },
    },
    # 附件名有 %20（文章里写 %20，磁盘上是空格）
    "attachment_space": {
        "rel": "Spark/剪藏/20261108_空格附件.md",
        "added_at": "2026-12-01T09:03:00+0000",
        "files": {
            "Spark/剪藏/20261108_空格附件.md": (CLIP_HEAD.format(title="空格附件", source="space.example", url="https://space.example/p", date="2026-11-08")
                                               + "![带空格](attachments/my%20photo%201.png)\n\n![中文](attachments/%E5%9B%BE%E7%89%87.png)\n").encode(),
            "Spark/剪藏/attachments/my photo 1.png": png(10, 6, 3),
            "Spark/剪藏/attachments/图片.png": png(7, 5, 4),
        },
    },
    # 正文提到、但本机没有的附件（手机打包时进 missing，电脑的包里没有它）
    "attachment_missing": {
        "rel": "Spark/剪藏/20261109_缺附件.md",
        "added_at": "2026-12-01T09:03:30+0000",
        "files": {
            "Spark/剪藏/20261109_缺附件.md": (CLIP_HEAD.format(title="缺附件", source="gone.example", url="https://gone.example/p", date="2026-11-09")
                                             + "![有](attachments/here.png)\n\n![没有](attachments/gone.png)\n\n![没有2](attachments/%E5%9B%BE%20%E4%B8%A2.png)\n").encode(),
            "Spark/剪藏/attachments/here.png": png(8, 8, 5),
        },
    },
    # 带 PDF 的论文
    "paper_pdf": {
        "rel": "Spark/论文/20261009_带PDF的论文.md",
        "added_at": "2026-12-01T09:04:00+0000",
        "files": {
            "Spark/论文/20261009_带PDF的论文.md": (CLIP_HEAD.format(title="带 PDF 的论文", source="arxiv.org", url="https://arxiv.org/abs/0000.00000", date="2026-10-09")
                                                  + "## 摘要\n\n论文摘要。\n\n原件：[PDF](attachments/paper%201.pdf)\n").encode(),
            "Spark/论文/attachments/paper 1.pdf": PDF,
        },
    },
    # 信息文章：日期来自处理记录里的 publish_date
    "feed_publish_date": {
        "rel": "Spark/信息/测试订阅/20261101_某篇信息.md",
        "added_at": "2026-12-01T09:05:00+0000",
        "files": {
            "Spark/信息/测试订阅/20261101_某篇信息.md": "---\ntitle: 某篇信息\n---\n\n信息正文。\n".encode(),
            "Spark/信息/测试订阅/.manifest.json": json.dumps({"entries": {
                "e1": {"relative_path": "20261101_某篇信息.md", "status": "done",
                       "entry": {"publish_date": "20261030", "url": "https://feed.example/a1", "title": "某篇信息"}},
                "e2": {"relative_path": "别的.md", "status": "done", "entry": {"publish_date": "20261031"}}}},
                ensure_ascii=False, indent=2).encode(),
        },
    },
    # 总览页：kind 是空串
    "overview": {
        "rel": "Spark/信息/测试订阅/测试订阅.md",
        "added_at": "2026-12-01T09:06:00+0000",
        "files": {
            "Spark/信息/测试订阅/测试订阅.md": "# 测试订阅 总览\n\n这个订阅的总览页。\n".encode(),
        },
    },
}


def build(root, rel, added_at):
    full = os.path.join(root, *rel.split("/"))
    g = vs._gather(root, rel, full)
    meta = vs._meta_of(g["text"], rel, (g["feed_row"] or {}).get("row"))
    item = {"format": vs.PACKAGE_FORMAT, "version": vs.PACKAGE_VERSION, "kind": vs.kind_of(rel), "path": rel, **meta,
            "added_at": added_at, "files": g["files"],
            "records": {"feed_row": g["feed_row"], "tags": g["tag_doc"], "excerpts": g["excerpts"]}}
    return vs.pack(item)


def main():
    for name, c in CASES.items():
        d = os.path.join(HERE, name)
        shutil.rmtree(d, ignore_errors=True)
        root = os.path.join(d, "vault")
        for rel, data in c["files"].items():
            p = os.path.join(root, *rel.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
        with open(os.path.join(d, "case.json"), "w", encoding="utf-8") as f:
            json.dump({"rel": c["rel"], "added_at": c["added_at"]}, f, ensure_ascii=False, indent=2)
            f.write("\n")
        with open(os.path.join(d, "python_pack.json"), "wb") as f:
            f.write(build(os.path.realpath(root), c["rel"], c["added_at"]))
        print(name, "ok")


if __name__ == "__main__":
    main()

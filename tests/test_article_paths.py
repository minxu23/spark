"""文章路径规则（core/clips.py）：剪藏式文件夹和信息文章。
用例表在 tests/fixtures/article_paths.json，手机端 PathRules 将来对同一张表。"""
import json
import os

import pytest

from core import clips

with open(os.path.join(os.path.dirname(__file__), "fixtures", "article_paths.json"), encoding="utf-8") as f:
    CASES = json.load(f)


@pytest.mark.parametrize("c", CASES, ids=[c["path"] or "empty" for c in CASES])
def test_路径表(c):
    assert clips.article_folder(c["path"]) == c["article_folder"]
    assert clips.is_clip_path(c["path"]) == c["is_clip"]
    assert clips.is_feed_article(c["path"]) == c["is_feed_article"]
    assert clips.is_article_path(c["path"]) == bool(c["article_folder"])


def test_非字符串不报错():
    assert clips.article_folder(None) == "" and not clips.is_feed_article(None)


def test_图片写法按文章文件夹认():
    k = "0123456789abcdef.png"
    for folder in ("Spark/剪藏", "Spark/论文", "Spark/信息跟进/AI Insider"):
        assert clips.image_key_ok_for(folder, f"{folder}/attachments/{k}", "https://x.com/a.png")
    assert not clips.image_key_ok_for("Spark/信息跟进/AI Insider", f"Spark/剪藏/attachments/{k}", "https://x.com/a.png")
    assert not clips.image_key_ok_for("Spark/信息跟进/简报", f"Spark/信息跟进/简报/attachments/{k}", "https://x.com/a.png")
    assert not clips.image_key_ok_for("Spark/信息跟进", f"Spark/信息跟进/attachments/{k}", "")
    assert not clips.image_key_ok_for("Spark/剪藏", f"Spark/剪藏/attachments/{k}", "ftp://x/a.png")
    assert not clips.image_key_ok_for("Spark/剪藏", "Spark/剪藏/attachments/short.png", "")
    assert not clips.image_key_ok_for("Spark/剪藏", f"Spark/剪藏/attachments/{k}.exe", "")
    # 订阅名正好跟以前拿来试的文件名一样（x），不能被当成总览页挡掉
    for name in ("x", "x.md", "attachments"):
        folder = f"Spark/信息跟进/{name}"
        assert clips.image_key_ok_for(folder, f"{folder}/attachments/{k}", "https://x.com/a.png"), name
    for bad in ("Spark/信息跟进/.hidden", "Spark/信息跟进/", "Spark/信息跟进/a/b", "Spark/剪藏/sub"):
        assert not clips.image_key_ok_for(bad, f"{bad}/attachments/{k}", ""), bad

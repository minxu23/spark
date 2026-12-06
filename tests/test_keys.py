import os

import pytest

from core import keys


@pytest.fixture
def two_dirs(tmp_path, monkeypatch):
    """一个 key 目录，外加一个不在查找范围内的闲置目录。"""
    spark = tmp_path / "spark"
    other = tmp_path / "other"
    spark.mkdir()
    other.mkdir()
    monkeypatch.setattr(keys, "SPARK_KEYS_DIR", str(spark))
    monkeypatch.setattr(keys, "SEARCH_DIRS", (str(spark),))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return spark, other


def test_key_文件前后空白会去掉(two_dirs):
    spark, _ = two_dirs
    (spark / "anthropic.key").write_text("  sk-spark\n", encoding="utf-8")
    assert keys.read_key_file("anthropic") == "sk-spark"


def test_查找范围之外的目录不读(two_dirs):
    spark, other = two_dirs
    (other / "anthropic.key").write_text("sk-other", encoding="utf-8")
    assert keys.read_key_file("anthropic") == ""
    assert not hasattr(keys, "LEGACY_KEYS_DIR")


def test_查找顺序_显式传入_环境变量_文件(two_dirs, monkeypatch):
    spark, _ = two_dirs
    (spark / "anthropic.key").write_text("sk-file", encoding="utf-8")

    assert keys.resolve("anthropic") == "sk-file"

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env")
    assert keys.resolve("anthropic") == "sk-env"

    assert keys.resolve("anthropic", "sk-supplied") == "sk-supplied"


def test_没有任何配置时返回空串而不是报错(two_dirs):
    assert keys.read_key_file("anthropic") == ""
    assert keys.resolve("anthropic") == ""
    assert keys.source_of("anthropic") == ""


def test_display_dir_指向实际生效的那个目录(two_dirs):
    spark, _ = two_dirs
    # 一个 key 都没有时，提示 ~/.spark/keys 这一个目录
    assert keys.display_dir() == str(spark)
    (spark / "openrouter.key").write_text("sk-spark", encoding="utf-8")
    assert keys.display_dir() == str(spark)


def test_source_of_能区分来源(two_dirs, monkeypatch):
    spark, _ = two_dirs
    (spark / "anthropic.key").write_text("sk-file", encoding="utf-8")
    assert keys.source_of("anthropic") == os.path.join(str(spark), "anthropic.key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env")
    assert keys.source_of("anthropic") == "env"
    assert keys.source_of("anthropic", "sk-supplied") == "request"


def test_key_文件只认第一行_带注释的第二行不影响(two_dirs):
    spark, _ = two_dirs
    (spark / "openrouter.key").write_text("sk-or-abc\n# 备用的那个\n", encoding="utf-8")
    assert keys.read_key_file("openrouter") == "sk-or-abc"


def test_key_里夹着不可见字符当没配(two_dirs, monkeypatch):
    spark, _ = two_dirs
    (spark / "openrouter.key").write_text("sk-or\rabc", encoding="utf-8")   # 同一行里有 \r
    assert keys.read_key_file("openrouter") == "sk-or"   # splitlines 把它当成两行，取第一行
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant\x01x")
    assert keys.resolve("anthropic") == ""
    assert keys.resolve("anthropic", "sk a b") == ""

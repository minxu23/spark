"""手机和 iPad 底部四个标签：最新、书架、复盘、设置（2026-12-02 用户定，不跟 Mac 的「定期复盘」「系统设置」）。"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_手机底部四个标签用短名():
    src = (ROOT / "apps/mobile-ios/Spark/SparkApp.swift").read_text(encoding="utf-8")
    for label in ('Label("最新"', 'Label("书架"', 'Label("复盘"', 'Label("设置"'):
        assert label in src, label
    assert 'Label("定期复盘"' not in src and 'Label("系统设置"' not in src


def test_手机复盘和设置页标题用短名():
    assert '.navigationTitle("复盘")' in (ROOT / "apps/mobile-ios/Spark/ReviewView.swift").read_text(encoding="utf-8")
    assert '.navigationTitle("设置")' in (ROOT / "apps/mobile-ios/Spark/MeView.swift").read_text(encoding="utf-8")

"""Mac 的系统「分享」菜单扩展（apps/macos/ShareExtension）：配置、权限、打包步骤、能编译。"""
from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
SRC = os.path.join(ROOT, "apps", "macos", "ShareExtension")


def _plist(name):
    with open(os.path.join(SRC, name), "rb") as f:
        return plistlib.load(f)


def test_扩展配置_出现在分享菜单_只收网页链接和文字():
    info = _plist("Info.plist")
    ext = info["NSExtension"]
    assert ext["NSExtensionPointIdentifier"] == "com.apple.share-services"
    assert ext["NSExtensionPrincipalClass"] == "SparkShareViewController"
    rule = ext["NSExtensionAttributes"]["NSExtensionActivationRule"]
    assert rule["NSExtensionActivationSupportsWebURLWithMaxCount"] == 1 and rule["NSExtensionActivationSupportsText"] is True
    assert info["CFBundleIdentifier"] == "local.minxu.spark.share"      # 必须以主 App 的 local.minxu.spark 开头
    assert info["CFBundlePackageType"] == "XPC!" and info["CFBundleDisplayName"] == "Spark"
    # 只放行连本机的 http，不放开任意网络
    assert info["NSAppTransportSecurity"] == {"NSAllowsLocalNetworking": True}


def test_扩展权限_沙盒加出站网络_仅此两项():
    assert _plist("SparkShare.entitlements") == {
        "com.apple.security.app-sandbox": True, "com.apple.security.network.client": True}


def test_扩展只连本机服务_用主App同一个剪藏接口():
    code = open(os.path.join(SRC, "ShareViewController.swift"), encoding="utf-8").read()
    assert 'URL(string: "http://127.0.0.1:8760/")' in code
    assert "read/api/clips" in code and "read/api/papers" in code
    assert not re.search(r"https://", code.replace("https://example", ""))   # 不写死别的外网地址
    server = open(os.path.join(ROOT, "apps", "read", "server.py"), encoding="utf-8").read()
    assert '@app.route("/api/clips", methods=["POST"])' in server and '@app.route("/api/papers", methods=["POST"])' in server


def test_打包脚本_先签扩展再签整个App():
    sh = open(os.path.join(ROOT, "tools", "make_app.sh"), encoding="utf-8").read()
    assert "Contents/PlugIns/SparkShare.appex" in sh and "-application-extension" in sh and "_NSExtensionMain" in sh
    for sign in ('--sign "$SIGN_ID" --entitlements', '--sign - --entitlements'):
        assert sign in sh
    # 扩展的签名行必须在整个 App 的签名行前面（外层签名要盖住里层）
    assert sh.index('--sign "$SIGN_ID" --entitlements') < sh.index('--sign "$SIGN_ID" "$BUILD"')
    assert sh.index('--sign - --entitlements') < sh.index('--sign - "$BUILD"')


@pytest.mark.skipif(not shutil.which("swiftc"), reason="没有 swiftc")
def test_扩展源码能编译(tmp_path):
    out = tmp_path / "SparkShare"
    res = subprocess.run(
        ["swiftc", "-application-extension", "-parse-as-library", "-module-name", "SparkShare",
         "-target", "arm64-apple-macos14.0", "-o", str(out), os.path.join(SRC, "ShareViewController.swift"),
         "-Xlinker", "-e", "-Xlinker", "_NSExtensionMain"], capture_output=True, text=True, timeout=240)
    assert res.returncode == 0, res.stderr[-800:]
    assert out.exists()

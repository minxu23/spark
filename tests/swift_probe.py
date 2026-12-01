"""对照测试的公用辅助：把手机端 Swift 里的纯函数摘出来、编成小程序、喂 JSON 跑一遍（决定 9）。

用法：
  src = swift_src("Spark/FeedRunner.swift")            # 读 apps/mobile-ios 下的源文件
  decl(src, "static func sanitize(")                  # 摘一个声明（花括号配对）
  triple(src, "static let lengthInstruction")         # 摘一个 \"\"\" 多行字符串常量
  probe = build("name", [共享源文件...], main_swift)  # 编译（同内容只编一次）
  out = probe.run({"cases": ...})                     # stdin 给 JSON，stdout 读 JSON

没有 swiftc 时调用 need_swiftc() 跳过。编译产物放在系统临时目录，不碰笔记库和 ~/.spark。
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
IOS = os.path.join(ROOT, "apps", "mobile-ios")
_CACHE = os.path.join(tempfile.gettempdir(), "spark_swift_probe_cache")

needs_swiftc = pytest.mark.skipif(not shutil.which("swiftc"), reason="没有 swiftc")


def ios_path(rel: str) -> str:
    return os.path.join(IOS, rel)


def swift_src(rel: str) -> str:
    with open(ios_path(rel), encoding="utf-8") as f:
        return f.read()


def decl(src: str, start: str) -> str:
    """从 start 开始取一个 Swift 声明（按花括号配对）。"""
    i = src.index(start)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        depth += {"{": 1, "}": -1}.get(src[k], 0)
        if depth == 0:
            return src[i:k + 1]
    raise ValueError(start)


def triple(src: str, start: str) -> str:
    """从 start 开始取到第二个 \"\"\"（多行字符串常量）。"""
    i = src.index(start)
    a = src.index('"""', i)
    b = src.index('"""', a + 3)
    return src[i:b + 3]


class Probe:
    def __init__(self, exe: str):
        self.exe = exe

    def run(self, payload, tz: str = "Asia/Shanghai"):
        r = subprocess.run([self.exe], input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True,
                           timeout=120, env={**os.environ, "TZ": tz})
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)


def build(name: str, sources: list, main: str) -> Probe:
    """sources：apps/mobile-ios 下的相对路径。同样的源和 main 只编一次，放在系统临时目录里。"""
    texts = []
    for s in sources:
        with open(ios_path(s), "rb") as f:
            texts.append(f.read())
    h = hashlib.sha1(b"\0".join(texts) + main.encode("utf-8") + name.encode()).hexdigest()[:16]
    os.makedirs(_CACHE, exist_ok=True)
    exe = os.path.join(_CACHE, f"{name}-{h}")
    if not os.path.exists(exe):
        work = tempfile.mkdtemp(prefix="probe_", dir=_CACHE)
        mp = os.path.join(work, "main.swift")
        with open(mp, "w", encoding="utf-8") as f:
            f.write(main)
        tmp_exe = os.path.join(work, "probe")
        r = subprocess.run(["swiftc", "-O", "-o", tmp_exe, *[ios_path(s) for s in sources], mp], capture_output=True,
                           text=True, timeout=600)
        assert r.returncode == 0, r.stderr
        os.replace(tmp_exe, exe)
        shutil.rmtree(work, ignore_errors=True)
    return Probe(exe)

"""core/ 不 import apps/（docs/电脑端演进方案.md 决定 6，C6 第 4 小批）。

- core/ 下所有模块（含 core/services/）逐个读源码：import 语句（含函数内延迟导入、相对导入）、
  importlib.import_module / __import__、以 "apps." 开头的字符串，都不许指向 apps/；
- sanitize_filename 搬进 core/filenames.py：pipeline 转出的是同一个对象，规则跟改前一字不差，
  订阅的默认文件夹（core/subscriptions_store.default_folder）照旧。
"""

import ast
import os
import pathlib
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = pathlib.Path(__file__).resolve().parent.parent
CORE = ROOT / "core"


def _is_apps(name: str) -> bool:
    return name == "apps" or name.startswith("apps.")


def _module_name(path: pathlib.Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve(node: ast.ImportFrom, module: str, is_package: bool) -> str:
    """相对导入 → 绝对模块名。"""
    if not node.level:
        return node.module or ""
    base = module.split(".") if is_package else module.split(".")[:-1]
    base = base[:len(base) - (node.level - 1)] if node.level > 1 else base
    return ".".join(base + ([node.module] if node.module else []))


def apps_imports(path: pathlib.Path) -> list[str]:
    """这个文件里指向 apps/ 的导入：返回 ["行号: 写法", ...]。"""
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    module = _module_name(path)
    is_package = path.name == "__init__.py"
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"{node.lineno}: import {a.name}" for a in node.names if _is_apps(a.name)]
        elif isinstance(node, ast.ImportFrom):
            target = _resolve(node, module, is_package)
            if _is_apps(target) or (target == "" and any(_is_apps(a.name) for a in node.names)):
                found.append(f"{node.lineno}: from {'.' * node.level}{node.module or ''} import ...")
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""
            if name in ("import_module", "__import__") and node.args:
                arg = node.args[0]
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    found.append(f"{node.lineno}: {name}(<不是字面量>)")
                elif _is_apps(arg.value):
                    found.append(f"{node.lineno}: {name}({arg.value!r})")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and re.match(r"apps\.[A-Za-z_]", node.value):
            found.append(f"{node.lineno}: 字符串 {node.value[:60]!r}")
    return found


def _core_files():
    return sorted(p for p in CORE.rglob("*.py") if "__pycache__" not in p.parts)


def test_core下所有模块都不导入apps():
    files = _core_files()
    assert len(files) > 40 and CORE / "services" / "review_run.py" in files
    bad = {str(p.relative_to(ROOT)): hits for p in files if (hits := apps_imports(p))}
    assert bad == {}, bad


@pytest.mark.parametrize("snippet, hit", [
    ("def f():\n    from apps.summit2md import tracking\n", True),
    ("def f():\n    import apps.summit2md.pipeline as p\n", True),
    ("import importlib\nm = importlib.import_module('apps.review.server')\n", True),
    ("from importlib import import_module\nm = import_module('apps')\n", True),
    ("m = __import__('apps.summit2md')\n", True),
    ("import sys\nm = sys.modules['apps.summit2md.tracking']\n", True),
    ("import importlib\nname = 'x'\nm = importlib.import_module(name)\n", True),   # 拼出来的名字也算
    ("from ... import apps\n", True),   # core/services/x.py 往上三层就是仓库根
    ("from .. import jobs\n", False),
    ("from core import jobs\n", False),
    ('"""见 apps/summit2md/server.py"""\n', False),   # 说明文字里的路径不算
    ("x = 'apps/summit2md/subscriptions.json'\n", False),
])
def test_检查本身_认得各种写法(tmp_path, monkeypatch, snippet, hit):
    pkg = tmp_path / "core" / "services"
    pkg.mkdir(parents=True)
    f = pkg / "x.py"
    f.write_text(snippet, encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    assert bool(apps_imports(f)) is hit, apps_imports(f)


# ---------------------------------------------------------------- sanitize_filename 搬进 core

def _old_sanitize_filename(name: str, maxlen: int = 120) -> str:
    """0fb0814 的 apps/summit2md/pipeline.sanitize_filename 原样抄来。"""
    name = (name or "untitled").strip()
    name = re.sub(r'[\\/:*?"<>|]', " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = name.lstrip(". ")
    if not name:
        name = "untitled"
    return name[:maxlen].rstrip()


NAMES = ["", None, "   ", ".", "..", "../etc/passwd", ". .hidden", "a/b\\c:d*e?f\"g<h>i|j", "多个   空格\t\n换行",
         "第一期：芯片", "AI Insider", "  前后空格  ", "x" * 200, "y" * 119 + " z", "名" * 79 + " 尾巴", "...点开头",
         "End.", "a\u3000全角空格", "emoji 🎙️ 节目", "C:\\Users\\x", "tab\tsep"]


def test_sanitize_filename_pipeline转出同一个对象():
    from apps.summit2md import pipeline
    from core import filenames
    assert pipeline.sanitize_filename is filenames.sanitize_filename


@pytest.mark.parametrize("maxlen", [120, 80, 1])
def test_sanitize_filename_规则同改前(maxlen):
    from core.filenames import sanitize_filename
    for name in NAMES:
        assert sanitize_filename(name, maxlen) == _old_sanitize_filename(name, maxlen), (name, maxlen)


def test_sanitize_filename_写死的几个():
    from core.filenames import sanitize_filename
    assert sanitize_filename("../etc/passwd") == "etc passwd"
    assert sanitize_filename('a/b\\c:d*e?f"g<h>i|j') == "a b c d e f g h i j"
    assert sanitize_filename("..") == "untitled"
    assert sanitize_filename(None) == "untitled"
    assert sanitize_filename("y" * 119 + " z") == "y" * 119
    assert sanitize_filename("第一期：芯片", 80) == "第一期：芯片"
    assert sanitize_filename("x" * 200) == "x" * 120


def test_default_folder_照旧(tmp_path):
    from core import subscriptions_store as store
    out = str(tmp_path)
    assert store.default_folder(out, "../坏/名字", "podcast") == os.path.join(out, "坏 名字")
    assert store.default_folder(out, "AI: Insider", "track") == os.path.join(out, store.TRACK_DIRNAME, "AI Insider")
    assert store.default_folder(out, "") == os.path.join(out, store.TRACK_DIRNAME, "untitled")

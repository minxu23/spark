"""云端目录 cloud/ 的导入方向（docs/云端第1步方案.md 2.1 节）。

- core、server、apps 不导入 cloud；
- cloud 里只有 processing/seam.py 能导入 apps（而且不碰各个 server.py）；
- cloud/api/ 不导入 cloud/processing/ 和 cloud/worker/；
- cloud 不导入 server、个人版的设备和同步模块。

检查的写法跟 tests/test_core_boundary.py 一样：逐个读源码，认 import 语句（含函数内、相对导入）、
importlib.import_module / __import__、以目标包名开头的字符串；说明文字里的路径不算。
"""

import ast
import importlib.util
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CLOUD = ROOT / "cloud"
SEAM = CLOUD / "processing" / "seam.py"
SUBDIRS = ("db", "accounts", "api", "public", "processing", "worker", "admin", "deploy")


def _under(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def _module_name(path: pathlib.Path, root: pathlib.Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve(node: ast.ImportFrom, module: str, is_package: bool) -> str:
    if not node.level:
        return node.module or ""
    base = module.split(".") if is_package else module.split(".")[:-1]
    base = base[:len(base) - (node.level - 1)] if node.level > 1 else base
    return ".".join(base + ([node.module] if node.module else []))


def imported_names(path: pathlib.Path, root: pathlib.Path = ROOT) -> list[tuple[int, str]]:
    """这个文件导入的全部模块名（绝对名）：[(行号, 名字)]。from a import b 记 a 和 a.b。
    拼出来的 import_module 名字记成 "<动态>"。普通字符串不算（"cloud.google.com" 这类网址会误报）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module = _module_name(path, root)
    is_package = path.name == "__init__.py"
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [(node.lineno, a.name) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            target = _resolve(node, module, is_package)
            if target:
                out.append((node.lineno, target))
            out += [(node.lineno, f"{target}.{a.name}" if target else a.name) for a in node.names]
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else fn.id if isinstance(fn, ast.Name) else ""
            if name in ("import_module", "__import__") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    out.append((node.lineno, arg.value))
                else:
                    out.append((node.lineno, "<动态>"))
    return out


def hits(path: pathlib.Path, prefixes, root: pathlib.Path = ROOT, dynamic: bool = True) -> list[str]:
    """导入里落在 prefixes 下的，返回 ["行号: 名字"]。dynamic 为真时，拼出来的名字也算命中（查不清去向）。"""
    prefixes = (prefixes,) if isinstance(prefixes, str) else tuple(prefixes)
    found = []
    for line, name in imported_names(path, root):
        if (dynamic and name == "<动态>") or any(_under(name, p) for p in prefixes):
            found.append(f"{line}: {name}")
    return found


def _py(directory: pathlib.Path):
    return sorted(p for p in directory.rglob("*.py") if "__pycache__" not in p.parts)


def _rel(p: pathlib.Path) -> str:
    return str(p.relative_to(ROOT))


# ---------------------------------------------------------------- 骨架在

def test_骨架_子目录和入口都在():
    for sub in SUBDIRS:
        assert (CLOUD / sub / "__init__.py").is_file(), sub
    for name in ("__init__.py", "config.py", "__main__.py"):
        assert (CLOUD / name).is_file(), name


def test_cloud是仓库里的包_不跟别的包重名():
    spec = importlib.util.find_spec("cloud")
    assert spec is not None and pathlib.Path(spec.origin).resolve() == (CLOUD / "__init__.py").resolve()


# ---------------------------------------------------------------- 别人不导入 cloud

def _others():
    files = []
    for d in ("core", "server", "apps"):
        files += _py(ROOT / d)
    files.append(ROOT / "spark.py")
    return files


def test_core_server_apps都不导入cloud():
    files = _others()
    assert len(files) > 100
    assert any(p.parts[-2:] == ("core", "paths.py") for p in files)
    assert any(p.parts[-2:] == ("server", "server.py") for p in files)
    bad = {_rel(p): h for p in files if (h := hits(p, "cloud", ROOT, dynamic=False))}
    assert bad == {}, bad


# ---------------------------------------------------------------- cloud 往外导入

def test_cloud里只有seam能导入apps():
    files = _py(CLOUD)
    assert SEAM.parent.is_dir() and len(files) >= 10
    bad = {_rel(p): h for p in files if p != SEAM and (h := hits(p, "apps"))}
    assert bad == {}, bad


def test_seam不导入各个server_py():
    # 方案 2.1：cloud ✕ apps 里的各个 server.py。seam.py 现在可以不存在或为空。
    if not SEAM.is_file():
        pytest.skip("seam.py 还没建（第 6 批）")
    bad = [h for h in hits(SEAM, "apps") if re.search(r"\.server(\.|$)", h.split(": ", 1)[1])]
    assert bad == [], bad


def test_cloud不导入个人版的服务端和设备同步模块():
    forbidden = ("server", "core.cable_sync", "core.github_sync", "core.remote_tasks",
                 "core.api_v1.device", "core.api_v1.credentials")
    bad = {_rel(p): h for p in _py(CLOUD) if (h := hits(p, forbidden))}
    assert bad == {}, bad


def test_api不导入processing和worker():
    api = CLOUD / "api"
    files = _py(api)
    assert files, "cloud/api/ 里至少有 __init__.py"
    bad = {_rel(p): h for p in files if (h := hits(p, ("cloud.processing", "cloud.worker")))}
    assert bad == {}, bad


# ---------------------------------------------------------------- 管理后台（云端第 2 步方案 4.2 节）

def test_api不导入console():
    # 对外的接口进程里完全没有管理后台的代码
    files = _py(CLOUD / "api")
    assert files
    bad = {_rel(p): h for p in files if (h := hits(p, "cloud.console"))}
    assert bad == {}, bad


def test_console不导入processing和worker():
    # 第 6 批定：不留 jobs.py 的例外。第 7 批要看任务时，把只读查询挪到 cloud/db 旁边的存取模块里
    console = CLOUD / "console"
    files = _py(console)
    assert (console / "app.py") in files and (console / "guard.py") in files and (console / "auth.py") in files
    bad = {_rel(p): h for p in files if (h := hits(p, ("cloud.processing", "cloud.worker")))}
    assert bad == {}, bad


# ---------------------------------------------------------------- 检查本身

def _write(root: pathlib.Path, rel: str, text: str) -> pathlib.Path:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")
    return f


@pytest.mark.parametrize("rel, snippet, prefixes, hit", [
    ("core/x.py", "def f():\n    from cloud import config\n", "cloud", True),
    ("core/x.py", "import cloud.api.app\n", "cloud", True),
    ("core/x.py", "import importlib\nimportlib.import_module('cloud.api')\n", "cloud", True),
    ("core/x.py", "import importlib\nn = 'a'\nimportlib.import_module(n)\n", "cloud", True),
    ("core/x.py", "m = __import__('cloud')\n", "cloud", True),
    ("core/x.py", "from . import cloud\n", "cloud", False),             # core.cloud 不是 cloud
    ("core/services/x.py", "from ... import cloud\n", "cloud", True),    # 往上三层是仓库根
    ("core/x.py", "from core import jobs\n", "cloud", False),
    ("core/x.py", '"""见 cloud/config.py"""\nx = "cloud/db"\n', "cloud", False),   # 说明文字不算
    ("cloud/api/x.py", "from cloud.processing import seam\n", ("cloud.processing", "cloud.worker"), True),
    ("cloud/api/x.py", "from .. import worker\n", ("cloud.processing", "cloud.worker"), True),
    ("cloud/api/x.py", "from ..processing import seam\n", ("cloud.processing", "cloud.worker"), True),
    ("cloud/api/x.py", "from .. import config\n", ("cloud.processing", "cloud.worker"), False),
    ("cloud/db/x.py", "from apps.summit import tracking\n", "apps", True),
    ("cloud/db/x.py", "from core import paths\n", "apps", False),
])
def test_检查本身_认得各种写法(tmp_path, rel, snippet, prefixes, hit):
    f = _write(tmp_path, rel, snippet)
    assert bool(hits(f, prefixes, tmp_path)) is hit, hits(f, prefixes, tmp_path)

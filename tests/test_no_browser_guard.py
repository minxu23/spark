"""测试进程里不能打开浏览器（根目录 conftest.py 的两道保险）。

第 1 道：webbrowser 的 open、open_new、open_new_tab 和 get() 返回对象的 open 一律抛错。
第 2 道：环境变量 SPARK_NO_BROWSER 在整个测试会话里非空，子进程继承它，server.config 读到就不开浏览器。
"""

import os
import webbrowser

import pytest

from server import config as server_config


@pytest.mark.parametrize("name", ["open", "open_new", "open_new_tab"])
def test_webbrowser_打开函数一律抛错(name):
    with pytest.raises(RuntimeError, match="测试不能打开浏览器"):
        getattr(webbrowser, name)("http://127.0.0.1:8760")


@pytest.mark.parametrize("name", ["open", "open_new", "open_new_tab"])
def test_webbrowser_get_返回的浏览器对象也抛错(name):
    controller = webbrowser.get()
    with pytest.raises(RuntimeError, match="测试不能打开浏览器"):
        getattr(controller, name)("http://127.0.0.1:8760")


def test_环境变量_SPARK_NO_BROWSER_已设():
    assert os.environ.get("SPARK_NO_BROWSER")


def test_默认配置_不开浏览器():
    assert server_config.load([], os.environ).open_browser is False

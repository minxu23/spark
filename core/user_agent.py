"""对外请求的 User-Agent：全仓库只在这里定（2026-12-03 用户定的规则）。

- 默认一律 SPARK_UA（"Spark/1.0"）：只写程序名和版本，不带用户名、仓库地址这类身份信息。
- 例外：网址的主机正好是 mp.weixin.qq.com（微信公众号文章页）时用 BROWSER_UA。
  公众号文章页对 Spark/1.0 回的是验证页（约 18KB），对桌面浏览器 UA 才给全文（12-03 试验）。
- 第二个例外（用户 2026-12-03 确认）：小红书笔记页用 IPHONE_UA。小红书给电脑浏览器的是登录页，手机剪藏
  （Shared/Clipper.swift 的 userAgent）也用这一串。是不是小红书页由 core/clips.is_xhs_page 判断，
  调用方显式传给 sources.http_get，不走 user_agent_for。

只认精确的主机名：mp.weixin.qq.com.evil.com、evil.com/mp.weixin.qq.com、子域都不算。
主机名用 urlsplit().hostname 取，跟 core/sources 的 _check_fetchable、_pin 用的是同一套：不走代理时，
浏览器 UA 只会发给按这个主机名解析、钉住的地址。user@host、反斜杠、%2e 这类写法都骗不过去。
这个模块不导入别的项目模块，llm、转写、抓网页都能直接用。
"""
from __future__ import annotations

import urllib.parse

SPARK_UA = "Spark/1.0"
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0 Safari/537.36")
BROWSER_UA_HOSTS = frozenset({"mp.weixin.qq.com"})
# 同手机 Clipper.userAgent，两边改要一起改
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
             "Version/18.0 Mobile/15E148 Safari/604.1")


def _host(url: str) -> str:
    try:
        host = urllib.parse.urlsplit(url).hostname
    except (ValueError, TypeError, AttributeError):
        return ""
    host = (host or "").lower()
    return host[:-1] if host.endswith(".") else host   # 只去掉一个尾点（mp.weixin.qq.com. 是同一个主机）


def user_agent_for(url: str) -> str:
    """这个网址该带的 User-Agent。解析不了的网址按默认（Spark/1.0）。"""
    return BROWSER_UA if _host(url) in BROWSER_UA_HOSTS else SPARK_UA

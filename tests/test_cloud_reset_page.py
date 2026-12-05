"""找回密码网页（cloud/web/reset/）的静态检查。不联网、不开浏览器、不跑 JS：只读文件、看文本。

网页是三个静态文件，由 Caddy 直接发（Caddyfile 的 @reset_page，核对在 test_cloud_deploy_files.py）。
这里核对：没有内联脚本和样式、没有外链、fetch 只调两条接口、不用本地存储、
邮箱和验证码不进网址、每个状态码都有文案、跟接口的实际回应对得上。
"""

from __future__ import annotations

import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloud.accounts import passwords, resets  # noqa: E402

WEB = ROOT / "cloud" / "web" / "reset"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
JS = (WEB / "reset.js").read_text(encoding="utf-8")
CSS = (WEB / "reset.css").read_text(encoding="utf-8")


def _js_code() -> str:
    """去掉 // 注释和字符串以外的东西不好做；这里只去掉整行注释和行尾注释（JS 里没有 // 出现在字符串里）。"""
    out = []
    for line in JS.splitlines():
        out.append(re.sub(r"(^|\s)//.*$", "", line))
    return "\n".join(out)


def test_files_are_exactly_these_three():
    assert sorted(p.name for p in WEB.iterdir()) == ["index.html", "reset.css", "reset.js"]


def test_html_has_no_inline_script_style_or_event_attributes():
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", HTML, re.S | re.I):
        assert re.search(r'\bsrc="/account/reset/reset\.js"', m.group(1)), m.group(0)
        assert not m.group(2).strip(), "script 标签里不能有内联代码"
    assert not re.search(r"<style\b", HTML, re.I)
    assert not re.search(r"\sstyle\s*=", HTML, re.I)
    assert not re.search(r"\son[a-z]+\s*=", HTML, re.I)
    assert not re.search(r"javascript:", HTML + CSS, re.I)
    assert not re.search(r"<(iframe|object|embed|img|link\b(?![^>]*rel=\"stylesheet\"))", HTML, re.I)


def test_no_external_references_anywhere():
    for name, text in (("html", HTML), ("js", JS), ("css", CSS)):
        assert not re.search(r"https?://", text, re.I), name
        assert not re.search(r"(^|[^:])//[A-Za-z0-9.-]+\.[a-z]{2,}", text), name     # 协议相对地址
        assert "@import" not in text and "url(" not in CSS, name
    # 页面只引用同源的两个文件
    refs = re.findall(r'(?:src|href|action)="([^"]*)"', HTML)
    assert sorted(refs) == ["/account/reset/reset.css", "/account/reset/reset.js"]
    assert "<form" in HTML and not re.search(r"<form[^>]*\saction=", HTML)      # 表单不提交，由脚本处理


def test_inputs_have_the_right_autofill_hints():
    assert re.search(r'id="reset-code"[^>]*inputmode="numeric"[^>]*autocomplete="one-time-code"', HTML)
    for name in ("reset-password", "reset-password2"):
        assert re.search(rf'id="{name}"[^>]*type="password"[^>]*autocomplete="new-password"', HTML), name
    assert len(re.findall(r'type="password"', HTML)) == 2
    assert 'name="viewport"' in HTML and "color-scheme" in HTML
    assert "prefers-color-scheme: dark" in CSS


def test_fetch_only_calls_the_two_endpoints_with_constant_urls():
    code = _js_code()
    assert len(re.findall(r"\bfetch\(", code)) == 1
    consts = dict(re.findall(r'var (\w+_URL) = "([^"]+)";', code))
    assert consts == {"FORGOT_URL": "/api/v1/auth/password/forgot", "RESET_URL": "/api/v1/auth/password/reset"}
    # fetch 的第一个参数是变量 url；调用 post 的地方只传这两个常量
    assert re.search(r"return fetch\(url,", code)
    calls = re.findall(r"submit\([^;]*?,\s*(\w+_URL)\s*,", code)
    assert sorted(calls) == ["FORGOT_URL", "RESET_URL"]
    # 网址里不拼邮箱、验证码、密码：整个脚本里没有拿字符串加变量拼网址的地方，没有查询串
    assert not re.search(r'_URL\s*\+|\+\s*\w*_URL|url\s*\+|\+\s*url\b', code)
    assert "?" not in "".join(consts.values())
    assert not re.search(r"location\.(search|hash|href|assign|replace)|history\.|URLSearchParams|document\.cookie", code)
    assert 'method: "POST"' in code and "JSON.stringify(body)" in code
    assert 'credentials: "omit"' in code
    # 邮箱、验证码、新密码只出现在请求体对象里
    assert re.search(r"\{ email: email \}", code)
    assert re.search(r"\{ email: email, code: code, new_password: pw \}", code)


def test_no_local_storage_cookies_or_other_persistence():
    code = _js_code()
    for word in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches.", "serviceWorker",
                 "eval(", "new Function", "innerHTML", "document.write", "postMessage", "XMLHttpRequest",
                 "sendBeacon", "WebSocket", "console."):
        assert word not in code, word


def test_every_status_has_its_text():
    code = _js_code()
    # 每条文案逐字对得上需求
    want = {
        "forgotSent": "如果这个邮箱有账号，验证码已经发出，15 分钟内有效",
        "resetDone": "密码已改好。所有设备上的登录都已失效，请用新密码重新登录",
        "codeInvalid": "验证码无效",
        "tooMany": "请求太多，请稍后再试",
        "unavailable": "现在不能自助找回密码，请联系管理员",
        "other": "出错了，请稍后再试",
        "mismatch": "两次输入的新密码不一样",
    }
    for key, text in want.items():
        assert re.search(rf'\b{key}: "{re.escape(text)}"', code), key
    # 状态码到文案的对应
    forgot = re.search(r"function forgotMessage\(.*?\n  \}\n", code, re.S).group(0)
    reset = re.search(r"function resetMessage\(.*?\n  \}\n", code, re.S).group(0)
    assert "status === 202" in forgot and "TEXT.forgotSent" in forgot
    assert re.search(r'status === 429\) \{ return \{ text: TEXT\.tooMany', forgot)
    assert re.search(r'status === 503 && code === "reset_unavailable"\) \{ return \{ text: TEXT\.unavailable', forgot)
    assert "TEXT.other" in forgot
    assert "status === 200" in reset and "TEXT.resetDone" in reset
    assert re.search(r'status === 400 && code === "code_invalid"\) \{ return \{ text: TEXT\.codeInvalid', reset)
    assert re.search(r'status === 429\) \{ return \{ text: TEXT\.tooMany', reset)
    assert re.search(r'status === 503 && code === "reset_unavailable"\) \{ return \{ text: TEXT\.unavailable', reset)
    assert "TEXT.other" in reset
    # 接口里真有这些 code
    api = (ROOT / "cloud" / "api" / "auth.py").read_text(encoding="utf-8")
    for api_code in ("code_invalid", "reset_unavailable", "bad_email", "weak_password"):
        assert f'"{api_code}"' in api, api_code
    assert "202" in api


def test_local_checks_before_any_request_and_min_length_matches_api():
    code = _js_code()
    assert f"var MIN_LENGTH = {passwords.MIN_LENGTH};" in code
    reset_handler = code.split('resetForm.addEventListener("submit"', 1)[1]
    i_mismatch = reset_handler.index("pw !== pw2")
    i_short = reset_handler.index('Array.from(pw.normalize("NFC")).length < MIN_LENGTH')
    i_submit = reset_handler.index("submit(")
    assert i_mismatch < i_submit and i_short < i_submit        # 本地不一致、太短：不发请求
    assert re.search(r"pw !== pw2\) \{ show\(resetStatus, TEXT\.mismatch, \"error\"\); return; \}", reset_handler)
    assert re.search(r"Array\.from\(pw\.normalize\(\"NFC\"\)\)\.length < MIN_LENGTH\) \{ show\(resetStatus, TEXT\.tooShort, \"error\"\); return; \}",
                     reset_handler)
    assert f"至少 {passwords.MIN_LENGTH} 个字符" in HTML
    assert "15 分钟" in HTML and resets.CODE_TTL_SECONDS == 15 * 60


def test_buttons_are_disabled_during_requests_and_restored():
    code = _js_code()
    body = re.search(r"function submit\(.*?\n  \}\n", code, re.S).group(0)
    assert body.index("button.disabled = true") < body.index("post(url, body)")
    assert body.count("button.disabled = false") == 2            # 正常结束、出了意外，都要恢复


@pytest.mark.parametrize("msg", ["发验证码", "重设密码"])
def test_buttons_have_the_asked_labels(msg):
    assert re.search(rf"<button[^>]*>{msg}</button>", HTML)


def test_password_length_counts_code_points_after_nfc_like_server():
    code = _js_code()
    assert "pw.length" not in code                                   # UTF-16 长度会把表情符号算成 2
    assert 'Array.from(pw.normalize("NFC")).length' in code


def test_weak_password_shows_server_message_else_fixed_text():
    code = _js_code()
    assert "error.message" in code and "r.message" in code
    assert re.search(r'code === "weak_password"\) \{\s*return \{ text: message \|\| TEXT\.weak', code)


def test_step_two_tells_user_to_use_latest_code():
    assert "请用最新一封邮件里的验证码。验证码不对的话，等几分钟看有没有新邮件。" in HTML

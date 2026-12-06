"""手机端密码框只收英文键盘的字符（apps/mobile-ios/Spark/PasswordInput.swift，跟 Mac 的 PasswordInput 同规则）。

swiftc 编 PasswordInput.swift（只用 Foundation）：accepts 只收 0x20...0x7E，空串总是可以；提示文案跟 Mac 一字不差。
静态检查：保险箱解锁框、云端登录/注册密码框都是 .asciiCapable + onChange 整段退回旧值 + 框下显示提示；
提示和退回代码从不把密码文字拼进字符串或写日志；Cloud 失败后清空密码框（邮箱不清）；新密码检查也只收 ASCII。
"""

import json
import re

from swift_probe import build, needs_swiftc, swift_src

REJECT = "密码只收英文键盘的字符（字母、数字、符号）。刚才那个字符没收进去，请切到英文输入（ABC）再输。"

MAIN = r'''
import Foundation
let data = FileHandle.standardInput.readDataToEndOfFile()
let cases = try! JSONSerialization.jsonObject(with: data) as! [String]
var out: [Any] = cases.map { PasswordInput.accepts($0) }
out.append(PasswordInput.rejectMessage)
// 模拟 onChange：输入 a、中（被退回）、退回触发的那次、b、删光
var g = PasswordGuard()
var text = "a"
var steps: [[Any]] = []
func typed(_ new: String) {
    let old = text
    text = new
    // 退回触发的那次 change 之后再记：提示必须还在（去掉 reverting 跳过时这里会变 false）
    if let t = g.change(old: old, new: new) { text = t; _ = g.change(old: new, new: t); steps.append([text, g.rejected]) }
    else { steps.append([text, g.rejected]) }
}
typed("ab"); typed("ab中"); typed("abc"); typed("")
out.append(steps)
print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
'''


@needs_swiftc
def test_accepts_boundaries():
    cases = [
        ("", True),                 # 空串（删除、提交后清空）
        (" ", True),                # 0x20
        ("~", True),                # 0x7E
        ("\x7f", False),            # DEL
        ("\x1f", False),
        ("a\tb", False),            # 制表符
        ("a\nb", False),            # 换行
        ("a\r\nb", False),
        ("pass中word", False),      # 中文
        ("ｐａｓｓ", False),         # 全角
        ("😀", False),              # emoji
        ("é", False),
        ("é", False),         # e + 组合重音
        ("Abc123!@#$%^&*()_+-=[]{}|;':\",./<>?`~ ", True),
    ]
    out = build("password_input", ["Spark/PasswordInput.swift"], MAIN).run([c for c, _ in cases])
    for (c, ok), got in zip(cases, out[:len(cases)]):
        assert got is ok, repr(c)
    assert out[-2] == REJECT
    # 拒收：合法输入 -> 非法被退回且提示 -> 退回触发的那次不清提示 -> 下一次合法输入后提示消失 -> 清空合法
    assert out[-1] == [["ab", False], ["ab", True], ["abc", False], ["", False]]


def test_wording_and_file_shape():
    src = swift_src("Spark/PasswordInput.swift")
    assert f'"{REJECT}"' in src
    assert "rejectsInput" not in src and "rejectedHint" not in src
    assert src.count("import ") == 1 and "import Foundation" in src
    assert "imeWarning" not in src
    assert "(0x20...0x7E).contains($0.value)" in src
    for bad in ("print(", "NSLog", "CrashLog", "Logger", "replacingOccurrences", "applyingTransform"):
        assert bad not in src


def _field(src, anchor, end):
    i = src.index(anchor)
    return src[i:src.index(end, i)]


def _sheet():
    cloud = swift_src("Spark/CloudViews.swift")
    return cloud[cloud.index("struct CloudAuthSheet"):cloud.index("// MARK: 书架的云端页签")]


def test_vault_field_rejects_and_reverts():
    vault = swift_src("Spark/VaultBoxView.swift")
    body = vault[vault.index('SecureField("保险箱密码"'):vault.index("private var waiting")]
    assert ".keyboardType(.asciiCapable)" in body
    assert ".textInputAutocapitalization(.never)" in body and ".autocorrectionDisabled()" in body
    m = re.search(r"\.onChange\(of: password\) \{ old, new in(.*?)\n\s*\}\n", body, re.S)
    assert m
    h = m.group(1)
    assert "pwGuard.change(old: old, new: new)" in h and "password = t" in h   # 整段退回旧值
    assert "submit(" not in h and "unlock(" not in h                          # 退回不触发提交
    assert "if pwGuard.rejected" in body and "Text(PasswordInput.rejectMessage)" in body
    assert vault.count("@State private var pwGuard = PasswordGuard()") == 1
    assert re.search(r"private func submit\(\) \{.*?password = \"\".*?\n    \}", vault, re.S)   # 提交即清空保持
    assert "imeWarning" not in vault


def test_cloud_fields_reject():
    sheet = _sheet()
    body = sheet[sheet.index("SecureField("):sheet.index("footer:")]
    assert ".keyboardType(.asciiCapable)" in body
    assert ".textInputAutocapitalization(.never)" in body and ".autocorrectionDisabled()" in body
    m = re.search(r"\.onChange\(of: password\) \{ old, new in(.*?)\n\s*\}\n", body, re.S)
    assert m
    h = m.group(1)
    assert "pwGuard.change(old: old, new: new)" in h and "password = t" in h
    assert "submit(" not in h and "login(" not in h and "register(" not in h   # 退回不触发提交
    assert "if pwGuard.rejected" in body and "Text(PasswordInput.rejectMessage)" in body
    assert sheet.count("@State private var pwGuard = PasswordGuard()") == 1
    assert "enum Mode" in sheet and "case login, register" in sheet            # 登录和注册共用


def test_no_ime_warning_left_in_phone_code():
    import glob, os
    from swift_probe import IOS
    for f in glob.glob(os.path.join(IOS, "**", "*.swift"), recursive=True):
        t = open(f, encoding="utf-8").read()
        assert "刚输入的内容里有" not in t and "imeWarning" not in t, f


def test_no_password_text_in_hints_or_logs():
    vault = swift_src("Spark/VaultBoxView.swift")
    cloud = swift_src("Spark/CloudViews.swift")
    for src in (vault, cloud, swift_src("Spark/PasswordInput.swift")):
        for line in src.splitlines():
            if "PasswordInput" in line or "pwGuard" in line or "Hint" in line or "hint" in line:
                assert not re.search(r'\\\(\s*(password|old|new|texts)', line), line
                assert not any(x in line for x in ("print(", "NSLog", "CrashLog", "Logger"))
    assert "PasswordHint" not in vault + cloud


def test_cloud_failure_clears_password_not_email():
    cloud = swift_src("Spark/CloudViews.swift")
    sheet = cloud[cloud.index("struct CloudAuthSheet"):cloud.index("// MARK: 书架的云端页签")]
    submit = sheet[sheet.index("private func submit()"):]
    catch_all = submit[submit.index("} catch {"):]
    assert "note = cloudMessage(error)" in catch_all and 'password = ""' in catch_all
    assert "email = " not in submit                      # 邮箱不清
    assert 'password = ""' in submit[:submit.index("} catch is CancellationError")]   # 成功后也清


def test_vault_box_core_unchanged():
    """底层先不改：VaultBox.swift 的新密码检查不引用 PasswordInput"""
    assert "PasswordInput" not in swift_src("Spark/VaultBox.swift")

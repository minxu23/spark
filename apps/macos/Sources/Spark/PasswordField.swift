import AppKit
import SwiftUI

/// 密码输入的规则（纯逻辑，供单元测试）。12-06 用户实测：中文输入法往 SwiftUI 的 SecureField 里混进了 1 个字符，
/// 保险箱怎么输都不对。通行做法是密码框只用英文键盘：系统自带的密码框会切到罗马字母输入、关掉输入法，
/// 这里再加一道硬拦截——不是英文键盘能打出的可见字符（ASCII 0x20–0x7E）一律不收。
enum PasswordInput {
    /// 这段要插入的文字能不能进密码框。空串（删除）总是可以
    static func accepts(_ s: String) -> Bool {
        s.unicodeScalars.allSatisfy { (0x20...0x7E).contains($0.value) }
    }

    static let rejectedHint = "密码只收英文键盘的字符（字母、数字、符号）。刚才那个字符没收进去，请切到英文输入（ABC）再输。"
}

/// 只收英文键盘字符的密码框（Mac）。获得焦点时只允许罗马字母输入源；插入、粘贴的内容里有别的字符，整段不收、响一声、给出提示。
struct AsciiSecureField: NSViewRepresentable {
    let placeholder: String
    @Binding var text: String
    /// 想让它获得焦点时设为 true（出现时、输错后）；拿到焦点后自动设回 false
    @Binding var focusRequest: Bool
    var onSubmit: () -> Void = {}
    var onReject: () -> Void = {}

    func makeNSView(context: Context) -> RomanSecureTextField {
        let f = RomanSecureTextField()
        f.placeholderString = placeholder
        f.bezelStyle = .roundedBezel
        f.isBezeled = true
        f.delegate = context.coordinator
        f.onReject = { context.coordinator.parent.onReject() }
        f.setContentHuggingPriority(.defaultLow, for: .horizontal)
        return f
    }

    func updateNSView(_ f: RomanSecureTextField, context: Context) {
        context.coordinator.parent = self
        f.onReject = { context.coordinator.parent.onReject() }
        if f.stringValue != text { f.stringValue = text }
        if focusRequest {
            DispatchQueue.main.async {
                if let w = f.window, w.makeFirstResponder(f) { focusRequest = false }
            }
        }
    }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    final class Coordinator: NSObject, NSTextFieldDelegate {
        var parent: AsciiSecureField
        init(_ p: AsciiSecureField) { parent = p }

        func controlTextDidChange(_ note: Notification) {
            guard let f = note.object as? NSTextField else { return }
            // 这次键入、粘贴或输入法提交带进了非英文字符：整段退回上一次的内容，不进绑定
            if PasswordInput.accepts(f.stringValue) {
                parent.text = f.stringValue
            } else {
                f.stringValue = parent.text
                NSSound.beep()
                parent.onReject()
            }
        }

        func control(_ control: NSControl, textView: NSTextView, doCommandBy sel: Selector) -> Bool {
            if sel == #selector(NSResponder.insertNewline(_:)) { parent.onSubmit(); return true }
            return false
        }
    }
}

/// 获得焦点时把输入源限制为罗马字母。拒收在 Coordinator.controlTextDidChange：框里一出现非英文字符就整段退回上一次的内容
final class RomanSecureTextField: NSSecureTextField {
    var onReject: () -> Void = {}

    override func becomeFirstResponder() -> Bool {
        let ok = super.becomeFirstResponder()
        if ok, let editor = currentEditor() as? NSTextView {
            editor.inputContext?.allowedInputSourceLocales = [NSAllRomanInputSourcesLocaleIdentifier]
        }
        return ok
    }
}

/// 密码框加拒收提示：拒收一次就在框下显示 PasswordInput.rejectedHint，之后正常输入一个字符就收起
struct PasswordBox: View {
    let placeholder: String
    @Binding var text: String
    var focusRequest: Binding<Bool> = .constant(false)
    var onSubmit: () -> Void = {}
    @State private var rejected = false

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            AsciiSecureField(placeholder: placeholder, text: $text, focusRequest: focusRequest,
                             onSubmit: onSubmit, onReject: { rejected = true })
            if rejected {
                Text(PasswordInput.rejectedHint)
                    .foregroundStyle(SparkTheme.statusWarn).font(.callout)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .onChange(of: text) { _, _ in rejected = false }
    }
}

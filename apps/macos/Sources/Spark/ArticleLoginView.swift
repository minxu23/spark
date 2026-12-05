import SwiftUI
import WebKit

/// 登录这个网站：用 App 自己的浏览器（默认的持久数据库，不是临时的）打开文章链接，用户在里面登录。
/// 登录好了点「登录好了，重新抓取」，AppModel.refetchBody 会带上这个网站的 Cookie 再抓一次。
struct ArticleLoginSheet: View {
    let site: AppModel.LoginSite
    @ObservedObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var pasted = ""
    @State private var command: LoginCommand?

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("登录 \(site.url.host ?? "这个网站")").font(.title3.weight(.semibold))
            Text("登录信息只留在这台 Mac 的 Spark 里，只在重新抓取这个网站的文章时带上。网站发邮件登录时，把邮件里的登录链接复制到下面打开。")
                .font(.callout).foregroundStyle(.secondary)
            LoginWebView(url: site.url, command: command)
                .frame(minWidth: 820, minHeight: 480)
                .clipShape(RoundedRectangle(cornerRadius: 6))
                .overlay(RoundedRectangle(cornerRadius: 6).stroke(.quaternary))
            HStack {
                TextField("粘贴邮件里的登录链接", text: $pasted).textFieldStyle(.roundedBorder).onSubmit(openPasted)
                Button("打开", action: openPasted).disabled(ArticleLogin.pastedURL(pasted) == nil)
            }
            HStack {
                Spacer()
                Button("取消") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("登录好了，重新抓取") {
                    dismiss()
                    model.refetchBody(site.item)
                }
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
    }

    private func openPasted() {
        guard let u = ArticleLogin.pastedURL(pasted) else { return }
        command = LoginCommand(url: u)
        pasted = ""
    }
}

/// 让登录窗口加载一个新链接（每次新建，用 id 区分）
struct LoginCommand: Equatable {
    let id = UUID()
    let url: URL
}

private struct LoginWebView: NSViewRepresentable {
    let url: URL
    let command: LoginCommand?

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()   // 持久的：登录状态留着，下次重新抓取还能用
        let web = WKWebView(frame: .zero, configuration: config)
        web.uiDelegate = context.coordinator
        web.load(URLRequest(url: url))
        return web
    }

    func updateNSView(_ web: WKWebView, context: Context) {
        if let c = command, c.id != context.coordinator.lastCommand {
            context.coordinator.lastCommand = c.id
            web.load(URLRequest(url: c.url))
        }
    }

    final class Coordinator: NSObject, WKUIDelegate {
        var lastCommand: UUID?
        /// window.open、target=_blank：不另开窗口，在这个窗口里打开（登录跳转常用）
        func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                     for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
            if let u = navigationAction.request.url, ["http", "https"].contains(u.scheme?.lowercased() ?? "") {
                webView.load(URLRequest(url: u))
            }
            return nil
        }
    }
}

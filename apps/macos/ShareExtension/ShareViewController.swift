import AppKit
import SwiftUI
import UniformTypeIdentifiers

/// 系统「分享」菜单里的 Spark：在 Safari、微信、播客等里点「分享 → Spark」，把链接交给本机的 Spark 服务。
/// 和主 App 里「添加剪藏」用同一个接口（POST /read/api/clips），所以 Spark.app 要开着（打开它就会起服务）。
/// 扩展在沙盒里跑，只用了「出站网络」一项权限，连的是 127.0.0.1。
@objc(SparkShareViewController)
final class SparkShareViewController: NSViewController {
    private let model = ShareModel()

    override func loadView() {
        model.close = { [weak self] in self?.extensionContext?.completeRequest(returningItems: nil) }
        model.cancel = { [weak self] in
            self?.extensionContext?.cancelRequest(withError: NSError(domain: NSCocoaErrorDomain, code: NSUserCancelledError))
        }
        let host = NSHostingView(rootView: ShareView(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 420, height: 260)
        view = host
        preferredContentSize = host.frame.size
        Task { await model.load(from: extensionContext?.inputItems as? [NSExtensionItem] ?? []) }
    }
}

@MainActor
final class ShareModel: ObservableObject {
    enum Phase: Equatable { case loading, ready, sending(String), sent(String), failed(String) }

    @Published var phase = Phase.loading
    @Published var url = ""
    @Published var note = ""
    var close: () -> Void = {}
    var cancel: () -> Void = {}

    private let base = URL(string: "http://127.0.0.1:8760/")!

    /// 分享进来的可能是链接，也可能是一段带链接的文字（微信、小红书常见）：取第一个网址。
    func load(from items: [NSExtensionItem]) async {
        for provider in items.flatMap({ $0.attachments ?? [] }) {
            if provider.hasItemConformingToTypeIdentifier(UTType.url.identifier),
               let value = try? await provider.loadItem(forTypeIdentifier: UTType.url.identifier),
               let found = Self.firstURL(in: (value as? URL)?.absoluteString ?? (value as? String) ?? "") {
                url = found; phase = .ready; return
            }
        }
        for provider in items.flatMap({ $0.attachments ?? [] }) {
            if provider.hasItemConformingToTypeIdentifier(UTType.plainText.identifier),
               let value = try? await provider.loadItem(forTypeIdentifier: UTType.plainText.identifier),
               let found = Self.firstURL(in: (value as? String) ?? "") {
                url = found; phase = .ready; return
            }
        }
        phase = .failed("没有找到链接。Spark 只能存网页链接和 arXiv、PDF 链接。")
    }

    static func firstURL(in text: String) -> String? {
        let detector = try? NSDataDetector(types: NSTextCheckingResult.CheckingType.link.rawValue)
        let range = NSRange(text.startIndex..., in: text)
        for m in detector?.matches(in: text, range: range) ?? [] {
            if let u = m.url, let scheme = u.scheme?.lowercased(), scheme == "http" || scheme == "https" { return u.absoluteString }
        }
        return nil
    }

    /// arXiv 链接和 .pdf 链接存成论文，其余存成剪藏——和主 App 一致。
    private var isPaper: Bool {
        guard let u = URL(string: url) else { return false }
        return (u.host ?? "").hasSuffix("arxiv.org") || u.path.lowercased().hasSuffix(".pdf")
    }

    func save(later: Bool) async {
        guard case .ready = phase else { return }
        phase = .sending("正在交给 Spark")
        do {
            let job: Job
            if isPaper { job = try await post(["url": url], to: "read/api/papers") }
            else { job = try await post(["url": url, "title": "", "note": note, "later": later], to: "read/api/clips") }
            try await poll(job.id)
        } catch let e as URLError where [.cannotConnectToHost, .networkConnectionLost, .timedOut, .cannotFindHost].contains(e.code) {
            phase = .failed("连不上 Spark。先打开 Spark.app，再分享一次。")
        } catch {
            phase = .failed(error.localizedDescription)
        }
    }

    private struct Job: Decodable {
        var id: String
        var done: Bool?
        var error: String?
        var phase: String?
        var title: String?
        var warning: String?
    }

    private func post(_ payload: [String: Any], to path: String) async throws -> Job {
        var req = URLRequest(url: URL(string: path, relativeTo: base)!, timeoutInterval: 15)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try JSONSerialization.data(withJSONObject: payload)
        return try await send(req)
    }

    private func send(_ req: URLRequest) async throws -> Job {
        let (data, resp) = try await URLSession.shared.data(for: req)
        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
        if !(200..<300).contains(code) {
            let message = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["error"] as? String
            throw NSError(domain: "Spark", code: code, userInfo: [NSLocalizedDescriptionKey: message ?? "Spark 没接受这个链接（\(code)）"])
        }
        return try JSONDecoder().decode(Job.self, from: data)
    }

    private func poll(_ id: String) async throws {
        let deadline = Date().addingTimeInterval(120)
        while Date() < deadline {
            let job = try await send(URLRequest(url: URL(string: "read/api/clips/" + id, relativeTo: base)!, timeoutInterval: 15))
            if job.done == true {
                if let message = job.error, !message.isEmpty { throw NSError(domain: "Spark", code: 0, userInfo: [NSLocalizedDescriptionKey: message]) }
                phase = .sent(job.title ?? "已存到剪藏")
                try? await Task.sleep(for: .seconds(1.2))
                close()
                return
            }
            phase = .sending(job.phase ?? "正在保存")
            try await Task.sleep(for: .seconds(1))
        }
        // 超过两分钟还没存完：任务在 Spark 里继续跑，这里不再等。
        phase = .sent("已交给 Spark，在后台继续保存")
        try? await Task.sleep(for: .seconds(1.2))
        close()
    }
}

struct ShareView: View {
    @ObservedObject var model: ShareModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("存到 Spark").font(.headline)
            switch model.phase {
            case .loading:
                ProgressView().controlSize(.small)
            case .ready:
                Text(model.url).font(.callout).foregroundStyle(.secondary).lineLimit(2).truncationMode(.middle)
                TextField("备注（可选）", text: $model.note, axis: .vertical).lineLimit(2...4).textFieldStyle(.roundedBorder)
                Spacer(minLength: 0)
                HStack {
                    Button("取消") { model.cancel() }.keyboardShortcut(.cancelAction)
                    Spacer()
                    Button("稍后再读") { Task { await model.save(later: true) } }
                    Button("存剪藏") { Task { await model.save(later: false) } }.keyboardShortcut(.defaultAction)
                }
            case .sending(let text):
                HStack(spacing: 8) { ProgressView().controlSize(.small); Text(text) }
                Spacer(minLength: 0)
            case .sent(let text):
                Label(text, systemImage: "checkmark.circle.fill").foregroundStyle(.green)
                Spacer(minLength: 0)
            case .failed(let text):
                Label(text, systemImage: "exclamationmark.triangle.fill").foregroundStyle(.orange)
                Spacer(minLength: 0)
                HStack { Spacer(); Button("好") { model.cancel() }.keyboardShortcut(.defaultAction) }
            }
        }
        .padding(16)
        .frame(width: 420, height: 260)
    }
}

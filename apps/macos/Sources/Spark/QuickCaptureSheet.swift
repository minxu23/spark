import AppKit
import SwiftUI

/// 统一快速收录弹窗（⌘N，设计文档 4.5）：
/// 合并原有的剪藏与论文弹窗，复用 ClipLink.firstURL 与 Paper.isPaperLink 自动识别类型。
struct QuickCaptureSheet: View {
    @ObservedObject var clipComposer: ClipComposer
    @ObservedObject var paperComposer: PaperComposer
    @ObservedObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var invalidHint = ""

    private var isBusy: Bool { clipComposer.busy || paperComposer.busy }
    private var savedPath: String {
        !paperComposer.savedPath.isEmpty ? paperComposer.savedPath : clipComposer.savedPath
    }
    private var savedTitle: String {
        !paperComposer.savedPath.isEmpty ? paperComposer.title : clipComposer.title
    }
    private var savedWarning: String {
        !paperComposer.savedPath.isEmpty ? paperComposer.warning : clipComposer.warning
    }
    private var activeError: String {
        if !paperComposer.error.isEmpty { return paperComposer.error }
        if !clipComposer.error.isEmpty { return clipComposer.error }
        return invalidHint
    }

    private var trimmedURL: String {
        clipComposer.url.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private var detectedURL: URL? {
        ClipComposer.webURL(clipComposer.url)
    }

    private var isPaperTarget: Bool {
        guard let u = detectedURL else { return false }
        return Paper.isPaperLink(u.absoluteString)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("添加到笔记库")
                .font(.system(size: 18, weight: .semibold))
                .foregroundStyle(SparkTheme.inkPrimary)

            if !savedPath.isEmpty {
                completedView
            } else {
                captureForm
            }
        }
        .padding(24)
        .frame(width: 540)
        .interactiveDismissDisabled(isBusy)
        .onAppear {
            clipComposer.prefill()
        }
        .onChange(of: clipComposer.url) {
            invalidHint = ""
            paperComposer.error = ""
            clipComposer.error = ""
        }
    }

    private var completedView: some View {
        VStack(alignment: .leading, spacing: 14) {
            let isPaper = savedPath.hasPrefix("Spark/论文/")
            Label(isPaper ? "已存为论文" : "已存入剪藏", systemImage: "checkmark.circle.fill")
                .foregroundStyle(SparkTheme.statusOk)
                .font(.system(size: 14, weight: .medium))
            Text(savedTitle)
                .font(.headline)
            if !savedWarning.isEmpty {
                Text(savedWarning)
                    .font(.callout)
                    .foregroundStyle(SparkTheme.inkSecondary)
            }
            HStack {
                Spacer()
                Button("完成") { dismiss() }
                Button(isPaper ? "打开论文" : "打开剪藏") {
                    model.openClip(savedPath)
                    dismiss()
                }
                .keyboardShortcut(.defaultAction)
            }
        }
    }

    private var captureForm: some View {
        VStack(alignment: .leading, spacing: 14) {
            if clipComposer.article == nil {
                Text("粘贴网页文章、X 帖子、小红书分享链接，或 arXiv / PDF 论文链接，Spark 会自动识别类型并抓取正文。")
                    .font(.system(size: 13))
                    .foregroundStyle(SparkTheme.inkSecondary)

                TextField("https://arxiv.org/abs/… 或任意文章链接", text: $clipComposer.url)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit { submitLink() }
                    .disabled(isBusy)

                if !trimmedURL.isEmpty {
                    if let _ = detectedURL {
                        Label(
                            isPaperTarget ? "已识别为论文链接，将存入「论文」" : "已识别为文章链接，将存入「剪藏」",
                            systemImage: isPaperTarget ? "doc.text" : "bookmark"
                        )
                        .font(.caption)
                        .foregroundStyle(SparkTheme.accent)
                    } else {
                        Text("无法识别这个链接，请粘贴以 http:// 或 https:// 开头的网页、X、小红书或论文链接。")
                            .font(.caption)
                            .foregroundStyle(.red)
                    }
                }
            } else {
                LabeledContent("标题") {
                    TextField("文章标题", text: $clipComposer.title)
                        .textFieldStyle(.roundedBorder)
                        .disabled(isBusy || clipComposer.submitted)
                }
                if let a = clipComposer.article {
                    Text("\(a.source) · \(a.markdown.count) 字符 · \(a.images.count) 张图片")
                        .font(.caption)
                        .foregroundStyle(SparkTheme.inkMuted)
                    ScrollView {
                        Text(a.markdown)
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .padding(10)
                    .frame(height: 170)
                    .background(.quaternary.opacity(0.4), in: RoundedRectangle(cornerRadius: 8))
                }
            }

            // 验收标准问题 9：「同时加入稍后再读」默认不勾
            Toggle("同时加入「稍后再读」", isOn: $clipComposer.later)
                .help("存下后收进「稍后再读」；正文抓不到时也能先只存链接")
                .disabled(isBusy || clipComposer.submitted || isPaperTarget)

            if !isPaperTarget {
                VStack(alignment: .leading, spacing: 6) {
                    Text("备注（可选）").font(.callout).foregroundStyle(SparkTheme.inkSecondary)
                    TextEditor(text: $clipComposer.note)
                        .font(.body)
                        .frame(height: 60)
                        .border(.quaternary)
                }
                .disabled(isBusy || clipComposer.submitted)
            }

            if isBusy {
                HStack {
                    ProgressView().controlSize(.small)
                    Text(paperComposer.busy ? paperComposer.phase : clipComposer.phase)
                    Spacer()
                    if let date = paperComposer.busy ? paperComposer.started : clipComposer.started {
                        Text(date, style: .timer).monospacedDigit()
                    }
                }
                .font(.callout)
            }

            if !activeError.isEmpty {
                Text(activeError)
                    .font(.callout)
                    .foregroundStyle(.red)
                    .textSelection(.enabled)
            }

            HStack {
                Button("取消") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .disabled(isBusy)
                if clipComposer.article == nil {
                    Button("选 PDF 文件…") {
                        invalidHint = ""
                        Task {
                            await paperComposer.pickFile()
                            if !paperComposer.savedPath.isEmpty { model.refresh() }
                        }
                    }
                    .disabled(isBusy)
                }
                Spacer()
                if clipComposer.article != nil {
                    Button("更换链接") {
                        clipComposer.article = nil
                        clipComposer.error = ""
                    }
                    .disabled(isBusy || clipComposer.submitted)
                    Button("存入剪藏") {
                        Task {
                            await clipComposer.save()
                            if !clipComposer.savedPath.isEmpty { model.refresh() }
                        }
                    }
                    .keyboardShortcut(.defaultAction)
                    .disabled(isBusy || clipComposer.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                } else {
                    if clipComposer.later, clipComposer.fetchFailed {
                        Button("只存链接") {
                            Task {
                                await clipComposer.saveLink()
                                if !clipComposer.savedPath.isEmpty { model.refresh() }
                            }
                        }
                        .help("先存标题和链接，收进「稍后再读」，之后在阅读页补抓正文")
                        .disabled(isBusy || detectedURL == nil)
                    }
                    Button(isPaperTarget ? "存为论文" : "抓取并收录") {
                        submitLink()
                    }
                    .keyboardShortcut(.defaultAction)
                    .disabled(isBusy || trimmedURL.isEmpty)
                }
            }
        }
    }

    private func submitLink() {
        guard !isBusy else { return }
        paperComposer.error = ""
        guard detectedURL != nil else {
            invalidHint = "无法识别这个链接，请粘贴以 http:// 或 https:// 开头的网页、X、小红书或论文链接。"
            return
        }
        invalidHint = ""
        Task {
            await clipComposer.fetch()
            if !clipComposer.savedPath.isEmpty { model.refresh() }
        }
    }
}

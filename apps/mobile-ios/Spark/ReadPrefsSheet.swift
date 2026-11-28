import SwiftUI
import UniformTypeIdentifiers

struct ReadPrefsSheet: View {
    /// 正在看的是中英对照整理稿时才给「中文 / 英文 / 对照」；本来就是中文的不给
    var showSpeechLang = false
    @Environment(ReadPrefs.self) private var prefs
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss
    @State private var fonts = Fonts.shared
    /// 点了一个还没下载的系统字体：下好后自动选上它（heading：是给标题选的）
    @State private var pendingFont: (id: String, heading: Bool)?

    private func fontStatus(_ f: BodyFont, ready: Bool, progress: Double?) -> String {
        if let progress { return "下载中 \(Int(progress * 100))%" }
        if let name = f.fontName, let err = fonts.downloadError[name] { return "\(f.label)：\(err)" }
        if !ready && f.downloadable { return "\(f.label)　点一下下载" }
        if !ready { return "\(f.label)（未安装）" }
        return f.label
    }

    var body: some View {
        @Bindable var prefs = prefs
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    if showSpeechLang {
                        section("文章语言")
                        Picker("文章语言", selection: $prefs.speechLang) {
                            ForEach(Markdown.SpeechLang.allCases) { Text($0.label).tag($0) }
                        }
                        .pickerStyle(.segmented)
                        Text("这篇是中英对照的，选「中文」或「英文」只看一种。选了会记住。")
                            .font(.system(size: 12.5)).foregroundStyle(p.ink2).padding(.top, 8).padding(.bottom, 8)
                    }
                    section("配色")
                    LazyVGrid(columns: Array(repeating: GridItem(.flexible(), spacing: 8), count: 3), spacing: 8) {
                        ForEach(ReadTheme.allCases) { t in
                            let pal = t.resolved(.light)
                            Button { prefs.theme = t } label: {
                                Text(t.label).font(.system(size: 14)).frame(maxWidth: .infinity, minHeight: 44)
                                    .foregroundStyle(pal.ink)
                                    .background {
                                        if t == .auto {
                                            HStack(spacing: 0) { Color.hex(0xf5f4ed); Color.hex(0x1c1b18).frame(width: 14) }
                                        } else { pal.paper }
                                    }
                                    .clipShape(RoundedRectangle(cornerRadius: 10))
                                    .overlay(RoundedRectangle(cornerRadius: 10).stroke(prefs.theme == t ? p.accent : p.rule,
                                                                                       lineWidth: prefs.theme == t ? 2 : 1))
                            }
                            .buttonStyle(.plain)
                            .accessibilityAddTraits(prefs.theme == t ? .isSelected : [])
                        }
                    }

                    HStack(alignment: .firstTextBaseline) {
                        section("正文字体")
                        Spacer()
                        NavigationLink { AddFontView() } label: { Label("添加字体", systemImage: "plus").font(.system(size: 14)) }
                    }
                    .padding(.top, 8)
                    fontRow(selected: prefs.bodyFontID, heading: false) { prefs.bodyFontID = $0 }

                    Text("宋体、楷体、仿宋等是 iOS 自带授权的字体，第一次用时由系统下载（几 MB 到二十几 MB），之后离线也能用。")
                        .font(.system(size: 12)).foregroundStyle(p.ink2).padding(.top, 8)
                        .onChange(of: fonts.downloadTick) { _, _ in
                            if let pf = pendingFont, let f = prefs.allFonts.first(where: { $0.id == pf.id }), Fonts.isAvailable(f.fontName) {
                                if pf.heading { prefs.headingFontID = pf.id } else { prefs.bodyFontID = pf.id }
                                pendingFont = nil
                            }
                        }

                    section("标题字体").padding(.top, 8)
                    fontRow(selected: prefs.headingFontID, heading: true) { prefs.headingFontID = $0 }
                    Text("篇名、章节标题和小标题用它。整理稿里单独一行的加粗短句也当小标题。")
                        .font(.system(size: 12)).foregroundStyle(p.ink2).padding(.top, 8)

                    section("标题颜色").padding(.top, 8)
                    Picker("标题颜色", selection: $prefs.headingColor) {
                        ForEach(ReadPrefs.HeadingColor.allCases) { Text($0.label).tag($0) }
                    }
                    .pickerStyle(.segmented)

                    section("标题大小").padding(.top, 8)
                    Picker("标题大小", selection: $prefs.headingSize) {
                        ForEach(ReadPrefs.HeadingSize.allCases) { Text($0.label).tag($0) }
                    }
                    .pickerStyle(.segmented)

                    section("字号").padding(.top, 8)
                    HStack(spacing: 10) {
                        Button { prefs.size = max(ReadPrefs.sizes.lowerBound, prefs.size - 1) } label: {
                            Text("A").font(.system(size: 15)).frame(width: 52, height: 44)
                                .overlay(RoundedRectangle(cornerRadius: 10).stroke(p.rule))
                        }
                        .accessibilityLabel("字号调小")
                        Slider(value: $prefs.size, in: ReadPrefs.sizes, step: 1)
                        Button { prefs.size = min(ReadPrefs.sizes.upperBound, prefs.size + 1) } label: {
                            Text("A").font(.system(size: 22)).frame(width: 52, height: 44)
                                .overlay(RoundedRectangle(cornerRadius: 10).stroke(p.rule))
                        }
                        .accessibilityLabel("字号调大")
                    }
                    .buttonStyle(.plain)
                    Text("正文 \(Int(prefs.size)) 号。和电脑上阅读页的设置互不影响。")
                        .font(.system(size: 12.5)).foregroundStyle(p.ink2).padding(.top, 8)

                    section("行间距").padding(.top, 8)
                    Picker("行间距", selection: $prefs.lineGap) {
                        ForEach(ReadPrefs.LineGap.allCases) { Text($0.label).tag($0) }
                    }
                    .pickerStyle(.segmented)

                    section("段间距").padding(.top, 8)
                    Picker("段间距", selection: $prefs.paraGap) {
                        ForEach(ReadPrefs.ParaGap.allCases) { Text($0.label).tag($0) }
                    }
                    .pickerStyle(.segmented)

                    section("页面边距").padding(.top, 8)
                    Picker("页面边距", selection: $prefs.margin) {
                        ForEach(ReadPrefs.Margin.allCases) { Text($0.label).tag($0) }
                    }
                    .pickerStyle(.segmented)
                    section("对齐").padding(.top, 8)
                    Picker("对齐", selection: $prefs.align) {
                        ForEach(ReadPrefs.Align.allCases) { Text($0.label).tag($0) }
                    }
                    .pickerStyle(.segmented)
                    Text("两端对齐只用在正文段落和列表，标题、表格、代码不变。英文长段落会自动断词加连字符。")
                        .font(.system(size: 12.5)).foregroundStyle(p.ink2).padding(.top, 8)
                    Text("调的时候后面的文章跟着变，可以对照着看。")
                        .font(.system(size: 12.5)).foregroundStyle(p.ink2).padding(.top, 8)

                    VStack(alignment: .leading, spacing: prefs.paraSpacing) {
                        Text("机器人也需要“手感”").font(prefs.titleFont).foregroundStyle(p.ink)
                        Text("触觉：人类与物理世界互动的基础").font(prefs.heading(3)).foregroundStyle(prefs.headingTint(p))
                        Text("钱程把自己的人生分为深圳、加拿大、国内三段，各约十一年。The quick brown fox — 0123456789")
                            .font(prefs.body()).lineSpacing(prefs.lineSpacing)
                        Text("第二段：看段与段之间空多少。")
                            .font(prefs.body()).lineSpacing(prefs.lineSpacing)
                    }
                        .padding(.vertical, 14).padding(.horizontal, prefs.margin.points).frame(maxWidth: .infinity, alignment: .leading)
                        .background(p.paper2, in: RoundedRectangle(cornerRadius: 10))
                        .padding(.top, 16)
                }
                .padding(.horizontal, 20).padding(.bottom, 30)
            }
            .readableColumn()
            .foregroundStyle(p.ink)
            .background(p.paper.ignoresSafeArea())
            .navigationTitle("阅读设置").navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("完成") { dismiss() } } }
        }
    }

    /// 一排可选的字体，样字用各自的字体写
    private func fontRow(selected: String, heading: Bool, choose: @escaping (String) -> Void) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(prefs.allFonts) { f in
                    let on = selected == f.id
                    let ready = Fonts.isAvailable(f.fontName)
                    let progress = f.fontName.flatMap { fonts.downloading[$0] }
                    Button {
                        if ready || !f.downloadable {
                            choose(f.id)
                        } else if let name = f.fontName {
                            pendingFont = (f.id, heading)
                            fonts.downloadSystemFont(name)
                        }
                    } label: {
                        VStack(alignment: .leading, spacing: 4) {
                            // 没下载的系统字体用苹方写样字，下面标「点一下下载」
                            Text("永和九年").font(Fonts.font(ready ? f.fontName : nil, size: 18).weight(heading ? .semibold : .regular))
                                .opacity(ready ? 1 : 0.45)
                            Text(fontStatus(f, ready: ready, progress: progress))
                                .font(.system(size: 11.5)).opacity(0.85)
                        }
                        .padding(.horizontal, 12).padding(.vertical, 8).frame(minWidth: 92, minHeight: 64, alignment: .leading)
                        .foregroundStyle(on ? p.paper : p.ink)
                        .background(on ? p.accent : .clear, in: RoundedRectangle(cornerRadius: 10))
                        .overlay(RoundedRectangle(cornerRadius: 10).stroke(on ? p.accent : p.rule))
                    }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(on ? .isSelected : [])
                }
            }
        }
        .contentMargins(.horizontal, 0, for: .scrollContent)   // 外面那栏的边距不要再叠一层
    }

    private func section(_ t: String) -> some View {
        Text(t).font(.system(size: 13, weight: .semibold)).foregroundStyle(p.ink2).padding(.top, 10).padding(.bottom, 8)
    }
}

/// 添加字体：从下载链接，或从「文件」里选
struct AddFontView: View {
    @Environment(ReadPrefs.self) private var prefs
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss
    @State private var tab = 0
    @State private var url = ""
    @State private var working = false
    @State private var error: String?
    @State private var added: BodyFont?
    @State private var picking = false

    /// 常用的开源中文字体：打开它们的发布页，找到字体文件复制链接贴回来
    private let presets: [(String, String, String)] = [
        ("霞鹜文楷", "楷体风格，适合长文阅读（已内置）", "https://github.com/lxgw/LxgwWenKai/releases"),
        ("霞鹜文楷 屏幕阅读版", "笔画加粗，小字号更清楚", "https://github.com/lxgw/LxgwWenKai-Screen/releases"),
        ("思源宋体", "比系统宋体字重更全", "https://github.com/adobe-fonts/source-han-serif/releases"),
        ("思源黑体", "黑体风格，屏幕上清晰，字重齐全（已内置）", "https://github.com/adobe-fonts/source-han-sans/releases"),
        ("朱雀仿宋", "仿宋风格", "https://github.com/TrionesType/zhuque/releases"),
    ]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                Picker("从哪里添加", selection: $tab) {
                    Text("从链接").tag(0)
                    Text("从文件").tag(1)
                }
                .pickerStyle(.segmented)

                if tab == 0 {
                    Text("字体文件的下载链接").font(.system(size: 14, weight: .semibold)).padding(.top, 16)
                    TextField("https://…/xxx.ttf", text: $url)
                        .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.URL)
                        .padding(.horizontal, 12).frame(minHeight: 46)
                        .background(p.paper2, in: RoundedRectangle(cornerRadius: 10))
                        .overlay(RoundedRectangle(cornerRadius: 10).stroke(p.rule))
                        .padding(.vertical, 6)
                    Text("直接指向 .ttf 或 .otf 文件的链接，比如 GitHub Releases 里的字体文件。")
                        .font(.system(size: 13)).foregroundStyle(p.ink2)
                    Button(working ? "下载中…" : "下载并预览") { Task { await download() } }
                        .buttonStyle(.bordered).disabled(working || url.isEmpty).padding(.top, 10)

                    Text("常用的开源中文字体").font(.system(size: 13, weight: .semibold)).foregroundStyle(p.ink2)
                        .padding(.top, 24).padding(.bottom, 4)
                    ForEach(presets, id: \.0) { name, desc, page in
                        HStack {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(name).font(.system(size: 15))
                                Text(desc).font(.system(size: 12.5)).foregroundStyle(p.ink2)
                            }
                            Spacer()
                            Link("发布页", destination: URL(string: page)!).font(.system(size: 14))
                        }
                        .frame(minHeight: 56)
                        Divider().overlay(p.rule)
                    }
                } else {
                    Button { picking = true } label: {
                        VStack(spacing: 8) {
                            Image(systemName: "doc.badge.plus").font(.system(size: 28)).foregroundStyle(p.accent)
                            Text("从「文件」里选字体").font(.system(size: 15, weight: .semibold))
                            Text(".ttf　.otf，可以是 iCloud 里的").font(.system(size: 13)).foregroundStyle(p.ink2)
                        }
                        .frame(maxWidth: .infinity, minHeight: 150)
                        .overlay(RoundedRectangle(cornerRadius: 12).stroke(p.rule, style: StrokeStyle(lineWidth: 1.5, dash: [6])))
                    }
                    .buttonStyle(.plain).padding(.top, 16)
                }

                if let error { Text(error).font(.system(size: 14)).foregroundStyle(p.danger).padding(.top, 14) }

                if let added {
                    VStack(alignment: .leading, spacing: 8) {
                        Text("预览：\(added.label)").font(.system(size: 13, weight: .semibold)).foregroundStyle(p.ink2)
                        Text("钱程把自己的人生分为深圳、加拿大、国内三段，各约十一年。The quick brown fox — 0123456789")
                            .font(Fonts.font(added.fontName, size: 18)).lineSpacing(8)
                        Button {
                            prefs.bodyFontID = added.id
                            dismiss()
                        } label: {
                            Text("用于阅读").font(.system(size: 15, weight: .semibold))
                                .frame(maxWidth: .infinity, minHeight: 46)
                                .background(p.accent, in: RoundedRectangle(cornerRadius: 10)).foregroundStyle(p.paper)
                        }
                    }
                    .padding(16).background(p.paper2, in: RoundedRectangle(cornerRadius: 12)).padding(.top, 22)
                }

                Text("添加的字体只存在这台手机上，可以用于 Spark 里的正文和标题。字体里没有的字会退回系统字体显示。")
                    .font(.system(size: 12.5)).foregroundStyle(p.ink2).padding(.top, 20)
            }
            .padding(20)
        }
        .readableColumn()
        .foregroundStyle(p.ink)
        .background(p.paper.ignoresSafeArea())
        .navigationTitle("添加字体").navigationBarTitleDisplayMode(.inline)
        .fileImporter(isPresented: $picking, allowedContentTypes: [.font, UTType(filenameExtension: "ttf")!, UTType(filenameExtension: "otf")!]) { result in
            switch result {
            case .success(let file):
                let ok = file.startAccessingSecurityScopedResource()
                defer { if ok { file.stopAccessingSecurityScopedResource() } }
                install(file)
            case .failure(let e):
                error = e.localizedDescription
            }
        }
    }

    private func download() async {
        guard let u = URL(string: url.trimmingCharacters(in: .whitespaces)), ["https", "http"].contains(u.scheme ?? "") else {
            error = "链接应该是 https:// 开头"
            return
        }
        working = true
        error = nil
        defer { working = false }
        do {
            try NetGate.check()
            let (tmp, resp) = try await URLSession.shared.download(from: u)
            guard (resp as? HTTPURLResponse)?.statusCode ?? 0 < 400 else { throw SparkError("下载失败") }
            let ext = u.pathExtension.isEmpty ? "ttf" : u.pathExtension
            let named = tmp.deletingLastPathComponent().appending(path: UUID().uuidString + "." + ext)
            try FileManager.default.moveItem(at: tmp, to: named)
            install(named)
        } catch {
            self.error = "下载失败：\(error.localizedDescription)"
        }
    }

    private func install(_ file: URL) {
        do {
            added = try Fonts.shared.install(from: file)
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
    }
}

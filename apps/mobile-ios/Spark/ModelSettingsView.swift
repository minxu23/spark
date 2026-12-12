import SwiftUI

/// 「设置」里的模型设置：选哪家、填 Key、模型名。Key 存进钥匙串，存过的不再显示出来。
struct ModelSettingsView: View {
    @Environment(LocalJobs.self) private var jobs
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss
    @State private var provider: LLM.Provider = LLM.Config.load()?.provider ?? .anthropic
    @State private var key = ""
    @State private var model = ""
    @State private var quality = ""
    @State private var apiBase = ""
    /// 智能体用的模型：空串 = 默认（OpenRouter 的 Gemini 3.8 Flash）。改了马上存 UserDefaults，不跟下面的「保存」
    @State private var agentProvider = UserDefaults.standard.string(forKey: AgentModel.providerKey) ?? ""
    @State private var agentModel = UserDefaults.standard.string(forKey: AgentModel.modelKey) ?? ""
    @State private var hasKey = false
    @State private var testing = false
    @State private var note: String?
    @State private var confirmDelete = false

    var body: some View {
        @Bindable var jobs = jobs
        NavigationStack {
            Form {
                Section {
                    Picker("用哪家", selection: $provider) {
                        ForEach(LLM.Provider.allCases) { Text($0.label).tag($0) }
                    }
                } footer: {
                    Text("跟电脑上 Spark 系统设置页的模型后端一样。Key 只存在这台设备的钥匙串里，不会同步到电脑或 GitHub。")
                }

                Section {
                    SecureField(hasKey ? "已保存（要换就重新填）" : "粘贴 API Key", text: $key)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                    if hasKey {
                        Button("删除这个 Key", role: .destructive) { confirmDelete = true }
                    }
                } header: { Text("API Key") }

                Section {
                    TextField(provider == .openaiCompatible ? "比如 deepseek-chat" : provider.defaultModel, text: $model)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                    if !provider.suggestedModels.isEmpty {
                        ScrollView(.horizontal, showsIndicators: false) {
                            HStack(spacing: 8) {
                                ForEach(provider.suggestedModels, id: \.self) { m in
                                    Button(m) { model = m }
                                        .font(.system(size: 12.5)).padding(.horizontal, 10).frame(minHeight: 32)
                                        .foregroundStyle(model == m ? p.paper : p.accent)
                                        .background(model == m ? p.accent : .clear, in: Capsule())
                                        .overlay(Capsule().stroke(p.accent))
                                        .buttonStyle(.plain)
                                }
                            }
                        }
                        .contentMargins(.horizontal, 0, for: .scrollContent)
                    }
                } header: { Text("模型") } footer: {
                    Text("出一份报告要调二三十次模型，摘取材料最费。Sonnet 一类均衡的模型就够用。")
                }

                Section {
                    TextField("留空就用上面的模型", text: $quality)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                } header: { Text("高质量摘要模型") } footer: {
                    Text("只在点「重写摘要」时用，文章和论文都算。调用失败时改用上面的模型。新收的、批量的照旧用上面的模型。")
                }

                Section {
                    Picker("用哪家", selection: $agentProvider) {
                        Text("默认（OpenRouter）").tag("")
                        ForEach(LLM.Provider.allCases) { Text($0.label).tag($0.rawValue) }
                    }
                    TextField("留空：\(agentProvider.isEmpty || agentProvider == "openrouter" ? AgentModel.defaultModel : "那一家上面填的模型")", text: $agentModel)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                    ScrollView(.horizontal, showsIndicators: false) {
                        HStack(spacing: 8) {
                            ForEach(agentSuggestions, id: \.self) { m in
                                Button(m) { agentModel = m }
                                    .font(.system(size: 12.5)).padding(.horizontal, 10).frame(minHeight: 32)
                                    .foregroundStyle(agentModel == m ? p.paper : p.accent)
                                    .background(agentModel == m ? p.accent : .clear, in: Capsule())
                                    .overlay(Capsule().stroke(p.accent))
                                    .buttonStyle(.plain)
                            }
                        }
                    }
                    .contentMargins(.horizontal, 0, for: .scrollContent)
                } header: { Text("智能体模型") } footer: {
                    Text("只管智能体对话，摘要等功能照上面的模型。默认用 OpenRouter 的 \(AgentModel.defaultModel)，要有 OpenRouter 的 Key；没有就用上面的模型。")
                }
                .onChange(of: agentProvider) { _, v in UserDefaults.standard.set(v, forKey: AgentModel.providerKey) }
                .onChange(of: agentModel) { _, v in UserDefaults.standard.set(v.trimmingCharacters(in: .whitespacesAndNewlines), forKey: AgentModel.modelKey) }

                if provider != .anthropic {
                    Section {
                        TextField(provider == .openrouter ? LLM.Config.openrouterBase : "https://api.deepseek.com/v1", text: $apiBase)
                            .textInputAutocapitalization(.never).autocorrectionDisabled().keyboardType(.URL)
                    } header: { Text("接口地址") } footer: {
                        Text(provider == .openrouter ? "一般不用改，留空就是 OpenRouter 官方地址。" : "OpenAI Chat Completions 协议的地址，到 /v1 为止。")
                    }
                }

                Section {
                    Toggle("能在手机上做的任务就在手机上做", isOn: $jobs.runOnPhone)
                    Button(testing ? "正在试…" : "测试一下") { Task { await test() } }
                        .disabled(testing || !canTest)
                    if let note { Text(note).font(.system(size: 13)).foregroundStyle(p.ink2) }
                } footer: {
                    Text("管这些任务：文章链接、YouTube 链接、检查订阅、复盘、洞察分析。关掉就都交给电脑。跟电脑配对后，添加任务时可以自己选在手机上做还是交给电脑。在手机上做出来的复盘和报告先存在手机上，下次同步时也存进电脑上的笔记库。")
                }
            }
            .scrollContentBackground(.hidden)
            .background(p.paper.ignoresSafeArea())
            .navigationTitle("模型").navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("取消") { dismiss() } }
                ToolbarItem(placement: .confirmationAction) {
                    Button("保存") { if save() { dismiss() } }
                        .disabled(!hasKey && key.trimmingCharacters(in: .whitespaces).isEmpty)
                }
            }
            .onAppear(perform: load)
            .onChange(of: provider) { _, _ in load() }
            .confirmationDialog("删除 \(provider.label) 的 Key？", isPresented: $confirmDelete, titleVisibility: .visible) {
                Button("删除", role: .destructive) {
                    LLM.Config.deleteKey(provider)
                    jobs.configVersion += 1
                    load()
                }
            }
        }
    }

    /// 智能体模型的备选：选了哪家就用哪家的，默认档用 OpenRouter 的
    private var agentSuggestions: [String] {
        (LLM.Provider(rawValue: agentProvider) ?? .openrouter).suggestedModels
    }

    /// 能试的条件：有 Key（新填的或钥匙串里已有的）；第三方接口还要接口地址和模型名
    private var canTest: Bool {
        guard hasKey || !key.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return false }
        if provider == .openaiCompatible {
            return !apiBase.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !model.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }
        return true
    }

    private func load() {
        let s = LLM.Config.stored(provider)
        model = s.model
        quality = s.quality
        apiBase = s.apiBase
        hasKey = s.hasKey
        key = ""
        note = nil
    }

    @discardableResult
    private func save() -> Bool {
        do {
            try LLM.Config.save(provider: provider, model: model, apiBase: apiBase, key: key, quality: quality)
            jobs.configVersion += 1
            hasKey = LLM.Config.stored(provider).hasKey
            key = ""
            return true
        } catch {
            note = error.localizedDescription
            return false
        }
    }

    private func test() async {
        // 只用表单里现填的值试，不写钥匙串和 UserDefaults：保存只在点「保存」时做
        let typed = key.trimmingCharacters(in: .whitespacesAndNewlines)
        if typed.unicodeScalars.contains(where: { CharacterSet.whitespacesAndNewlines.contains($0) || $0.value < 32 }) {
            note = "Key 里夹着空格或换行，请检查一下"; return
        }
        guard let c = LLM.Config.draft(provider: provider, model: model, apiBase: apiBase, key: typed) else { note = "先填 Key"; return }
        testing = true
        defer { testing = false }
        do {
            let reply = try await LLM.complete("只回答两个字：可以", config: c, maxTokens: 50, timeout: 60)
            note = "连上了，\(c.label) 回答：\(reply.prefix(20))"
        } catch {
            note = "没连上：\(error.localizedDescription)"
        }
    }
}

import Foundation

/// 智能体用的模型（同电脑 core/tag_organize.agent_config、core/settings 的 AGENT_DEFAULT_*，提交 0e0fb01）。
/// 解析顺序：设置里填了「哪家」或「模型」→ 用它（哪家没填用全局的那家，模型没填用那家自己的模型）；都没填 → 内置默认
/// （OpenRouter 的 google/gemini-3.8-flash，要有 OpenRouter 的 Key）；选中的那家没 Key → 退回全局的模型设置。
/// 只用 Foundation，tests/test_agent_tools_ios.py 用 swiftc 单独编出来跑。读钥匙串、拼 Config 在 LLM.swift。
enum AgentModel {
    static let defaultProvider = "openrouter"
    static let defaultModel = "google/gemini-3.8-flash"
    static let providerKey = "llm.agent.provider"
    static let modelKey = "llm.agent.model"

    struct Choice: Equatable {
        let provider: String
        /// nil：用那一家自己存的模型
        let model: String?
    }

    /// nil：退回全局设置（没配好，或选中的那家没 Key）
    static func choose(provider: String, model: String, globalProvider: String?, hasKey: (String) -> Bool) -> Choice? {
        let p = provider.trimmingCharacters(in: .whitespacesAndNewlines)
        let m = model.trimmingCharacters(in: .whitespacesAndNewlines)
        if !p.isEmpty || !m.isEmpty {
            let who = p.isEmpty ? (globalProvider ?? "anthropic") : p
            return hasKey(who) ? Choice(provider: who, model: m.isEmpty ? nil : m) : nil
        }
        return hasKey(defaultProvider) ? Choice(provider: defaultProvider, model: defaultModel) : nil
    }
}

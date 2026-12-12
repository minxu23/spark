import SwiftUI

/// 合并标签的卡片：命中多少篇、哪些标签并到哪个。执行时拆成几件加标签、去标签交给 Mac（逻辑在 AgentMerge.swift），撤销按相反顺序撤回。
struct AgentMergeCardView: View {
    let card: AgentCard
    let said: String
    @Environment(\.palette) private var p
    private var store: OrganizeStore { .shared }
    private var chat: AgentChat { .shared }

    private func preview(_ plan: [String: Any]) -> Result<AgentMerge.Preview, OrganizeRules.Failure> {
        do {
            return .success(try AgentMerge.preview(plan, entries: store.members.map(\.full).filter { !$0.type.isEmpty },
                                                   aliases: store.tagIndex.aliases, resolve: { store.tagIndex.resolve($0) }))
        } catch let e as OrganizeRules.Failure { return .failure(e) } catch { return .failure(.init(message: "\(error)")) }
    }

    private var ops: [OrganizeOp] { card.opIDs.compactMap { store.op($0) } }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let plan = card.plan, !card.opIDs.isEmpty {
                // 执行以后：标签已经变了，不再重算预览，显示执行那一刻的说明
                let srcs = (plan["src"] as? [String] ?? []).map { "「\($0)」" }.joined(separator: "、")
                Text("合并标签：\(srcs) → 「\(plan["dst"] as? String ?? "")」").font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                Text(card.summary ?? "").font(.system(size: 13.5)).foregroundStyle(p.ink2)
                executed()
            } else if let plan = card.plan {
                switch preview(plan) {
                case .success(let pv):
                    let srcs = pv.srcs.map { "「\($0.tag)」" }.joined(separator: "、")
                    Text("合并标签：\(srcs) → 「\(pv.dst)」").font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                    Text(card.descText ?? AgentMerge.describe(pv)).font(.system(size: 13.5)).foregroundStyle(p.ink2)
                    ForEach(pv.srcs, id: \.tag) { s in
                        Text("· \(s.tag)（\(s.count) 篇）→ \(pv.dst)" + (s.via.isEmpty ? "" : "，它现在算「\(s.via)」"))
                            .font(.system(size: 13.5)).foregroundStyle(p.ink).lineLimit(2)
                    }
                    if !pv.suggest.isEmpty {
                        Text("相近的已有标签：" + pv.suggest.map { "\($0.tag)（\($0.count) 篇）" }.joined(separator: "、"))
                            .font(.system(size: 12.5)).foregroundStyle(p.ink2)
                    }
                    Text("交给 Mac 改文章的标签（先加「\(pv.dst)」，再去掉原标签），Mac 改完同步回来。撤销按相反顺序撤回。")
                        .font(.system(size: 12.5)).foregroundStyle(p.ink2)
                    actions(pv, plan)
                case .failure(let e):
                    Text("这条没有采用").font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                    Text(e.message).font(.system(size: 13.5)).foregroundStyle(p.danger)
                }
            } else {
                Text("这条没有采用").font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                Text(card.error ?? "").font(.system(size: 13.5)).foregroundStyle(p.danger)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(p.paper2, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(p.rule))
        .opacity(card.dismissed ? 0.55 : 1)
    }

    private func run(_ pv: AgentMerge.Preview) {
        Task {
            var ids: [String] = []
            do {
                for st in pv.steps {
                    let verb = st.action == "add_tag" ? "加标签「\(st.tag)」" : "去标签「\(st.tag)」"
                    let prev = OrganizePreview(plan: st.plan, action: st.action, title: "合并标签：\(verb)",
                                               conditions: OrganizeRules.describe(["has_tag": st.from]), matched: st.paths.count, unchanged: 0,
                                               examples: [], note: "", blocked: nil, changePaths: st.paths)
                    ids.append(try await store.execute(st.plan, said: said, preview: prev).id)
                }
                chat.update(card.id) { $0.opIDs = ids; $0.runError = nil; $0.summary = AgentMerge.describe(pv) }
            } catch let e as OrganizeRules.Failure {
                // 前面几步已经交出去的留着（能撤销），后面没交
                chat.update(card.id) { $0.opIDs = ids; $0.runError = e.message + (ids.isEmpty ? "" : "（前 \(ids.count) 步已交出，可撤销）") }
            } catch {
                chat.update(card.id) { $0.opIDs = ids; $0.runError = error.localizedDescription }
            }
        }
    }

    private func headline() -> String {
        let all = ops
        if all.allSatisfy(\.undone) { return "已撤销" }
        for op in all where !op.undone {
            switch store.delivery(op.queueID) {
            case .failed, .localOnly: return "没改文章"
            case .waiting: return "待交给 Mac，交了才改文章"
            case .sent: break
            }
            if op.rejected != nil { return "没改文章" }
        }
        return "✓ 已交给 Mac"
    }

    /// 执行以后的按钮行和状态
    private func executed() -> some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 14) {
                Text(headline()).font(.system(size: 13.5, weight: .semibold)).foregroundStyle(p.ink)
                Spacer(minLength: 0)
                if ops.allSatisfy(\.undone) {
                    Button("执行") { again() }
                        .font(.system(size: 14, weight: .semibold)).foregroundStyle(p.accent)
                } else {
                    Button("撤销") { Task { for id in card.opIDs.reversed() { await store.undo(id) } } }
                        .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent)
                }
            }
            .buttonStyle(.plain)
            if let why = ops.compactMap(\.rejected).first { Text("Mac 没收：\(why)").font(.system(size: 12.5)).foregroundStyle(p.danger) }
            if let e = card.runError { Text(e).font(.system(size: 12.5)).foregroundStyle(p.danger) }
        }
    }

    /// 撤销以后再点「执行」：按现在的文章重新算一遍
    private func again() {
        guard let plan = card.plan else { return }
        switch preview(plan) {
        case .success(let pv):
            if let why = pv.blocked { chat.update(card.id) { $0.runError = why } } else { chat.update(card.id) { $0.opIDs = [] }; run(pv) }
        case .failure(let e): chat.update(card.id) { $0.runError = e.message }
        }
    }

    @ViewBuilder
    private func actions(_ pv: AgentMerge.Preview, _ plan: [String: Any]) -> some View {
        if card.dismissed {
            Text("不要了").font(.system(size: 13)).foregroundStyle(p.ink2)
        } else {
            if let why = pv.blocked { Text(why).font(.system(size: 13)).foregroundStyle(p.danger) }
            if let e = card.runError { Text(e).font(.system(size: 13)).foregroundStyle(p.danger) }
            HStack(spacing: 18) {
                Button("执行") { run(pv) }
                    .font(.system(size: 14, weight: .semibold)).foregroundStyle(pv.blocked == nil ? p.accent : p.ink2)
                    .disabled(pv.blocked != nil)
                Button("不要这条") { chat.update(card.id) { $0.dismissed = true } }
                    .font(.system(size: 14)).foregroundStyle(p.ink2)
            }
            .buttonStyle(.plain)
        }
    }
}

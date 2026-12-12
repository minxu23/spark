import SwiftUI
import UIKit

/// 助手页里「只能电脑执行」的三种卡片（docs/规格-备注与智能助手.md §6.8）：改来源显示名、换图标、清除自选图标。
/// 来源显示名和自选图标存在电脑的设置目录里（source-names.json、source-icons/），不在笔记库，手机同步不到，所以这三种留给电脑：
/// - 点「执行」排一件 agent_op 交给电脑（OrganizeStore.executeAgentOp），撤销走 organize_undo。没连上电脑时先排队，连上后自动交。
/// - 图标：手机不生成候选。在家连得上电脑才取三张图（GET /api/v1/agent/icons/candidates），选一张再执行；
///   连不上：卡片写「现在连不上电脑」，不能选，不入队，不盲选。
/// - 电脑不收（手机和电脑的校验不一致）：卡片写「没交成」和电脑给的原因，只留「不要这条」。
/// 改备注、改文件头、替换文字在手机本地执行，卡片在 AgentLocalOpCard.swift。
/// 判断（校验、结果的一句话）在 AgentOps.swift；这里只管界面和联网。

// MARK: 连电脑

enum AgentLink {
    struct Candidate: Identifiable {
        let id: String
        let image: UIImage
    }

    enum Candidates {
        case ok([Candidate])
        case offline                // 没配对或连不上
        case failed(String)         // 电脑回了错（比如没装 Pillow）
    }

    private static func client() -> ServerClient? {
        ServerPairing.load().map { ServerClient($0, preferred: ServerPairing.lastHost) }
    }

    /// 连得上电脑（在家）
    static func reachable() async -> Bool {
        guard let c = client() else { return false }
        return (try? await c.health()) == true
    }

    static func candidates(rel: String) async -> Candidates {
        guard let c = client() else { return .offline }
        let allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~/")
        let query = "rel=\(rel.addingPercentEncoding(withAllowedCharacters: allowed) ?? "")"
        guard let r = try? await c.send("GET", "/api/v1/agent/icons/candidates", query: query, headers: ["Accept": "application/json"],
                                        idle: ServerLinkCore.connectTimeout, total: 20) else { return .offline }
        if let host = c.lastHost { ServerPairing.lastHost = host }
        guard r.status == 200 else { return .failed(ServerTasks.errorMessage(r.body) ?? "电脑没给出候选图") }
        guard let obj = try? JSONSerialization.jsonObject(with: r.body) as? [String: Any], let items = obj["items"] as? [[String: Any]] else {
            return .failed("电脑回的候选图看不懂")
        }
        let prefix = "data:image/png;base64,"
        let list = items.compactMap { it -> Candidate? in
            guard let id = it["id"] as? String, AgentOps.iconIDs.contains(id), let png = it["png"] as? String, png.hasPrefix(prefix),
                  let data = Data(base64Encoded: String(png.dropFirst(prefix.count))), SourceIconCore.isPNG(data),
                  let img = UIImage(data: data) else { return nil }
            return Candidate(id: id, image: img)
        }
        return list.count == 3 ? .ok(list) : .failed("电脑回的候选图不全")
    }
}

// MARK: 做不到的事（手机本地）

@MainActor
@Observable
final class AgentCannotStore {
    static let shared = AgentCannotStore()
    private(set) var items: [AgentCannotItem] = []

    init() { items = Self.load() }

    nonisolated static var url: URL { Fixture.support(URL.applicationSupportDirectory).appending(path: "agent-cannot.json") }

    /// 坏文件挪边（agent-cannot.json.bad-<秒>），当空
    private static func load() -> [AgentCannotItem] {
        guard let data = try? Data(contentsOf: url) else { return [] }
        if (try? JSONSerialization.jsonObject(with: data)) == nil {
            try? FileManager.default.moveItem(at: url, to: url.appendingPathExtension("bad-\(Int(Date().timeIntervalSince1970))"))
            return []
        }
        return AgentCannot.parse(data)
    }

    private func save() {
        try? FileManager.default.createDirectory(at: Self.url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? AgentCannot.encode(items).write(to: Self.url, options: .atomic)
    }

    func note(ask: String, why: String = "", alt: String = "") {
        items = AgentCannot.record(items, ask: ask, why: why, alt: alt)
        save()
    }

    func remove(_ id: String) { items = AgentCannot.remove(items, id: id); save() }
    func clear() { items = []; save() }
}

struct AgentCannotView: View {
    @Environment(\.palette) private var p
    @State private var store = AgentCannotStore.shared
    @State private var confirmClear = false

    var body: some View {
        List {
            if store.items.isEmpty {
                Text("还没有。你让 \(OrganizeStore.shared.agentName) 做它做不到的事，会记在这里。")
                    .font(.system(size: 14)).foregroundStyle(p.ink2).lineSpacing(3)
                    .listRowBackground(Color.clear)
            } else {
                Section {
                    ForEach(store.items.reversed()) { it in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(alignment: .firstTextBaseline) {
                                Text(it.ask).font(.system(size: 15)).foregroundStyle(p.ink)
                                if it.count > 1 {
                                    Spacer(minLength: 8)
                                    Text("\(it.count) 次").font(.system(size: 12.5)).foregroundStyle(p.ink2)
                                }
                            }
                            if !it.why.isEmpty { Text(it.why).font(.system(size: 13.5)).foregroundStyle(p.ink2) }
                            if !it.alt.isEmpty { Text(it.alt).font(.system(size: 13.5)).foregroundStyle(p.ink2) }
                        }
                        .padding(.vertical, 4)
                        .frame(minHeight: 44, alignment: .leading)
                        .swipeActions { Button("删除", role: .destructive) { store.remove(it.id) } }
                        .accessibilityElement(children: .combine)
                    }
                } footer: {
                    Text("只记你说的话和一句原因，只存在这台手机上，不会上传。左滑删一条。")
                }
            }
        }
        .listStyle(.insetGrouped)
        .scrollContentBackground(.hidden)
        .background(p.paper)
        .navigationTitle("做不到的事")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            if !store.items.isEmpty {
                ToolbarItem(placement: .topBarTrailing) { Button("清空") { confirmClear = true } }
            }
        }
        .confirmationDialog("清空这份清单？", isPresented: $confirmClear, titleVisibility: .visible) {
            Button("清空", role: .destructive) { store.clear() }
        }
    }
}

// MARK: 卡片

struct AgentOpCardView: View {
    let card: AgentCard
    let said: String
    @Environment(\.palette) private var p
    @State private var candidates: AgentLink.Candidates?
    @State private var picked: String?
    private var store: OrganizeStore { .shared }
    private var chat: AgentChat { .shared }
    private var plan: [String: Any] { card.plan ?? [:] }
    private var action: String { plan["action"] as? String ?? "" }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(AgentOps.title(plan)).font(.system(size: 15, weight: .semibold)).foregroundStyle(p.ink)
                .fixedSize(horizontal: false, vertical: true)
            if card.opID == nil, !card.dismissed { content }
            else if let s = card.summary { Text(s).font(.system(size: 13.5)).foregroundStyle(p.ink2) }
            actions
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(p.paper2, in: RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(p.rule))
        .opacity(card.dismissed ? 0.55 : 1)
        .task(id: card.opID) { if card.opID == nil { await load() } }
    }

    // MARK: 内容

    @ViewBuilder
    private var content: some View {
        switch action {
        case "set_icon": iconContent
        case "clear_icon":
            Text("清除这个来源的自选图标，回到原来的封面。").font(.system(size: 13.5)).foregroundStyle(p.ink2)
            line("自选图标存在电脑上，要交给电脑清除。没连上电脑时先排队，连上后自动交。")
        default: renameContent
        }
    }

    private func line(_ text: String, _ color: Color? = nil) -> some View {
        Text(text).font(.system(size: 13.5)).foregroundStyle(color ?? p.ink2).fixedSize(horizontal: false, vertical: true)
    }

    private func change(_ text: String, old: Bool) -> some View {
        Text(text.isEmpty ? "（空）" : text)
            .font(.system(size: 13, design: .monospaced)).foregroundStyle(p.ink)
            .padding(.horizontal, 8).padding(.vertical, 4)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background((old ? Color.red : Color.green).opacity(p.isDark ? 0.22 : 0.14), in: RoundedRectangle(cornerRadius: 6))
            .accessibilityLabel((old ? "改前：" : "改后：") + (text.isEmpty ? "空" : text))
    }

    @ViewBuilder
    private var renameContent: some View {
        let rel = plan["rel"] as? String ?? ""
        let folder = String(rel.split(separator: "/").last ?? "")
        change(folder, old: true)
        change(plan["name"] as? String ?? "", old: false)
        line("只改在列表里的显示名，文件夹名不变。")
        line("显示名存在电脑上，要交给电脑改。没连上电脑时先排队，连上后自动交。")
    }

    // 图标
    @ViewBuilder
    private var iconContent: some View {
        switch candidates {
        case .none:
            HStack(spacing: 8) { ProgressView(); line("正在向电脑要三张候选图…") }
        case .offline:
            Text("现在连不上电脑").font(.system(size: 14, weight: .semibold)).foregroundStyle(p.danger)
            line("候选图要电脑生成，回到家连上电脑后再选图标。")
        case .failed(let why):
            Text("没取到候选图").font(.system(size: 14, weight: .semibold)).foregroundStyle(p.danger)
            line(why)
        case .ok(let list):
            line("点一张，再点「执行」。图标存在电脑上，执行时交给电脑。")
            HStack(spacing: 12) {
                ForEach(Array(list.enumerated()), id: \.element.id) { i, c in
                    Button { picked = c.id } label: {
                        Image(uiImage: c.image).resizable().interpolation(.high).scaledToFit()
                            .frame(maxWidth: 88, maxHeight: 88)
                            .clipShape(RoundedRectangle(cornerRadius: 18, style: .continuous))
                            .padding(4)
                            .overlay(RoundedRectangle(cornerRadius: 22, style: .continuous)
                                .stroke(picked == c.id ? p.accent : p.rule, lineWidth: picked == c.id ? 3 : 1))
                            .frame(minWidth: 44, minHeight: 44)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("候选\(["一", "二", "三"][min(i, 2)])")
                    .accessibilityAddTraits(picked == c.id ? [.isSelected, .isButton] : .isButton)
                }
            }
        }
    }

    // MARK: 载入

    private func load() async {
        if action == "set_icon" {
            picked = plan["candidate"] as? String
            let home = await AgentLink.reachable()
            candidates = home ? await AgentLink.candidates(rel: plan["rel"] as? String ?? "") : .offline
        }
    }

    // MARK: 按钮和状态

    private var blocked: String? {
        if action == "set_icon" {
            if case .ok = candidates, picked != nil { return nil }
            return candidates == nil ? "正在取候选图" : "还没选图"
        }
        return nil
    }

    private func run() {
        var final = plan
        if action == "set_icon" {
            guard let c = picked else { return }
            final["candidate"] = c
        }
        let summary: String? = action == "set_icon" ? "候选 \(["c1": "一", "c2": "二", "c3": "三"][picked ?? ""] ?? "")" : nil
        Task {
            do {
                let op = try await store.executeAgentOp(final, said: said, title: AgentOps.title(final))
                chat.update(card.id) { $0.opID = op.id; $0.runError = nil; $0.summary = summary }
            } catch let e as OrganizeRules.Failure {
                chat.update(card.id) { $0.runError = e.message }
            } catch {
                chat.update(card.id) { $0.runError = error.localizedDescription }
            }
        }
    }

    @ViewBuilder
    private var actions: some View {
        if let opID = card.opID, let op = store.op(opID) {
            executed(op)
        } else if card.dismissed {
            Text("不要了").font(.system(size: 13)).foregroundStyle(p.ink2)
        } else {
            if let why = blocked { Text(why).font(.system(size: 13)).foregroundStyle(p.ink2) }
            if let e = card.runError { Text(e).font(.system(size: 13)).foregroundStyle(p.danger) }
            HStack(spacing: 18) {
                if !(action == "set_icon" && !isIconReady) {
                    Button("执行") { run() }
                        .font(.system(size: 14, weight: .semibold)).foregroundStyle(blocked == nil ? p.accent : p.ink2)
                        .disabled(blocked != nil).frame(minHeight: 44)
                }
                Button("不要这条") { chat.update(card.id) { $0.dismissed = true } }
                    .font(.system(size: 14)).foregroundStyle(p.ink2).frame(minHeight: 44)
            }
            .buttonStyle(.plain)
        }
    }

    /// 图标卡：有候选图才给「执行」
    private var isIconReady: Bool { if case .ok = candidates { return true } else { return false } }

    @ViewBuilder
    private func executed(_ op: OrganizeOp) -> some View {
        let delivery = store.delivery(op.queueID)
        let result = store.agentResult(op)
        VStack(alignment: .leading, spacing: 4) {
            switch delivery {
            case .failed(let why):
                // 电脑不收：手机和电脑的校验不一致，只能不要这条
                if card.dismissed {
                    Text("不要了").font(.system(size: 13)).foregroundStyle(p.ink2)
                } else {
                    HStack {
                        Text("没交成").font(.system(size: 13.5, weight: .semibold)).foregroundStyle(p.ink)
                        Spacer(minLength: 0)
                        Button("不要这条") { chat.update(card.id) { $0.dismissed = true } }
                            .font(.system(size: 14)).foregroundStyle(p.ink2).buttonStyle(.plain).frame(minHeight: 44)
                    }
                }
                Text("电脑没接受：\(why)").font(.system(size: 12.5)).foregroundStyle(p.danger)
            case .localOnly:
                Text("没改").font(.system(size: 13.5, weight: .semibold)).foregroundStyle(p.ink)
                Text("解除了配对，没交给 Mac").font(.system(size: 12.5)).foregroundStyle(p.ink2)
            case .waiting:
                headline(op.undone ? "已撤销" : "待交给 Mac", undo: nil)
                Text(op.undone ? "撤销待交给 Mac" : "交了才会改，连上电脑后自动交").font(.system(size: 12.5)).foregroundStyle(p.ink2)
            case .sent:
                if op.undone {
                    headline("已撤销", undo: nil)
                } else {
                    let line = result.map { AgentOps.resultLine($0) } ?? "已交给 Mac"
                    let applied = (result?["status"] as? String) == "applied"
                    headline(line, undo: applied ? op : nil)
                    if let w = result?["warning"] as? String, !w.isEmpty, (result?["status"] as? String) != "noop" {
                        Text(w).font(.system(size: 12.5)).foregroundStyle(p.ink2)
                    }
                    if applied { Text("只能撤销最近 20 次操作").font(.system(size: 12.5)).foregroundStyle(p.ink2) }
                }
            }
            if let e = card.runError { Text(e).font(.system(size: 12.5)).foregroundStyle(p.danger) }
        }
    }

    private func headline(_ text: String, undo op: OrganizeOp?) -> some View {
        HStack(spacing: 14) {
            Text(text).font(.system(size: 13.5, weight: .semibold)).foregroundStyle(p.ink).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
            if let op {
                Button("撤销") { Task { await store.undo(op.id) } }
                    .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent).buttonStyle(.plain).frame(minHeight: 44)
            }
        }
    }
}

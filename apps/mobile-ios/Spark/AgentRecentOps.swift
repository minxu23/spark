import SwiftUI

/// 智能体界面里的「最近操作」：列出手机本地执行过的操作（最近 20 次），能撤销。
/// 撤销记录存在 agent-file-ops.json 里，重启 App 以后还在；批量写到一半被关掉的记录（writing）也列出来，写明「上次没做完」，
/// 撤销按每篇的 sha 核对：写过的还原，没写过的不动。
struct AgentRecentOpsView: View {
    @Environment(\.palette) private var p
    @Environment(\.dismiss) private var dismiss
    @State private var message: [String: String] = [:]
    private var ops: AgentFileOpStore { .shared }
    private var store: OrganizeStore { .shared }

    var body: some View {
        NavigationStack {
            List {
                if ops.records.isEmpty {
                    Text("还没有在手机上执行过的操作。").font(.system(size: 14)).foregroundStyle(p.ink2)
                        .listRowBackground(Color.clear)
                }
                ForEach(ops.records.reversed()) { r in row(r).listRowBackground(Color.clear) }
                Text("只留最近 \(AgentFileOps.keepMax) 次。").font(.system(size: 12.5)).foregroundStyle(p.ink2).listRowBackground(Color.clear)
            }
            .listStyle(.plain)
            .navigationTitle("最近操作")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .topBarTrailing) { Button("完成") { dismiss() }.foregroundStyle(p.accent) } }
        }
    }

    private func row(_ r: AgentFileOps.Record) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(r.title).font(.system(size: 14.5, weight: .semibold)).foregroundStyle(p.ink).lineLimit(2)
            Text(Date(timeIntervalSince1970: r.at).formatted(date: .abbreviated, time: .shortened))
                .font(.system(size: 12)).foregroundStyle(p.ink2)
            Text(status(r)).font(.system(size: 13.5)).foregroundStyle(r.writing ? p.danger : p.ink2)
            ForEach(Array((r.undone ? r.undoSkipped : r.undoSkipped.isEmpty ? r.skipped : r.undoSkipped).prefix(3).enumerated()), id: \.offset) { _, s in
                Text("\(s.path.split(separator: "/").last.map(String.init) ?? s.path)：\(s.reason)")
                    .font(.system(size: 12.5)).foregroundStyle(p.ink2).lineLimit(2)
            }
            if let m = message[r.id] { Text(m).font(.system(size: 12.5)).foregroundStyle(p.danger) }
            if !r.undone {
                Button(ops.busy(r.id) ? "正在撤销…" : "撤销") {
                    Task { message[r.id] = await ops.undo(r.id, store: store) }
                }
                .disabled(ops.busy(r.id))
                .font(.system(size: 14, weight: .medium)).foregroundStyle(p.accent).buttonStyle(.plain).frame(minHeight: 44)
            }
        }
        .padding(.vertical, 4)
    }

    private func status(_ r: AgentFileOps.Record) -> String {
        if r.undone { return AgentFileOps.undoLine(r) }
        if r.writing { return "上次没做完：可能改了其中几篇。撤销会把改过的还原，没改的不动。" }
        return AgentFileOps.resultLine(r)
    }
}

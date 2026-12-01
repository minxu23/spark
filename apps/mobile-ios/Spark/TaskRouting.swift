import Foundation

// MARK: 交任务（从 Vault.swift 搬来，阶段 E2.0）
//
// 先问服务端（配对以后新改动只走服务端队列）：同步类交给 ServerSync，其余交给 ServerTasks。
// 它们给 nil 就落回原来的路：连了 GitHub 开 Issue，交不上放发件箱。
// 配对前已经交出去的 GitHub 任务和发件箱任务不动，照旧由原来的路走完。

extension Vault {
    /// 任务怎么交给电脑的
    enum Route {
        case github
        case outbox(String)      // 发件箱里的任务 id，电脑同步时带回的结果按它对上
        case server(id: String)  // 交给了电脑服务端（或排进了服务端离线队列），id 兼作幂等键
        /// 连了 GitHub 却放进了发件箱（太长、或者一时交不上）
        var fellBack: Bool { if case .outbox = self { true } else { false } }
    }

    /// 交一个任务给电脑：连了 GitHub 就开 Issue；只用数据线、任务太长、或者 GitHub 一时交不上（没网、令牌过期），
    /// 就放进发件箱，下次接数据线同步时交——手机上发起的事，不会因为一时连不上就丢了
    @discardableResult
    func submitTask(_ spec: (title: String, task: [String: Any])) async throws -> Route {
        try await submitTaskWithID(spec).route
    }

    /// 同上，再返回任务的 id：服务端的 id、发件箱的 id，或者 gh:<Issue 号>（待确认的修改拿它查电脑做完没有）
    func submitTaskWithID(_ spec0: (title: String, task: [String: Any])) async throws -> (route: Route, id: String) {
        let spec = (title: spec0.title, task: noteSaveKey(spec0.task))
        if let id = await Self.sendToServer(spec) {
            kickServerQueue()   // E2：在家时马上交，不用等下一次同步（ServerSync.swift）
            return (.server(id: id), id)
        }
        if let github = api, SparkTask.fitsIssue(spec.task) {
            do {
                let number = try await SparkTask.submit(spec, via: github, from: "手机客户端")
                return (.github, "gh:\(number)")
            } catch {}
        }
        let id = try SparkTask.enqueue(spec)
        return (.outbox(id), id)
    }

    /// 分派：同步类（Outbox.syncTypes，加上 images：手机下好的图让电脑也下一份，走 /sync/item）交给 ServerSync，
    /// 其余交给 ServerTasks。nil：没交，走原来的路
    static func sendToServer(_ spec: (title: String, task: [String: Any])) async -> String? {
        if ServerSyncCore.types.contains(spec.task["type"] as? String ?? "") {
            return await ServerSync.send(spec)
        }
        return await ServerTasks.send(spec)
    }

    /// 交出去之后给人看的一句话
    func routeNote(_ route: Route) -> String {
        switch route {
        case .github: "已交给电脑。"
        case .server: "已交给电脑服务端。不在家时先排着，回家连上后再交。"
        case .outbox: api == nil ? "已放进发件箱，下次接数据线同步时交给电脑。"
                                 : "GitHub 这会儿交不上，已放进发件箱，下次接数据线同步时交给电脑。"
        }
    }
}

import Foundation

/// 推荐剪藏的三步（建草稿、传图、发布）和失败后接着做（手机、Mac 共用；Mac 端是软链接）。
/// 不碰网络：三步由调用方给（CloudStore 的真实请求，或测试里的假的，tests/test_cloud_clip_share.py）。
/// - 没有删草稿的接口：建好的草稿记在这里，再跑一遍从传图、发布接着做，不再建新草稿。
/// - existing 为真（这篇已在广场或公共库里）：不传图，直接发布。
/// - 发布回 409 conflict（同一篇刚被别人放进广场）：再发布一次，落到那一篇。
/// - 发布回 409 images_missing（上次中途断了；或建草稿时那一篇在广场、发布前又被撤下，服务端改回要图）：
///   建草稿时报的图全部重传一遍（重传同一张照样成功），再发布一次。
/// - 传图或发布回 404：草稿过期被清掉了，忘掉草稿，下次重建。
@MainActor
final class CloudClipFlow {
    struct Steps {
        var create: (CloudShare.Prepared, String, [CloudShare.Image]) async throws -> CloudClipDraft
        var put: (_ id: String, _ name: String, _ data: Data) async throws -> Void
        /// 返回广场里的路径
        var publish: (_ id: String) async throws -> String
    }

    let prepared: CloudShare.Prepared
    private let load: (String) async -> Data?
    private(set) var picked: CloudShare.Picked?
    private(set) var draft: CloudClipDraft?

    init(prepared: CloudShare.Prepared, load: @escaping (String) async -> Data?) {
        self.prepared = prepared
        self.load = load
    }

    static let expired = "草稿过期了，请再推荐一次"

    /// 跑一遍（第一次，或失败后接着做）。成功返回广场里的路径，草稿清掉。progress：「正在传图 2/5」
    func run(note: String, steps: Steps, progress: (String) -> Void) async throws -> String {
        if draft == nil {
            if picked == nil {
                progress("正在读图片")
                picked = await CloudShare.pick(prepared.imageNames, load: load)
            }
            progress("正在上传正文")
            draft = try await steps.create(prepared, note, picked?.images ?? [])
        }
        guard let d = draft else { throw CloudFormError("这篇不能推荐") }
        if !d.existing { try await upload(d.need, id: d.id, steps: steps, progress: progress) }
        progress("正在发布")
        let path: String
        do {
            path = try await publish(d.id, steps: steps)
        } catch CloudError.api(409, "images_missing", _, _) {
            try await upload((picked?.images ?? []).map(\.name), id: d.id, steps: steps, progress: progress)
            path = try await publish(d.id, steps: steps)
        }
        draft = nil
        return path
    }

    private func upload(_ names: [String], id: String, steps: Steps, progress: (String) -> Void) async throws {
        for (i, name) in names.enumerated() {
            guard let data = picked?.data[name] else { throw CloudFormError("图片没读到，请关掉重新推荐") }
            progress("正在传图 \(i + 1)/\(names.count)")
            do {
                try await steps.put(id, name, data)
            } catch CloudError.api(404, _, _, _) {
                draft = nil
                throw CloudFormError(Self.expired)
            }
        }
    }

    private func publish(_ id: String, steps: Steps) async throws -> String {
        do {
            do {
                return try await steps.publish(id)
            } catch CloudError.api(409, "conflict", _, _) {
                return try await steps.publish(id)
            }
        } catch CloudError.api(404, _, _, _) {
            draft = nil
            throw CloudFormError(Self.expired)
        }
    }
}

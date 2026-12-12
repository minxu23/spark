import XCTest
@testable import Spark

/// 「我的」上传、回收区的纯逻辑（Shared/CloudCore.swift，v0.4 规格第 1.5、2.3–2.5、2.7 节）
final class CloudMineTests: XCTestCase {
    private func json(_ s: String) -> Data { Data(s.utf8) }

    // MARK: 能力（GET /private/usage）

    func testCapsFromUsage() throws {
        let c = try CloudParse.mineCaps(json("""
        {"used_bytes": 10, "quota_bytes": 2147483648, "file_max_bytes": 8388608,
         "upload_types": {".md": 8388608, ".PNG": 20971520, ".pdf": 52428800, "svg": 1, ".gif": 0},
         "trash": {"retention_days": 30}}
        """))
        XCTAssertEqual(c.uploadTypes, [".md": 8388608, ".png": 20971520, ".pdf": 52428800])   // 小写；不带点、上限不是正数的丢掉
        XCTAssertEqual(c.trashDays, 30)
        XCTAssertEqual(c.extensions, ["md", "pdf", "png"])
        XCTAssertEqual(c.usedBytes, 10)
    }

    func testOldServerMeansMarkdownOnlyNoTrash() throws {
        let c = try CloudParse.mineCaps(json(#"{"used_bytes": 1, "quota_bytes": 2, "file_max_bytes": 1048576}"#))
        XCTAssertEqual(c.uploadTypes, [".md": 1048576])
        XCTAssertNil(c.trashDays)
        let d = try CloudParse.mineCaps(json(#"{"used_bytes": 1}"#))
        XCTAssertEqual(d.uploadTypes, [".md": 8 * 1024 * 1024])
        XCTAssertNil(try CloudParse.mineCaps(json(#"{"trash": {"retention_days": 0}}"#)).trashDays)
        XCTAssertNil(try CloudParse.mineCaps(json(#"{"trash": true}"#)).trashDays)
        XCTAssertThrowsError(try CloudParse.mineCaps(json("[]")))
    }

    func testNotMarkdownFallback() {
        let c = CloudMineCaps(uploadTypes: [".md": 100, ".pdf": 200], trashDays: 30).markdownOnly()
        XCTAssertEqual(c.uploadTypes, [".md": 100])
        XCTAssertEqual(c.trashDays, 30)
    }

    // MARK: 上传前的检查

    func testUploadProblem() {
        let caps = CloudMineCaps(uploadTypes: [".md": 8, ".png": 20, ".pdf": 50])
        XCTAssertNil(CloudMineRules.problem(name: "a.PDF", size: 50, caps: caps))
        XCTAssertNotNil(CloudMineRules.problem(name: "a.pdf", size: 51, caps: caps))      // 超上限：一个字节也不放
        XCTAssertNotNil(CloudMineRules.problem(name: "a.svg", size: 1, caps: caps))
        XCTAssertNotNil(CloudMineRules.problem(name: "noext", size: 1, caps: caps))
        XCTAssertNotNil(CloudMineRules.problem(name: "a.png", size: 1, caps: .legacy()))   // 旧服务器只收 .md
    }

    func testDestination() {
        XCTAssertEqual(CloudMineRules.destination(folder: "Spark/笔记", name: "a.md"), "Spark/笔记/a.md")
        // 文件名转成 NFC
        let nfd = "e\u{301}.md"
        XCTAssertEqual(CloudMineRules.destination(folder: "Spark/笔记", name: nfd), "Spark/笔记/\u{e9}.md")
        XCTAssertNil(CloudMineRules.destination(folder: "Spark", name: "a.md"))             // 不能放在 Spark/ 根下
        XCTAssertNil(CloudMineRules.destination(folder: "Spark/别处", name: "a.md"))        // 七个顶层目录以外
        XCTAssertNil(CloudMineRules.destination(folder: "Other/笔记", name: "a.md"))
        XCTAssertNil(CloudMineRules.destination(folder: "Spark/笔记", name: ".hidden.md"))
        XCTAssertNil(CloudMineRules.destination(folder: "Spark/笔记", name: "a/b.md"))
        XCTAssertNil(CloudMineRules.destination(folder: "Spark/笔记/..", name: "a.md"))
        XCTAssertNil(CloudMineRules.destination(folder: "Spark/笔记", name: String(repeating: "字", count: 67) + ".md"))  // 一段超 200 字节
        // 跟服务端 files.py 一致：len(parts) - 2 <= 12（parts = Spark / 文件夹… / 文件名）
        let deep = "Spark/笔记/" + (1...12).map { "d\($0)" }.joined(separator: "/")
        XCTAssertNil(CloudMineRules.destination(folder: deep, name: "a.md"))                // Spark/ 往下 13 层文件夹
        let ok = "Spark/笔记/" + (1...11).map { "d\($0)" }.joined(separator: "/")
        XCTAssertNotNil(CloudMineRules.destination(folder: ok, name: "a.md"))               // 12 层文件夹，服务端收
    }

    func testNewServerCodesHaveChineseText() {
        for c in ["type_mismatch", "too_deep", "name_too_long", "bad_path", "bad_type", "not_restorable", "exists", "length_required"] {
            XCTAssertNotNil(CloudText.byCode[c], c)
        }
    }

    func testFoldersListAllTopsEvenWhenEmpty() {
        let f = CloudMineRules.folders(fromFiles: ["Spark/笔记/读书/第一章.md", "Spark/论文/a.pdf", "Spark/笔记/a.md", "Other/x/y.md", "Spark/外面/z/a.md"])
        XCTAssertEqual(f, ["Spark/会议", "Spark/播客", "Spark/信息", "Spark/剪藏", "Spark/论文", "Spark/笔记", "Spark/笔记/读书", "Spark/报告"])
    }

    func testUploadRequest() throws {
        let ep = CloudEndpoint(host: "cloud.example.com", port: nil)
        let spec = try CloudRequest.privateUpload(ep, path: "Spark/笔记/a.pdf", data: Data([1, 2, 3]), token: "t")
        XCTAssertEqual(spec.method, "PUT")
        XCTAssertEqual(spec.headers["If-None-Match"], "*")
        XCTAssertNil(spec.headers["If-Match"])
        XCTAssertEqual(spec.headers["Content-Type"], "application/pdf")
        XCTAssertEqual(spec.body, Data([1, 2, 3]))
        XCTAssertEqual(spec.timeout, CloudRequest.uploadTimeout)
        XCTAssertTrue(spec.url.absoluteString.hasSuffix("/api/v1/private/file?path=Spark%2F%E7%AC%94%E8%AE%B0%2Fa.pdf"))
        XCTAssertThrowsError(try CloudRequest.privateUpload(ep, path: "Spark/a.pdf", data: Data(), token: "t"))
        XCTAssertThrowsError(try CloudRequest.privateUpload(ep, path: "Spark/笔记/../a.pdf", data: Data(), token: "t"))
    }

    // MARK: 移到回收区

    func testDeleteRequest() throws {
        let ep = CloudEndpoint(host: "cloud.example.com", port: nil)
        let sha = "0123456789abcdef0123456789abcdef01234567"
        let spec = try CloudRequest.privateDelete(ep, path: "Spark/论文/a.pdf", sha: sha, token: "t")
        XCTAssertEqual(spec.method, "DELETE")
        XCTAssertEqual(spec.headers["If-Match"], "\"" + sha + "\"")
        XCTAssertNil(spec.headers["If-None-Match"])
        XCTAssertNil(spec.body)
        XCTAssertTrue(spec.url.absoluteString.hasSuffix("/api/v1/private/file?path=Spark%2F%E8%AE%BA%E6%96%87%2Fa.pdf"))
        // 路径不合规、sha 不合规：不拼请求
        for bad in ["Spark/a.md", "Spark/别处/a.md", "Spark/笔记/../a.md", "Spark/笔记/.a.md", "/etc/passwd"] {
            XCTAssertThrowsError(try CloudRequest.privateDelete(ep, path: bad, sha: sha, token: "t"), bad)
        }
        for bad in ["", String(sha.dropLast()), sha.uppercased(), sha + "0", "g" + sha.dropFirst(), "\"" + sha.dropFirst(2) + "\""] {
            XCTAssertThrowsError(try CloudRequest.privateDelete(ep, path: "Spark/笔记/a.md", sha: String(bad), token: "t"), String(bad))
        }
    }

    func testTreeShas() {
        let sha = "0123456789abcdef0123456789abcdef01234567"
        let body = Data("""
        {"files": [{"path": "Spark/笔记/a.md", "sha": "\(sha)"}, {"path": "Spark/笔记/b.md", "sha": "XYZ"},
                   {"path": "../x.md", "sha": "\(sha)"}, {"path": "Spark/剪藏/c.png"}]}
        """.utf8)
        XCTAssertEqual(CloudParse.mineShas(body), ["Spark/笔记/a.md": sha])
        XCTAssertEqual(CloudParse.mineShas(Data("not json".utf8)), [:])
    }

    func testTrashConfirmText() {
        var caps = CloudMineCaps.legacy(fileMax: nil)
        XCTAssertFalse(CloudMineRules.trashConfirmText(caps).contains("恢复"))      // 旧服务器：不说能恢复
        XCTAssertFalse(CloudMineRules.trashConfirmText(nil).contains("恢复"))
        caps.trashDays = 30
        XCTAssertEqual(CloudMineRules.trashConfirmText(caps), "移到回收区后，30 天内可以在回收区恢复。")
    }

    // MARK: 回收区

    func testTrashID() {
        XCTAssertTrue(CloudMineRules.validTrashID("20261206-101530-0123456789abcdef"))
        for bad in ["../x", "20261206-101530-0123456789ABCDEF", "20261206-101530-0123456789abcde", "20261206-101530-0123456789abcdef-x",
                    "2026126-101530-0123456789abcdef", "20261206-10153a-0123456789abcdef", "20261206101530-0123456789abcdef", "",
                    "２０261206-101530-0123456789abcdef"] {
            XCTAssertFalse(CloudMineRules.validTrashID(bad), bad)
        }
        let ep = CloudEndpoint(host: "cloud.example.com", port: nil)
        XCTAssertThrowsError(try CloudRequest.privateTrashPurge(ep, id: "../../file", token: "t"))
        XCTAssertThrowsError(try CloudRequest.privateTrashRestore(ep, id: "a/b", token: "t"))
        let purge = try! CloudRequest.privateTrashPurge(ep, id: "20261206-101530-0123456789abcdef", token: "t")
        XCTAssertEqual(purge.method, "DELETE")
        XCTAssertTrue(purge.url.absoluteString.hasSuffix("/api/v1/private/trash/20261206-101530-0123456789abcdef"))
        let restore = try! CloudRequest.privateTrashRestore(ep, id: "20261206-101530-0123456789abcdef", token: "t")
        XCTAssertEqual(restore.method, "POST")
        XCTAssertTrue(restore.url.absoluteString.hasSuffix("/trash/20261206-101530-0123456789abcdef/restore"))
    }

    func testTrashParse() throws {
        let l = try CloudParse.trash(json("""
        {"items": [
          {"id": "20261206-101530-0123456789abcdef", "path": "Spark/笔记/a.md", "name": "a.md", "size": 12, "deleted_at": 100, "expires_at": 200, "restorable": true},
          {"id": "20261206-101530-1111111111111111", "path": null, "name": "b.pdf", "size": 1, "deleted_at": 100, "expires_at": 200, "restorable": true},
          {"id": "../evil", "path": "Spark/笔记/c.md", "name": "c.md", "size": 1, "deleted_at": 1, "expires_at": 2, "restorable": true},
          {"id": "20261206-101530-2222222222222222", "path": "../x.md", "name": "x.md", "size": 1, "deleted_at": 1, "expires_at": 2, "restorable": true}
        ], "count": 4, "retention_days": 30, "truncated": true}
        """))
        XCTAssertEqual(l.items.map(\.id), ["20261206-101530-0123456789abcdef", "20261206-101530-1111111111111111", "20261206-101530-2222222222222222"])
        XCTAssertTrue(l.items[0].restorable)
        XCTAssertFalse(l.items[1].restorable)       // 没有原路径：只能彻底删除
        XCTAssertFalse(l.items[2].restorable)       // 原路径不合规：当作找不到
        XCTAssertNil(l.items[2].path)
        XCTAssertTrue(l.truncated)
        XCTAssertEqual(l.retentionDays, 30)
    }

    // MARK: 错误码

    func testNewErrorCodesHaveChinese() {
        for code in ["bad_type", "type_mismatch", "exists", "not_restorable", "length_required", "not_markdown", "quota_exceeded",
                     "too_many_entries", "name_conflict", "path_conflict", "precondition_failed"] {
            let t = CloudText.message(status: 400, code: code, message: "", retryAfter: nil)
            XCTAssertFalse(t.hasPrefix("服务器没接受"), code)
        }
        // 空间满了：服务端的消息带已用和上限，照原样显示
        XCTAssertEqual(CloudText.message(status: 413, code: "quota_exceeded", message: "云端空间满了（已用 2048 MB，上限 2048 MB）", retryAfter: nil),
                       "云端空间满了（已用 2048 MB，上限 2048 MB）")
    }

    func testOnlyMarkdownOpens() {
        XCTAssertTrue(CloudMineRules.isMarkdown("Spark/笔记/A.MD"))
        XCTAssertFalse(CloudMineRules.isMarkdown("Spark/论文/a.pdf"))
        XCTAssertFalse(CloudMineRules.isMarkdown("Spark/剪藏/a.png"))
    }
}

extension CloudMineTests {
    func testTypesSummaryGroupsByLimit() {
        let mb = 1_048_576
        let caps = CloudMineCaps(uploadTypes: [".md": 8 * mb, ".png": 20 * mb, ".jpg": 20 * mb, ".pdf": 50 * mb])
        XCTAssertEqual(CloudMineRules.typesSummary(caps), "能传：.md（8 MB 以内）；.jpg、.png（20 MB 以内）；.pdf（50 MB 以内）。同名的文件不覆盖。")
    }

    // MARK: M2 先画按钮、M4 随手记

    func testToolbarShownBeforeCapsArrive() {
        XCTAssertTrue(CloudMineRules.toolbar(caps: nil).upload)
        XCTAssertTrue(CloudMineRules.toolbar(caps: nil).trash)
    }

    func testToolbarTrashFollowsServer() {
        XCTAssertTrue(CloudMineRules.toolbar(caps: CloudMineCaps(uploadTypes: [".md": 1], trashDays: 30)).trash)
        XCTAssertFalse(CloudMineRules.toolbar(caps: .legacy()).trash)
        XCTAssertTrue(CloudMineRules.toolbar(caps: .legacy()).upload)
    }

    func testJottingProblem() {
        XCTAssertNotNil(CloudMineRules.jottingProblem(title: " ", body: "\n"))
        XCTAssertNil(CloudMineRules.jottingProblem(title: "", body: "一句话"))
        XCTAssertNil(CloudMineRules.jottingProblem(title: "标题", body: ""))
        XCTAssertNotNil(CloudMineRules.jottingProblem(title: String(repeating: "字", count: 201), body: "x"))
        XCTAssertNotNil(CloudMineRules.jottingProblem(title: "t", body: String(repeating: "a", count: 70_000)))
    }

    func testJottingRequest() throws {
        let ep = CloudEndpoint(host: "cloud.example.com", port: nil)
        let spec = try CloudRequest.jottingCreate(ep, title: "标题", body: "正文", token: "tok")
        XCTAssertEqual(spec.method, "POST")
        XCTAssertTrue(spec.url.path.hasSuffix("/reading/jottings"))
        XCTAssertEqual(spec.headers["Authorization"], "Bearer tok")
        let obj = try JSONSerialization.jsonObject(with: spec.body ?? Data()) as? [String: String]
        XCTAssertEqual(obj, ["title": "标题", "body": "正文"])
        XCTAssertThrowsError(try CloudRequest.jottingCreate(ep, title: "", body: "", token: "tok"))
    }
}

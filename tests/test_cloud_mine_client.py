"""Spark Cloud v0.4 客户端：「我的」上传（只新建）、回收区（列出、恢复、彻底删除）。Mac 和手机共用 Shared/ 里的逻辑。

规格：docs/云端规格/v0.4-私有区上传和回收区.md 第 1.5、2.3–2.5、2.7、3 节。纯逻辑的行为测试在
apps/macos/Tests/SparkTests/CloudMineTests.swift（swift test）。这里是静态检查，管住碰删除、写文件的几处：
- 上传只新建：带 If-None-Match: *，不带 If-Match；传之前按 upload_types 挡住类型、大小，路径只能落在七个顶层目录下。
- 回收区 id 先核对格式再拼进网址；彻底删除只在确认框里调，确认框写明「彻底删除后不能恢复」。
- 回收区界面写明「N 天后自动清除」，N 取服务端的 retention_days。
- 样例库模式：写、恢复、彻底删除一律 offlineFixture，不假装成功。
- 「我的」里不是 .md 的文件不取、不当正文解析。
"""

from pathlib import Path

from swift_probe import decl, swift_src

CORE = swift_src("Shared/CloudCore.swift")
CLIENT = swift_src("Shared/CloudClient.swift")
STUB = swift_src("Shared/CloudFixtureStub.swift")
IOS = swift_src("Spark/CloudViews.swift")
ROOT = Path(__file__).resolve().parent.parent
MAC_VIEW = (ROOT / "apps/macos/Sources/Spark/CloudView.swift").read_text(encoding="utf-8")
MAC_PRIV = (ROOT / "apps/macos/Sources/Spark/CloudPrivate.swift").read_text(encoding="utf-8")


def test_上传只新建_带IfNoneMatch_不带IfMatch_放宽等待():
    up = decl(CORE, "static func privateUpload(")
    assert 'method: "PUT", path: "/private/file"' in up
    assert 'spec.headers["If-None-Match"] = "*"' in up and "If-Match" not in up.replace("If-None-Match", "")
    assert "spec.timeout = uploadTimeout" in up
    # 拼请求之前先按规则核对路径（七个顶层目录、NFC、每段 200 字节、12 层）
    assert up.index("CloudMineRules.destination(") < up.index("try make(")
    # /private/file 的写只在两处拼：上传（PUT）和移到回收区（DELETE）
    assert CORE.count('path: "/private/file"') == 2
    assert '"DELETE", path: "/private/file"' not in CLIENT + IOS + MAC_VIEW + MAC_PRIV


def test_回收区id先核对再拼进网址():
    for fn in ("static func privateTrashRestore(", "static func privateTrashPurge("):
        b = decl(CORE, fn)
        assert b.index("guard CloudMineRules.validTrashID(id) else { throw BuildError.badName }") < b.index("try make(")
    rule = decl(CORE, "static func validTrashID(")
    assert "utf8.count == 8" in rule and "utf8.count == 6" in rule and "utf8.count == 16" in rule
    assert "0x61 && $0 <= 0x66" in rule          # 十六进制只收小写
    # 解析回收区时 id 不合规的条目丢掉；原路径不合规当作找不到原位置
    parse = decl(CORE, "static func trash(")
    assert "CloudMineRules.validTrashID(id)" in parse and "CloudPath.valid($0)" in parse and "&& path != nil" in parse


def test_上传前挡住类型和大小_读文件在检查之后_一次一个():
    up = decl(CLIENT, "func upload(")
    # 表单打开时的账号跟现在的不一样（换了账号或服务器），不传
    assert "guard !uploading, generation == CloudSession.shared.generation else { return }" in up
    i_problem = up.index("CloudMineRules.problem(name: name, size: size, caps: caps)")
    i_dest = up.index("CloudMineRules.destination(folder: folder, name: name)")
    i_read = up.index("Data(contentsOf: url")
    i_send = up.index("CloudRequest.privateUpload(")
    assert i_problem < i_dest < i_read < i_send
    assert "startAccessingSecurityScopedResource" in up and "stopAccessingSecurityScopedResource" in up
    # 服务器其实只收 .md：收起图片、PDF
    assert 'CloudError.api(400, "not_markdown", _, _)' in up and "caps.markdownOnly()" in up
    # 没取到用量：当作旧服务器，只收 .md
    assert "self.caps ?? .legacy()" in up


def test_没有upload_types当作只收md_没有trash不显示回收区():
    caps = decl(CORE, "static func mineCaps(")
    assert "CloudMineCaps.legacy(" in caps and "types.isEmpty" in caps
    assert 'o["trash"] as? [String: Any]' in caps and '["retention_days"]' in caps
    legacy = decl(CORE, "static func legacy(")
    assert 'uploadTypes: [".md": fileMax ?? markdownMax], trashDays: nil' in legacy
    # GET /private/trash 回 404 not_found：收起入口
    lt = decl(CLIENT, "func loadTrash(")
    assert 'catch CloudError.api(404, "not_found", _, _)' in lt and "caps?.trashDays = nil" in lt
    # 入口只在取到用量后显示；回收区按钮只在有 trashDays 时显示
    for v in (IOS, MAC_VIEW):
        part = v[v.index("CloudMinePart" if v is IOS else "private struct CloudMineList"):]
        if v is IOS:
            assert "if let caps = mine.caps {" in part and "if caps.trashDays != nil {" in part
        else:
            # Mac：用量没到也先画「上传…」「回收区」按钮（M2），显示规则抽在 CloudMineRules.toolbar
            assert "CloudMineRules.toolbar(caps: mine.caps)" in part and "if bar.trash {" in part and "if bar.upload {" in part


def test_彻底删除只在确认框里_写明不能恢复_回收区写明自动清除天数():
    for v, name in ((IOS, "iOS"), (MAC_VIEW, "Mac")):
        sheet = decl(v, "struct CloudTrashSheet")
        assert sheet.count("mine.purge(") == 1, name
        dialog = sheet[sheet.index(".confirmationDialog("):]
        assert "mine.purge(item)" in dialog and "role: .destructive" in dialog and 'Button("取消", role: .cancel)' in dialog, name
        assert "彻底删除后不能恢复。" in dialog, name
        assert "天后自动清除" in sheet and "mine.caps?.trashDays" in sheet, name
        # 只有能恢复的才有「恢复」
        assert "if item.restorable {" in sheet, name
        assert v.count("mine.purge(") == 1, name
    # 共用的一行字也写剩几天
    for v in (IOS, MAC_VIEW):
        assert "天后自动清除" in decl(v, "static func trashLine(")


def test_样例库模式写恢复彻底删除不假装成功():
    for case in ('case ("PUT", "/private/file"), ("DELETE", "/private/file"): throw CloudError.offlineFixture',
                 'case ("POST", _) where path.hasPrefix("/private/trash/"): throw CloudError.offlineFixture',
                 'case ("DELETE", _) where path.hasPrefix("/private/trash/"): throw CloudError.offlineFixture'):
        assert case in STUB, case
    assert '"upload_types"' in STUB and '"retention_days": 30' in STUB and '"restorable": false' in STUB


def test_我的里不是md的文件不取不当正文():
    art = decl(IOS[IOS.index("struct CloudArticleView"):], "private func load() async")
    i = art.index("if ref.priv && !CloudMineRules.isMarkdown(ref.path)")
    assert i < art.index("privateText(") and "return" in art[i:art.index("do {")]
    assert 'case "md": return "doc.text"' in decl(CORE, "static func symbol(")


def test_CloudMine不碰令牌存储_不写盘_不写日志():
    mine = CLIENT[CLIENT.index("final class CloudMine"):]
    for bad in ("CloudTokenStore", "UserDefaults", "Bearer", "Authorization", "memoryToken", ".write(to:", "createFile",
                "FileHandle(forWriting", "print(", "NSLog", "Logger("):
        assert bad not in mine, bad
    assert "CloudSession.shared.authed" in mine
    # 换服务器、退出登录：丢掉上一个账号的用量和回收区
    assert "CloudSession.shared.generation" in decl(CLIENT, "private func sync()")


def test_回收区操作_换账号以后旧条目不发请求():
    op = decl(CLIENT, "private func trashOp(")
    i_sync = op.index("sync()")
    i_guard = op.index("guard trash.contains(where: { $0.id == item.id })")
    i_send = op.index("CloudSession.shared.authed(make)")
    assert i_sync < i_guard < i_send


def test_移到回收区_带IfMatch_先核对路径和sha():
    d = decl(CORE, "static func privateDelete(")
    assert 'method: "DELETE", path: "/private/file"' in d
    assert 'spec.headers["If-Match"] = "\\"" + sha + "\\""' in d
    assert "If-None-Match" not in d
    i_guard = d.index("CloudMineRules.canTrash(path)")
    assert i_guard < d.index("CloudMineRules.validSha(sha) else { throw BuildError.badName }") < d.index("try make(")
    # sha 从清单里取，不合规的不收
    shas = decl(CORE, "static func mineShas(")
    assert "CloudPath.valid(p), CloudMineRules.validSha(s)" in shas


def test_移到回收区_只在确认框里调_确认文字按有没有回收区():
    # 手机、Mac：trashFile 只出现在确认框的 destructive 按钮里
    for src in (IOS, MAC_VIEW):
        assert src.count(".trashFile(") == 1
        i = src.index(".trashFile(")
        dialog = src.rindex(".confirmationDialog(", 0, i)
        assert 'Button("移到回收区", role: .destructive)' in src[dialog:i]
        assert "CloudMineRules.trashConfirmText(" in src[i:i + 600]
    text = decl(CORE, "static func trashConfirmText(")
    assert "天内可以在回收区恢复" in text and "caps?.trashDays" in text
    # 没有回收区天数：不说能恢复
    assert text.count("恢复") == 1


def test_移到回收区_换账号不发_出错刷新清单():
    op = decl(CLIENT, "func trashFile(")
    # 确认框打开时的账号跟现在不一样：不删
    assert op.index("guard generation == CloudSession.shared.generation else { return false }") < op.index("sync()")
    assert op.index("sync()") < op.index("guard let sha = shas[path]") < op.index("CloudRequest.privateDelete(")
    assert 'guard deleting == nil, trashBusy == nil, !uploading else { notice = ' in op
    # 只有真删成功才返回 true（Mac 据此关掉右边的阅读区）
    assert op.count("return true") == 1
    assert "case CloudError.api(404, _, _, _)" in op and "case CloudError.api(412, _, _, _)" in op
    assert op.count("treeVersion += 1") == 4      # 没有 sha、成功、404、412 都重取清单
    assert "await loadCaps()" in op               # 成功后刷新用量
    # 换账号时清掉 sha 和提示
    assert "shas = [:]; deleting = nil; notice = nil" in decl(CLIENT, "private func sync(")
    # 两端取清单后都记 sha
    assert "mine.rememberTree(r.body)" in IOS and "CloudMine.shared.rememberTree(r.body)" in MAC_PRIV
    # 确认时带上点菜单那一刻的 generation
    assert "trashFile(f.path, generation: f.generation)" in IOS
    assert "mine.trashFile(path, generation: trashingGen)" in MAC_VIEW and "trashingGen = session.generation" in MAC_VIEW
    # 删除入口只给能删的路径
    assert "canTrash && CloudMineRules.canTrash(n.path)" in IOS and "CloudMineRules.canTrash(n.path)" in MAC_VIEW
    # Mac：删掉的正好开着，关掉阅读区
    assert "model.forget(path: path)" in MAC_VIEW

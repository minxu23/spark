"""Mac App 连 Spark Cloud 第 2 批界面（apps/macos/Sources/Spark/CloudLogic.swift、CloudModel.swift、CloudView.swift）的静态检查，
加一次「本机渲染接口 → 页面里的图片地址 → Swift 的协议处理器检查」的离线对照。
不联网、不碰钥匙串、不碰 ~/.spark 和真实笔记库。"""

import json
import os
import pathlib
import re
import shutil
import subprocess

import pytest

os.environ.setdefault("SPARK_NO_BROWSER", "1")

ROOT = pathlib.Path(__file__).resolve().parent.parent
MAC = ROOT / "apps" / "macos" / "Sources" / "Spark"
SF_SYMBOLS = {"square.grid.2x2", "person.crop.square", "doc.text", "doc.richtext", "chart.bar.doc.horizontal", "dot.radiowaves.up.forward"}
CLOUD_FILES = ["CloudLogic.swift", "CloudModel.swift", "CloudView.swift", "CloudPrivate.swift",
               "CloudNotesLogic.swift", "CloudNotesModel.swift", "CloudNotesView.swift",   # M6：公共文章上的笔记界面
               "CloudAccountLogic.swift", "CloudAccountModel.swift", "CloudAccountView.swift"]   # M7：导出我的数据、注销账号、取消注销


def _code_lines(name):
    out = []
    for n, line in enumerate((MAC / name).read_text(encoding="utf-8").split("\n"), 1):
        if line.strip().startswith("//"):
            continue
        # 去掉行尾注释（字符串里的 // 保留）
        in_str, i = False, 0
        while i < len(line):
            c = line[i]
            if in_str:
                if c == "\\":
                    i += 1
                elif c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif line[i:i + 2] == "//":
                line = line[:i]
                break
            i += 1
        out.append((n, line))
    return out


def _text(name):
    return "\n".join(l for _, l in _code_lines(name))


def _block(text, header):
    i = text.index(header)
    j = text.index("{", i)
    depth = 0
    for k in range(j, len(text)):
        depth += {"{": 1, "}": -1}.get(text[k], 0)
        if depth == 0:
            return text[i:k + 1]
    raise AssertionError(header)


def test_静态_没有http字面量_回环除外():
    for name in CLOUD_FILES:
        for n, line in _code_lines(name):
            for m in re.finditer(r"http://[^\s\"]*", line):
                assert re.match(r"http://(127\.0\.0\.1|localhost|\[::1\])", m.group(0)), f"{name}:{n} {m.group(0)}"


def test_静态_没有域名字面量():
    allowed = re.compile(r"(^|[./@])(example\.(com|org|net)|localhost)$|^127\.0\.0\.1$")
    for name in CLOUD_FILES:
        for n, line in _code_lines(name):
            for lit in re.findall(r'"([^"\n]*)"', re.sub(r"\\\([^)]*\)", "", line)):
                for host in re.findall(r"(?:https?://)?((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})", lit):
                    if re.fullmatch(r"[\w-]+\.(swift|md|json|png|jpg|jpeg|gif|webp|img|txt)", host) or host == "spark.cloud.token":
                        continue
                    if lit in SF_SYMBOLS:
                        continue   # 侧栏行和文件类型图标用的 SF Symbols 名字（明确列出）
                    if "systemName:" in line or "systemImage:" in line or "Image(" in line:
                        continue   # SF Symbols 名字（arrow.clockwise 等）不是域名
                    assert allowed.search(host), f"{name}:{n} 域名字面量：{host}"


def test_静态_令牌只经CloudTokenStore_Mac界面代码不碰钥匙串_不落盘_不写日志():
    for name in CLOUD_FILES:
        t = _text(name)
        assert not re.search(r"\bSecItem\w+\(|\bkSec\w+|Bearer|Authorization|UserDefaults|AppStorage|SceneStorage", t), name
        assert not re.search(r"\.write\(to:|\.write\(contentsOf|createFile|\.moveItem|\.copyItem|OutputStream|FileHandle\(forWriting", t), name
        assert not re.search(r"\b(print|debugPrint|NSLog|os_log|dump)\(|Logger\(|CrashLog", t), name
        assert "CloudTokenStore" not in t, f"{name} 令牌的读写只在 CloudSession / CloudStore 里"
        if name == "CloudPrivate.swift":
            # 只有 CloudRequest.make 的 token: 参数标签，值是 CloudSession.authed 递进来的闭包参数；不读、不存、不拼头
            assert re.sub(r"token: t\b", "", t).lower().count("token") == 0, name
            assert len(re.findall(r"token: t\b", t)) == 2 and "authed" in t
        else:
            assert not re.search(r"\btoken\b", t, re.I) or name == "CloudLogic.swift", name
    # Mac 别的文件不碰云端令牌、不直接读写云端缓存
    for p in MAC.glob("*.swift"):
        if p.name in CLOUD_FILES or p.is_symlink():
            continue
        t = p.read_text(encoding="utf-8")
        assert "CloudTokenStore" not in t and "CloudCache" not in t, p.name
        # FetchWorker.swift：「帮公共订阅补取」的后台循环和传输，经 CloudSession.authed 取令牌，自己不碰令牌
        if p.name not in ("Model.swift", "Views.swift", "SidebarView.swift", "SparkApp.swift", "CommandPaletteView.swift", "FetchWorker.swift"):
            assert not re.search(r"\bCloud(Store|Session|Model|Reader)", t), p.name


def test_静态_CloudSession只在云端界面里用_AppModel启动时不建会话():
    for p in MAC.glob("*.swift"):
        if p.is_symlink() or p.name in ("CloudView.swift", "CloudModel.swift", "CloudPrivate.swift", "FetchWorker.swift"):
            continue
        assert "CloudSession.shared" not in p.read_text(encoding="utf-8"), p.name
    model = (MAC / "Model.swift").read_text(encoding="utf-8")
    assert "let cloud = CloudModel()" in model
    assert "case cloud(tab: String)" in model and 'case .cloud(let tab): return "cloud:" + tab' in model
    assert 'key == "cloud" || key.hasPrefix("cloud:")' in model and "CloudKinds.defaultTab" in model
    init = _block(_text("CloudModel.swift"), "final class CloudModel")
    init = init.split("func rows()")[0]
    # CloudModel 的属性初始化里不碰 CloudSession.shared（只在方法里用）
    assert "CloudSession.shared" not in init.split("func open(")[0]


def test_静态_阅读页WKWebView用不落盘存储_协议处理器处理stop():
    src = _text("CloudModel.swift")
    pane = _block(src, "final class CloudReaderPane")
    assert "config.websiteDataStore = .nonPersistent()" in pane
    assert "WKWebsiteDataStore.default" not in src and "WebPane(" not in src
    assert "config.setURLSchemeHandler(images, forURLScheme: CloudLogic.imageScheme)" in pane
    h = _block(src, "final class CloudImageSchemeHandler")
    stop = _block(h, "func webView(_ webView: WKWebView, stop")
    assert "active[id]?.cancel()" in stop and "active[id] = nil" in stop
    start = _block(h, "func webView(_ webView: WKWebView, start")
    assert "CloudLogic.imageRequest(url)" in start and "status: 404" in start
    assert "!Task.isCancelled, self.active[id] != nil" in start
    # didReceive / didFinish 只在 finish() 一处
    assert len(re.findall(r"\.didFinish\(\)", src)) == 1 and len(re.findall(r"\.didReceive\(", src)) == 2
    assert "CloudStore.shared.image(req.path)" in start


def test_静态_导航策略_默认取消():
    src = _text("CloudModel.swift")
    pane = _block(src, "final class CloudReaderPane")
    d = _block(pane, "func webView(_ webView: WKWebView, decidePolicyFor")
    assert "decisionHandler(.allow)" in d and d.count("decisionHandler(.allow)") == 1
    assert "case .allow: decisionHandler(.allow)" in d and "case .drop: decisionHandler(.cancel)" in d
    assert d.count("decisionHandler(.cancel)") == 2          # drop 和 openExternally 都取消
    assert "decisionHandler(.download)" not in pane
    logic = _text("CloudLogic.swift")
    gate = _block(logic, "struct NavGate")
    assert "guard let url, mainFrame else { return .drop }" in gate
    assert re.search(r"default: return \.drop", gate)
    # 只有一处 .allow 之外的放行判断路径：about:blank、armed 的第一次加载、页内 # 跳转
    assert gate.count("return .allow") == 3
    assert "createWebViewWith" in pane and "-> WKWebView? { nil }" in pane
    assert pane.count("NSWorkspace.shared.open(") == 1


def test_静态_样例库模式不显示云端一节_不建会话():
    side = (MAC / "SidebarView.swift").read_text(encoding="utf-8")
    assert 'Label("云端", systemImage: "cloud")' not in side            # 第一组里旧的一行删掉了
    i = side.index("Section(isExpanded: $cloudOpen)")
    assert "CloudLogic.entryVisible(fixtureOn: Fixture.isOn)" in side[max(0, i - 120):i]
    assert side.index('SidebarSectionHeader(title: "书架"') < i < side.index('SidebarSectionHeader(title: "固定"')   # 紧跟书架
    assert '@AppStorage("ui.cloudSectionOpen") private var cloudOpen = true' in side
    app = (MAC / "SparkApp.swift").read_text(encoding="utf-8")
    j = app.index("model.cloud.rows()")
    assert "CloudLogic.entryVisible(fixtureOn: Fixture.isOn)" in app[max(0, j - 200):j]
    pal = (MAC / "CommandPaletteView.swift").read_text(encoding="utf-8")
    j = pal.index("model.cloud.rows()")
    assert "CloudLogic.entryVisible(fixtureOn: Fixture.isOn)" in pal[max(0, j - 200):j]
    assert "CloudLogic.paletteTitle(row)" in pal and "CloudLogic.paletteTitle(row)" in app
    model = (MAC / "Model.swift").read_text(encoding="utf-8")
    assert "CloudLogic.restore(Place(key: savedRead), fixtureOn: Fixture.isOn)" in model
    logic = _text("CloudLogic.swift")
    assert "static func entryVisible(fixtureOn: Bool) -> Bool { !fixtureOn }" in logic
    # 联网只有渲染（本机）和共用客户端；渲染先过关口
    r = _block(_text("CloudModel.swift"), "enum CloudRender")
    assert r.index("try NetGate.check()") < r.index("URLRequest(")
    assert "SparkServer.baseURL" in r and "SparkServer.session" in r


def test_静态_云端内容不进笔记库_搜索_最新():
    for name in CLOUD_FILES:
        t = _text(name)
        for bad in ["VaultModel", "model.vault", "searchArticles", "loadList", "AppModel", "InspectorView", "marks", "LibraryView"]:
            assert bad not in t, (name, bad)
        assert not re.search(r"(?<!CloudKinds\.)\bitems\b", t), name    # AppModel.items 不碰；CloudKinds.items 是共用的筛选
        assert not re.search(r"(?<![A-Za-z])ReaderPane", t), name
    # 阅读页的路径不进 Model 的 picked / items
    model = _text("CloudModel.swift")
    assert "AppModel.shared" not in model


def test_静态_登录表单_密码不管成败都清空():
    view = _text("CloudView.swift")
    gate = _block(view, "struct CloudGate")
    sub = _block(gate, "private func submit()")
    assert "form.finish(error: failure)" in sub and sub.index("await session.login") < sub.index("form.finish(error: failure)")
    assert "catch is CancellationError" in sub                  # 取消也走到 finish
    assert "PasswordBox(" in gate and "$form.password" in gate
    assert ".onDisappear { form.password = \"\" }" in gate
    logic = _text("CloudLogic.swift")
    fin = _block(logic, "mutating func finish(")
    assert 'password = ""' in fin
    assert "session.setAddress(addr)" in sub and "p.message" in sub


def test_静态_密码框只收英文键盘字符_不转换():
    gate = _block(_text("CloudView.swift"), "struct CloudGate")
    assert "PasswordBox(" in gate and "SecureField" not in gate
    logic = _text("CloudLogic.swift")
    assert "imeWarning" not in logic and "imeWarning" not in gate
    for bad in ["applyingTransform", "fullwidth", "folding(", "halfwidth", "StringTransform"]:
        assert bad not in logic and bad not in gate, bad


def test_静态_登录卡片_钥匙串提示_通知_忘记密码():
    gate = _block(_text("CloudView.swift"), "struct CloudGate")
    assert "session.keychainLocked" in gate and "CloudLogic.keychainLockedHelp" in gate and "session.retryKeychain()" in gate
    # 登录只在内存里时，云端各栏顶上提示退出 App 后要重新登录
    view = (MAC / "CloudView.swift").read_text(encoding="utf-8")
    assert "session.tokenOnlyInMemory" in view and "CloudSession.tokenOnlyInMemoryNotice" in view
    assert "session.notice" in gate
    assert "忘了密码请联系管理员" in gate
    assert "用邀请码注册" in gate and "注册并登录" in gate
    assert "ProgressView()" in gate and ".disabled(" in gate


def test_静态_节标题菜单_订阅目录_账号_更换服务器先确认_退出登录():
    side = (MAC / "SidebarView.swift").read_text(encoding="utf-8")
    h = _block(side, "private struct CloudSectionHeader")
    for need in ["订阅目录…", "账号：", "更换服务器…", "退出登录", "ellipsis", "cloud.confirmChange = true", "cloud.logout()", "有效期到", "服务器："]:
        assert need in h, need
    assert "CloudSession" not in side
    d = _block(_text("CloudView.swift"), "struct CloudDialogs")
    assert "confirmationDialog" in d and "cloud.logout()" in d and "CloudFollowSheet()" in d
    assert "CloudSession.shared.logout()" in _text("CloudModel.swift")
    # 旧的顶部账号菜单和「最新/关注」分段不在了
    view = _text("CloudView.swift")
    assert "person.crop.circle" not in view and "Part." not in view and "followList" not in view


def test_静态_管理关注_下架只能关_失败拨回在CloudStore():
    sheet = _block(_text("CloudView.swift"), "struct CloudFollowSheet")
    assert "if s.removed {" in sheet and "取消关注" in sheet and "on: false" in sheet
    assert "store.setFollow(s.id, on: on)" in sheet and "store.followNote" in sheet


def test_静态_我的_只读_不取图_不缓存_非md不渲染():
    priv = _text("CloudPrivate.swift")
    assert priv.count('method: "GET"') == 2 and "/private/tree" in priv and "/private/file" in priv
    assert not re.search(r'method: "(POST|PUT|DELETE|PATCH)"', priv)
    assert "CloudCache" not in priv and "CloudStore" not in priv
    model = _text("CloudModel.swift")
    assert "reader.show(html: html, images: images)" in model and "(try await CloudPrivate.file(path), false, \"\", false)" in model
    assert "guard enabled, let url" in model
    om = _block(model, "func openMine(path: String)")
    assert om.index("CloudLogic.mineOpen(path)") < om.index("load(")
    assert "CloudRender" not in om and "CloudPrivate" not in om
    view = _text("CloudView.swift")
    assert "CloudLogic.TreeNode.isFile(p, in: nodes)" in view and "model.openMine(path: p)" in view
    assert "CloudLogic.unsupportedFileText" in view


def test_静态_目录在各栏都取_种类栏的最新按栏重跑_存着的栏只在读时回落():
    view = _text("CloudView.swift")
    assert ".task(id: session.generation) { if !store.catalogLoaded { await store.reloadCatalog() } }" in view
    assert '.task(id: "\\(session.generation)|\\(store.latestLoaded)|\\(isKindTab)")' in view
    side = (MAC / "SidebarView.swift").read_text(encoding="utf-8")
    assert "model.cloud.shownTab(tab)" in side
    assert "cloud.shownTab(tab)" in (MAC / "Model.swift").read_text(encoding="utf-8")


def test_静态_没登录_没填地址_都显示登录卡片():
    view = _text("CloudView.swift")
    assert "CloudLogic.stage(hasEndpoint: session.endpoint != nil, loggedIn: session.loggedIn)" in view
    assert "case .gate:\n                CloudGate()" in view


def test_静态_菜单_云端不占新快捷键_刷新走reloadCurrent():
    app = (MAC / "SparkApp.swift").read_text(encoding="utf-8")
    m = re.search(r'Button\(CloudLogic\.paletteTitle\(row\)\)[^\n]*', app)
    assert m and "keyboardShortcut" not in m.group(0)
    assert 'Button("重新载入") { model.reloadCurrent() }.keyboardShortcut("r")' in app
    model = (MAC / "Model.swift").read_text(encoding="utf-8")
    assert "if mode == .read, case .cloud(let tab) = readPlace { cloud.refresh(tab: tab) }" in model


# ---------------------------------------------------------------- 渲染接口 → Swift 协议处理器

ARTICLE = "Spark/信息/某订阅/20261201_文.md"
MARKDOWN = """---
title: 文
url: https://example.com/orig
---
# 文

![甲](attachments/a%20b.png)

![乙](sub/c.jpg)

![越界](../up.png)

![外链](https://example.com/ext.png)

<script>alert(1)</script>

[点我](https://example.com/x) [本机](http://127.0.0.1:8760/x)
"""


def test_渲染页里图片地址是spark_cloud_img_且Swift检查认得(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARK_VAULT", str(tmp_path / "vault"))
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "home"))
    (tmp_path / "vault" / "Spark").mkdir(parents=True)
    (tmp_path / "home").mkdir()
    import spark
    from werkzeug.test import Client
    r = Client(spark.application).post("/read/api/cloud/render", data=json.dumps({"markdown": MARKDOWN, "path": ARTICLE}),
                                       content_type="application/json", headers={"Host": "127.0.0.1:8760"},
                                       environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    srcs = re.findall(r'<img [^>]*src="([^"]*)"', html)
    assert srcs == ["spark-cloud-img:///Spark/%E4%BF%A1%E6%81%AF/%E6%9F%90%E8%AE%A2%E9%98%85/attachments/a%20b.png",
                    "spark-cloud-img:///Spark/%E4%BF%A1%E6%81%AF/%E6%9F%90%E8%AE%A2%E9%98%85/sub/c.jpg"], srcs
    assert "<script>" not in html and "Content-Security-Policy" in html
    assert not (tmp_path / "vault" / "Spark").glob("*") or not list((tmp_path / "vault" / "Spark").glob("*"))   # 没写笔记库
    out = tmp_path / "page.html"
    out.write_text(html, encoding="utf-8")
    if not shutil.which("swift"):
        pytest.skip("没有 swift：只做了页面检查")
    env = dict(os.environ, SPARK_CLOUD_RENDER_HTML=str(out), SPARK_CLOUD_RENDER_PATH=ARTICLE, SPARK_NO_BROWSER="1")
    p = subprocess.run(["swift", "test", "--filter", "CloudRenderPageTests"], cwd=ROOT / "apps" / "macos", env=env,
                       capture_output=True, text=True, timeout=600)
    assert p.returncode == 0, (p.stdout + p.stderr)[-2000:]
    assert "Executed 1 test" in p.stdout + p.stderr and "skipped" not in (p.stdout + p.stderr).lower().split("executed")[-1]


def test_静态_公共文章笔记界面_M6():
    """划线、批注、读后感：只对公共库的条目；页面脚本是随 App 打包的固定文字，不放宽 CSP，文字不进 innerHTML。"""
    model = _text("CloudModel.swift")
    # 只在公共文章 ready 之后取笔记；「我的」里的文件和换文章都先清掉
    assert "if case .pub = target { self.notes.begin(path: path, markdown: text) }" in model
    assert model.count("notes.reset()") >= 3
    assert "CloudNotesScript.library" in _block(model, "final class CloudReaderPane")
    # 导航门没有被改：放行判断的条数不变（见上面的 test_静态_导航策略_默认取消）
    view = _text("CloudView.swift")
    assert "if meta.pub { CloudNotesBar(notes: model.notes) }" in view
    assert "if model.meta?.pub == true { CloudNotesDock(notes: model.notes) }" in view
    # 脚本：不用 innerHTML 一类，提示条用 textContent，样式用构造的样式表
    js = _text("CloudNotesScript.swift")
    for bad in ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "fetch(", "XMLHttpRequest", "WebSocket", "sendBeacon"]:
        assert bad not in js, bad
    assert "textContent" in js and "adoptedStyleSheets" in js and "CSS.highlights" in js
    # 只认固定的几个函数名；参数走 JSON 转义
    assert 'contains(fn)' in js and "jsonLiteral" in js
    # 新文件不碰令牌、不读写钥匙串；日志不写笔记原文
    for name in ["CloudNotesLogic.swift", "CloudNotesModel.swift", "CloudNotesView.swift", "CloudNotesScript.swift"]:
        t = _text(name)
        assert not re.search(r"\b(print|debugPrint|NSLog|os_log|dump)\(|Logger\(", t), name
        assert "CloudSession" not in t and "CloudTokenStore" not in t, name
    # 设置：「···」菜单里的开关，服务器不支持时不显示
    side = (MAC / "SidebarView.swift").read_text(encoding="utf-8")
    assert "CloudSocialToggle(social: cloud.social)" in side
    assert "计入「N 人划过」" in (MAC / "CloudNotesLogic.swift").read_text(encoding="utf-8")
    # 昵称：公开要先有昵称，沿用 CloudNicknameSheet，关掉后重试一次
    assert "onDismiss: { cloud.notes.nicknameSheetClosed() }) { CloudNicknameSheet() }" in view
    # 不做批 8 的整篇替换划线（PUT /public-notes/highlights）
    for name in ["CloudNotesModel.swift", "CloudNotesView.swift", "CloudNotesLogic.swift"]:
        assert "public-notes/highlights" not in _text(name) and "replaceHighlights" not in _text(name), name


def test_静态_账号导出和注销界面_M7():
    """云端页在注销中换成注销中页；保存位置的文件操作只在 ExportSaver.swift；详细的接线检查在 tests/test_cloud_account_client.py。"""
    view = _text("CloudView.swift")
    assert "case .content where session.closing != nil:" in view
    assert "CloudClosingPage(model: model, closing: c)" in view
    # 退出登录、换服务器时丢掉没做完的导出和表单
    model = _text("CloudModel.swift")
    assert "accountFlow.sessionChanged()" in _block(model, "func logout()")
    assert "model.accountFlow.sessionChanged()" in view
    # 文件操作（移动 zip）只在 ExportSaver.swift，它不碰会话和令牌
    saver = _text("ExportSaver.swift")
    assert "moveItem" in saver and "NSSavePanel()" in saver
    assert not re.search(r"Cloud(Store|Session|Model|Reader)|Bearer|SecItem", saver)
    # 菜单：注销中时订阅目录、昵称、开关都不可用（它们会发被拒的请求）
    side = (MAC / "SidebarView.swift").read_text(encoding="utf-8")
    assert "CloudAccountLogic.menu(loggedIn: a.loggedIn, closing: closing, exporting: cloud.accountFlow.exporting)" in side
    assert "if menu.others { CloudSocialToggle(social: cloud.social) }" in side
    assert 'Button("订阅目录…") { cloud.showFollows = true }.disabled(!menu.others)' in side

import SwiftUI

/// 「···」菜单挂的三个框：注销表单（带确认框）、取消注销表单、导出进度。挂在侧栏上，注销中页的按钮也用它们
struct CloudAccountDialogs: ViewModifier {
    @ObservedObject var flow: CloudAccountModel

    func body(content: Content) -> some View {
        content
            .sheet(isPresented: Binding(get: { flow.showClose }, set: { if !$0 { flow.dismissClose() } })) { CloudCloseSheet(flow: flow) }
            .sheet(isPresented: Binding(get: { flow.showCancel }, set: { if !$0 { flow.dismissCancel() } })) { CloudCancelClosingSheet(flow: flow) }
            .sheet(isPresented: Binding(get: { flow.export.sheetShown }, set: { if !$0 { flow.dismissExport() } })) { CloudExportSheet(flow: flow) }
    }
}

/// 注销账号：写明三点，输密码，点「申请注销」后再弹一次确认
struct CloudCloseSheet: View {
    @ObservedObject var flow: CloudAccountModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(CloudAccountLogic.closeTitle).font(.headline)
            VStack(alignment: .leading, spacing: 6) {
                ForEach(CloudAccountLogic.closeNotice, id: \.self) { Text($0) }
            }
            .font(.callout).foregroundStyle(SparkTheme.inkSecondary)
            .fixedSize(horizontal: false, vertical: true)
            Text(CloudAccountLogic.exportAdvice).font(.callout).foregroundStyle(SparkTheme.statusWarn)
                .fixedSize(horizontal: false, vertical: true)
            // 跟登录、保险箱同一个密码框：只收英文键盘字符
            PasswordBox(placeholder: CloudAccountLogic.passwordPlaceholder, text: $flow.closeForm.password, onSubmit: flow.askCloseConfirm)
            if let e = flow.closeForm.error { Text(e).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true) }
            HStack {
                if flow.closeForm.busy { ProgressView().controlSize(.small) }
                Spacer()
                Button("取消") { flow.dismissClose() }.keyboardShortcut(.cancelAction).disabled(flow.closeForm.busy)
                Button(CloudAccountLogic.closeButton) { flow.askCloseConfirm() }
                    .disabled(!flow.closeForm.canSubmit)
            }
        }
        .padding(20)
        .frame(width: 400)
        .confirmationDialog(CloudAccountLogic.confirmTitle, isPresented: $flow.showCloseConfirm, titleVisibility: .visible) {
            Button(CloudAccountLogic.confirmButton, role: .destructive) { Task { await flow.submitClose() } }
        } message: {
            Text(CloudAccountLogic.confirmMessage)
        }
        .onDisappear { flow.closeForm.password = "" }
    }
}

/// 取消注销：输密码
struct CloudCancelClosingSheet: View {
    @ObservedObject var flow: CloudAccountModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(CloudAccountLogic.cancelTitle).font(.headline)
            Text(CloudAccountLogic.cancelNotice).font(.callout).foregroundStyle(SparkTheme.inkSecondary)
                .fixedSize(horizontal: false, vertical: true)
            PasswordBox(placeholder: CloudAccountLogic.passwordPlaceholder, text: $flow.cancelForm.password) { Task { await flow.submitCancel() } }
            if let e = flow.cancelForm.error { Text(e).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true) }
            HStack {
                if flow.cancelForm.busy { ProgressView().controlSize(.small) }
                Spacer()
                Button("关闭") { flow.dismissCancel() }.keyboardShortcut(.cancelAction).disabled(flow.cancelForm.busy)
                Button(CloudAccountLogic.cancelTitle) { Task { await flow.submitCancel() } }
                    .keyboardShortcut(.defaultAction).disabled(!flow.cancelForm.canSubmit)
            }
        }
        .padding(20)
        .frame(width: 400)
        .onDisappear { flow.cancelForm.password = "" }
    }
}

/// 导出进度：下载中显示已下载的大小和「取消」；完成、失败各一句话
struct CloudExportSheet: View {
    @ObservedObject var flow: CloudAccountModel

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("导出我的数据").font(.headline)
            switch flow.export {
            case .downloading(let n):
                ProgressView().progressViewStyle(.linear)
                Text(CloudAccountLogic.progressText(bytes: n)).font(.callout).foregroundStyle(SparkTheme.inkSecondary).monospacedDigit()
                HStack { Spacer(); Button("取消") { flow.cancelExport() }.keyboardShortcut(.cancelAction) }
            case .done(let name):
                Text("已保存：\(name)").font(.callout).fixedSize(horizontal: false, vertical: true)
                HStack { Spacer(); Button("完成") { flow.dismissExport() }.keyboardShortcut(.defaultAction) }
            case .failed(let text):
                Text(text).font(.callout).foregroundStyle(.red).fixedSize(horizontal: false, vertical: true)
                HStack { Spacer(); Button("关闭") { flow.dismissExport() }.keyboardShortcut(.defaultAction) }
            case .idle, .choosing:
                EmptyView()
            }
        }
        .padding(20)
        .frame(width: 360)
    }
}

/// 注销中页：账号在注销中时，云端页整个换成这一页。只放导出、取消注销、退出登录；不发别的请求
struct CloudClosingPage: View {
    @ObservedObject var model: CloudModel
    let closing: CloudClosing

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 10) {
                Image(systemName: "hourglass").font(.system(size: 20, weight: .medium)).foregroundStyle(SparkTheme.statusWarn)
                Text(CloudAccountLogic.closingTitle).font(.title3.weight(.semibold))
            }
            VStack(alignment: .leading, spacing: 6) {
                ForEach(CloudAccountLogic.closingLines(closing), id: \.self) { Text($0) }
            }
            .foregroundStyle(SparkTheme.inkSecondary).fixedSize(horizontal: false, vertical: true)
            HStack {
                Button("导出数据") { model.accountFlow.startExport() }.disabled(model.accountFlow.exporting)
                Button(CloudAccountLogic.cancelTitle) { model.accountFlow.openCancel() }.keyboardShortcut(.defaultAction)
                Spacer()
                Button("退出登录") { model.logout() }.buttonStyle(.borderless)
            }
        }
        .padding(24)
        .frame(width: 440)
        .background(SparkTheme.bgElevated, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 12, style: .continuous).stroke(SparkTheme.borderHairline, lineWidth: 1))
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

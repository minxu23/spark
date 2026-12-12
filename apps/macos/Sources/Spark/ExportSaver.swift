import AppKit
import UniformTypeIdentifiers

/// 「导出我的数据」的保存位置：保存面板、把临时文件移过去、在访达里显示。
/// zip 只写到用户选的位置；放不了时临时文件还在，由调用的人删。不写日志，不记文件名和内容
@MainActor
struct LiveExportDestination: ExportDestination {
    func chooseDestination(suggested: String) async -> URL? {
        let panel = NSSavePanel()
        panel.title = "导出我的数据"
        panel.nameFieldStringValue = suggested
        panel.allowedContentTypes = [.zip]
        panel.canCreateDirectories = true
        panel.isExtensionHidden = false
        if let win = NSApp.keyWindow ?? NSApp.mainWindow {
            return await withCheckedContinuation { c in
                panel.beginSheetModal(for: win) { r in c.resume(returning: r == .OK ? panel.url : nil) }
            }
        }
        return panel.runModal() == .OK ? panel.url : nil
    }

    func place(_ temp: URL, at dest: URL) throws {
        let fm = FileManager.default
        if fm.fileExists(atPath: dest.path) {
            _ = try fm.replaceItemAt(dest, withItemAt: temp)
        } else {
            try fm.moveItem(at: temp, to: dest)
        }
    }

    func discard(_ temp: URL) { try? FileManager.default.removeItem(at: temp) }

    func reveal(_ dest: URL) { NSWorkspace.shared.activateFileViewerSelecting([dest]) }
}

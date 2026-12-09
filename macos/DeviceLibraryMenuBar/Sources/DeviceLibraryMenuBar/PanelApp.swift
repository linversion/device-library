import AppKit
import SwiftUI

@MainActor
final class PanelApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let model = DeviceViewModel(client: .live())
    private let connection = PanelConnection<PanelEvent, PanelUpdate>(input: .standardInput, output: .standardInput)
    private let anchor: NSRect
    private let screenFrame: NSRect
    private var panel: NSPanel?
    private var refreshPending = false

    init(anchor: NSRect, screenFrame: NSRect) {
        self.anchor = anchor
        self.screenFrame = screenFrame
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // stdout is a private unlinked session file inherited from the icon.
        // Restore the last good rows for immediate reopen, including during an outage.
        let cache = FileHandle.standardOutput
        if (try? cache.seek(toOffset: 0)) != nil, let data = try? cache.readToEnd(),
           let state = try? JSONDecoder().decode(PanelState.self, from: data) {
            model.display(state)
        }
        showPanel()
        connection.receive({ [weak self] update in
            guard let self else { return }
            switch update.action {
            case "refresh": Task { await self.refresh() }
            case "actions": self.model.updateActions(update.messages ?? [:], busy: update.busy ?? [])
            case "close": NSApp.terminate(nil)
            default: break
            }
        }, ended: { NSApp.terminate(nil) })
    }

    private func perform(_ action: PanelAction) {
        switch action {
        case .release(let id): connection.send(PanelEvent(action: "release", id: id))
        case .refresh: Task { await refresh() }
        case .setup: connection.send(PanelEvent(action: "setup"))
        case .quit: connection.send(PanelEvent(action: "quit"))
        }
    }

    private func refresh() async {
        if model.isRefreshing { refreshPending = true; return }
        repeat {
            refreshPending = false
            await model.refresh()
        } while refreshPending
        let status = model.menuStatus
        connection.send(PanelEvent(action: "status", status: status))
        let cache = FileHandle.standardOutput
        if let bytes = try? JSONEncoder().encode(model.panelState) {
            do {
                try cache.seek(toOffset: 0)
                try cache.write(contentsOf: bytes)
                try cache.truncate(atOffset: UInt64(bytes.count))
            } catch { /* A fresh snapshot is still available from the coordinator. */ }
        }
    }

    private func showPanel() {
        let top = min(anchor.minY - 2, screenFrame.maxY)
        let availableHeight = top - screenFrame.minY
        guard availableHeight > 0 else { NSApp.terminate(nil); return }
        let hosting = NSHostingView(rootView: MenuContentView(model: model, maximumHeight: availableHeight,
                                                             perform: { [weak self] in self?.perform($0) }))
        let size = hosting.fittingSize
        let panel = DevicePanel(contentRect: NSRect(origin: .zero, size: size),
                                styleMask: [.borderless], backing: .buffered, defer: false)
        self.panel = panel
        panel.isReleasedWhenClosed = false
        panel.title = L10n.text("Device Library")
        panel.delegate = self
        panel.level = .popUpMenu
        panel.backgroundColor = .clear
        panel.isOpaque = false
        panel.hasShadow = true
        hosting.wantsLayer = true
        hosting.layer?.cornerRadius = 12
        hosting.layer?.masksToBounds = true
        panel.contentView = hosting

        let rect = anchor
        let screen = screenFrame
        let x = min(max(screen.minX, rect.midX - size.width / 2), screen.maxX - size.width)
        panel.setFrameTopLeftPoint(NSPoint(x: x, y: top))
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    func windowDidResignKey(_ notification: Notification) {
        // A press on our status item is already handled by the resident process.
        if NSEvent.pressedMouseButtons != 0 && anchor.contains(NSEvent.mouseLocation) { return }
        panel?.close()
    }

    func windowWillClose(_ notification: Notification) { NSApp.terminate(nil) }
}

private final class DevicePanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override func cancelOperation(_ sender: Any?) { close() }
}

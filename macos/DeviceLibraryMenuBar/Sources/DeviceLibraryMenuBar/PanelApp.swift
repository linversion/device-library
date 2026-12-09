import AppKit
import SwiftUI

@MainActor
final class PanelApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let model = DeviceViewModel(client: .live())
    private let connection = PanelConnection<PanelAction, PanelUpdate>(input: .standardInput, output: .standardOutput)
    private let anchor: NSRect
    private let screenFrame: NSRect
    private var panel: NSPanel?

    init(anchor: NSRect, screenFrame: NSRect) {
        self.anchor = anchor
        self.screenFrame = screenFrame
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        connection.receive({ [weak self] update in
            guard let self else { return }
            switch update {
            case .display(let state):
                self.model.display(state)
                if self.panel == nil { self.showPanel() }
            case .close:
                NSApp.terminate(nil)
            }
        }, ended: { NSApp.terminate(nil) })
    }

    private func showPanel() {
        let hosting = NSHostingView(rootView: MenuContentView(model: model, perform: { [weak self] in self?.connection.send($0) }))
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
        panel.setFrameTopLeftPoint(NSPoint(x: x, y: rect.minY - 2))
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

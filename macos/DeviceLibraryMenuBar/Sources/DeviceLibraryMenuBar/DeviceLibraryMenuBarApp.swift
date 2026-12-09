import AppKit
import Combine
import DeviceLibraryCore
import SwiftUI

@main
@MainActor
final class DeviceLibraryMenuBarApp: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private var statusItem: NSStatusItem!
    private lazy var model = DeviceViewModel(client: .live())
    private var statusObservation: AnyCancellable?
    private var panel: NSPanel?

    static func main() {
        let app = NSApplication.shared
        let delegate = DeviceLibraryMenuBarApp()
        app.setActivationPolicy(.accessory)
        app.delegate = delegate
        withExtendedLifetime(delegate) { app.run() }
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        statusItem.button?.target = self
        statusItem.button?.action = #selector(togglePanel)
        updateIcon("square.on.square")
    }

    private func updateIcon(_ symbol: String) {
        let button = statusItem.button
        guard button?.image?.name() != symbol else { return }
        button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: L10n.text("Device Library"))
    }

    @objc private func togglePanel() {
        if let panel {
            panel.close()
            return
        }
        guard let button = statusItem.button, let anchor = button.window else { return }
        if statusObservation == nil {
            statusObservation = model.objectWillChange
                .receive(on: RunLoop.main)
                .sink { [weak self] _ in
                    guard let self else { return }
                    self.updateIcon(self.model.menuBarSymbol)
                }
        }
        // Create the hosting tree only for the lifetime of an open panel.
        let hosting = NSHostingView(rootView: MenuContentView(model: model))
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

        let rect = anchor.convertToScreen(button.convert(button.bounds, to: nil))
        let screen = anchor.screen?.visibleFrame ?? rect
        let x = min(max(screen.minX, rect.midX - size.width / 2), screen.maxX - size.width)
        panel.setFrameTopLeftPoint(NSPoint(x: x, y: rect.minY - 2))
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
    }

    func windowDidResignKey(_ notification: Notification) {
        panel?.close()
    }

    func windowWillClose(_ notification: Notification) {
        panel?.delegate = nil
        panel = nil
    }
}

private final class DevicePanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override func cancelOperation(_ sender: Any?) { close() }
}

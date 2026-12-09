import AppKit
import Combine
import DeviceLibraryCore

@main
@MainActor
final class DeviceLibraryMenuBarApp: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private lazy var model = DeviceViewModel(client: .live())
    private var observation: AnyCancellable?
    private var displayedSymbol: String?
    private var process: Process?
    private var connection: PanelConnection<PanelUpdate, PanelAction>?
    private var closing = false
    private var reopen = false
    private var updateScheduled = false

    static func main() {
        let app = NSApplication.shared
        let args = CommandLine.arguments
        let delegate: NSApplicationDelegate
        if args.count >= 4 && args[1] == "--panel" {
            delegate = PanelApp(anchor: NSRectFromString(args[2]), screenFrame: NSRectFromString(args[3]))
        } else {
            delegate = DeviceLibraryMenuBarApp()
        }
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
        guard displayedSymbol != symbol, let button = statusItem.button,
              let image = NSImage(systemSymbolName: symbol, accessibilityDescription: L10n.text("Device Library")) else { return }
        button.image = image
        displayedSymbol = symbol
    }

    private func scheduleUpdate() {
        guard !updateScheduled else { return }
        updateScheduled = true
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.updateScheduled = false
            self.updateIcon(self.model.menuBarSymbol)
            self.connection?.send(.display(self.model.panelState))
        }
    }

    @objc private func togglePanel() {
        if let connection {
            if closing { reopen.toggle(); return }
            closing = true
            connection.send(.close)
            return
        }
        guard let button = statusItem.button, let window = button.window,
              let executable = Bundle.main.executableURL else { return }
        let rect = window.convertToScreen(button.convert(button.bounds, to: nil))
        let child = Process()
        let toPanel = Pipe(), toHost = Pipe()
        child.executableURL = executable
        child.arguments = ["--panel", NSStringFromRect(rect), NSStringFromRect(window.screen?.visibleFrame ?? rect)]
        child.arguments?.append(contentsOf: CommandLine.arguments.dropFirst())
        child.standardInput = toPanel
        child.standardOutput = toHost
        do { try child.run() } catch { NSLog("Unable to open device panel: %@", error.localizedDescription); return }
        toPanel.fileHandleForReading.closeFile()
        toHost.fileHandleForWriting.closeFile()
        let link = PanelConnection<PanelUpdate, PanelAction>(input: toHost.fileHandleForReading, output: toPanel.fileHandleForWriting)
        process = child
        connection = link
        link.receive({ [weak self] action in
            guard let self else { return }
            switch action {
            case .refresh: Task { await self.model.refresh() }
            case .release(let id):
                if let device = self.model.visibleDevices.first(where: { $0.id == id }) {
                    Task { await self.model.reconcile(device) }
                }
            case .quit: NSApp.terminate(nil)
            }
        }, ended: { [weak self] in
            guard let self else { return }
            self.process = nil
            self.connection = nil
            self.closing = false
            if self.reopen {
                self.reopen = false
                self.togglePanel()
            }
        })
        if observation == nil {
            observation = model.objectWillChange.sink { [weak self] in self?.scheduleUpdate() }
            model.start()
        }
        link.send(.display(model.panelState))
    }
}

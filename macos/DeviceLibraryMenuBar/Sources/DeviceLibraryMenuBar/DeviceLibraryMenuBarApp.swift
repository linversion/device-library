import AppKit
import SwiftUI
import DeviceLibraryCore

@main
struct DeviceLibraryMenuBarApp: App {
    @StateObject private var model = DeviceViewModel(client: .live())

    init() {
        // Menu-bar-only app: no Dock icon, no regular activation.
        NSApplication.shared.setActivationPolicy(.accessory)
    }

    var body: some Scene {
        MenuBarExtra {
            MenuContentView(model: model)
        } label: {
            Image(systemName: model.menuBarSymbol)
                .symbolRenderingMode(.monochrome)
        }
        .menuBarExtraStyle(.window)
    }
}

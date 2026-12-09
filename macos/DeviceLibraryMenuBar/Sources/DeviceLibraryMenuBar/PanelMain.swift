import AppKit
import DeviceLibraryCore

@main
@MainActor
enum PanelMain {
    static func main() async {
        let args = CommandLine.arguments
        switch args.dropFirst().first {
        case "--setup":
            let app = NSApplication.shared
            let delegate = SetupWindow()
            app.setActivationPolicy(.regular)
            app.delegate = delegate
            withExtendedLifetime(delegate) { app.run() }
        case "--panel" where args.count >= 4:
            let app = NSApplication.shared
            let delegate = PanelApp(anchor: NSRectFromString(args[2]), screenFrame: NSRectFromString(args[3]))
            app.setActivationPolicy(.accessory)
            app.delegate = delegate
            withExtendedLifetime(delegate) { app.run() }
        case "--release" where args.count >= 3:
            let message = await DeviceViewModel(client: .live()).release(id: args[2])
            if let data = try? JSONEncoder().encode(message) { FileHandle.standardOutput.write(data) }
        case "--legacy-status":
            let model = DeviceViewModel(client: .live())
            await model.refresh()
            let status = model.menuStatus
            print("{\"status\":\"\(status)\"}")
        default:
            // Replace the Swift launcher so its frameworks leave the resident process.
            guard let entry = Bundle.main.executableURL else { exit(2) }
            let icon = entry.deletingLastPathComponent().appendingPathComponent("DeviceLibraryStatusItem")
            let arguments = [icon.path, entry.path] + args.dropFirst()
            let argv = arguments.map { strdup($0) } + [nil]
            argv.withUnsafeBufferPointer { _ = execv(icon.path, $0.baseAddress!) }
            perror("launch DeviceLibraryStatusItem")
            exit(2)
        }
    }
}

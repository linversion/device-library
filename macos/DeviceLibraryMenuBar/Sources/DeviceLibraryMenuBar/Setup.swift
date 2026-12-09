import AppKit
import SwiftUI
import DeviceLibraryCore

// Select the property wrapper when building with the standalone Command Line Tools SDK.
typealias ViewState<Value> = SwiftUI.State<Value>

struct Candidate: Decodable, Identifiable {
    let kind: String
    let alias: String
    let spec: [String: JSONValue]
    var id: String {
        if kind == "remote-emulator" {
            return (spec["host_identity"]?.stringValue ?? "") + "/" + (spec["avd_identity"]?.stringValue ?? alias)
        }
        return spec[kind == "physical" ? "hardware_serial" : "avd_path"]?.stringValue ?? alias
    }
}
struct Scan: Decodable { let devices: [Candidate]; let notices: [String] }
struct Envelope<T: Decodable>: Decodable { let result: T }
struct SetupFailure: LocalizedError {
    let errorDescription: String?
    init(_ text: String) { errorDescription = text }
}

struct SetupClient {
    let cli = DeviceLibraryClient.live()
    let home = URL(fileURLWithPath: ProcessInfo.processInfo.environment["HOME"] ?? NSHomeDirectory())
    let runner = ProcessCommandRunner(timeout: 120)

    func run(_ path: String, _ args: [String]) throws -> Data {
        let output = try runner.run(executable: path, arguments: args)
        guard output.exitCode == 0 else {
            let error = (try? JSONSerialization.jsonObject(with: output.stdout)) as? [String: Any]
            let detail = String(decoding: output.stderr, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            throw SetupFailure(error?["reason"] as? String ?? (detail.isEmpty ? path : detail))
        }
        return output.stdout
    }

    func load() throws -> (Scan, Set<String>) {
        let entry = URL(fileURLWithPath: cli.cliPath).deletingLastPathComponent().appendingPathComponent("setup-service")
        if FileManager.default.isExecutableFile(atPath: entry.path) {
            _ = try run(entry.path, [])
        }
        let existing = try cli.devices().devices.filter { $0.state != "retired" }
        let ids = existing.map { Candidate(kind: $0.kind, alias: $0.alias, spec: $0.spec ?? [:]).id }
        let scan = try JSONDecoder().decode(Envelope<Scan>.self, from: run(cli.cliPath, ["discover"])).result
        return (scan, Set(ids))
    }

    func add(_ item: Candidate) throws {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try JSONEncoder().encode(item.spec).write(to: file, options: .withoutOverwriting)
        defer { try? FileManager.default.removeItem(at: file) }
        _ = try run(cli.cliPath, ["--credential-file", home.appendingPathComponent(".device-library-runtime/operator.credential").path,
                                  "devices","register","--kind",item.kind,"--alias",item.alias,"--spec-file",file.path])
    }

    var hasAndroidCLI: Bool {
        (ProcessInfo.processInfo.environment["PATH"] ?? "").components(separatedBy: ":").contains {
            FileManager.default.isExecutableFile(atPath: $0 + "/android")
        }
    }

    func installAndroidCLI() async throws {
        #if arch(arm64)
        let platform = "darwin_arm64"
        #else
        let platform = "darwin_x86_64"
        #endif
        let url = URL(string: "https://dl.google.com/android/cli/latest/\(platform)/android")!
        let (temp, response) = try await URLSession.shared.download(from: url)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw SetupFailure(L10n.text("Download failed")) }
        let dir = home.appendingPathComponent(".local/bin")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: temp.path)
        try FileManager.default.moveItem(at: temp, to: dir.appendingPathComponent("android"))
    }
}

@MainActor
private final class SetupModel: ObservableObject {
    @Published var items: [Candidate] = []
    @Published var added: Set<String> = []
    @Published var notices: [String] = []
    @Published var busy = false
    @Published var ready = false
    @Published var error = ""
    @Published var missingTool = false
    let client = SetupClient()

    func refresh(adding item: Candidate? = nil, installTool: Bool = false) {
        guard !busy else { return }
        busy = true
        error = ""
        Task {
            defer { busy = false }
            do {
                if installTool { try await client.installAndroidCLI() }
                let result = try await Task.detached { [client] in
                    if let item { try client.add(item) }
                    return try client.load()
                }.value
                items = result.0.devices
                notices = result.0.notices
                added = result.1
                missingTool = !client.hasAndroidCLI
                ready = true
            } catch { self.error = error.localizedDescription }
        }
    }

    func finish() {
        do {
            let file = client.home.appendingPathComponent(".device-library-runtime/setup-complete")
            try Data().write(to: file, options: .atomic)
            NSApp.terminate(nil)
        } catch { self.error = error.localizedDescription }
    }
}

private struct SetupView: View {
    @StateObject private var model = SetupModel()
    @ViewState private var remote = false
    var body: some View {
        Group {
            if remote {
                RemoteSetupView(client: model.client) { remote = false }
            } else {
                local
            }
        }
    }
    private var local: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(L10n.text("Add devices")).font(.title.bold())
            Text(L10n.text("Connect a USB device with USB debugging enabled, or choose an existing Android Studio virtual device.")).foregroundStyle(.secondary)
            List(model.items) { item in
                HStack {
                    Image(systemName: item.kind == "physical" ? "iphone" : "square.stack")
                    VStack(alignment: .leading) {
                        Text(item.alias)
                        Text(item.id).font(.caption).foregroundStyle(.secondary).lineLimit(1).truncationMode(.middle)
                    }
                    Spacer()
                    if model.added.contains(item.id) {
                        Label(L10n.text("Added"), systemImage: "checkmark").foregroundStyle(.secondary)
                    } else {
                        Button(L10n.text("Add")) { model.refresh(adding: item) }.disabled(model.busy)
                    }
                }.padding(.vertical, 3)
            }
            if model.items.isEmpty && !model.busy && model.ready { Text(L10n.text("No local devices found.")) }
            ScrollView {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(model.notices, id: \.self) { notice in
                        Text(verbatim: Self.notice(notice)).font(.callout)
                    }
                    if model.notices.contains("adb_unavailable") || model.notices.contains("emulator_sdk_missing") {
                        Link(L10n.text("Open Android Studio SDK setup"), destination: URL(string: "https://developer.android.com/studio/intro/update#sdk-manager")!)
                    }
                    if model.missingTool {
                        Button(L10n.text("Download Android CLI from Google")) { model.refresh(installTool: true) }.disabled(model.busy)
                    }
                    if !model.error.isEmpty { Text(model.error).foregroundStyle(.red).textSelection(.enabled) }
                }.frame(maxWidth: .infinity, alignment: .leading)
            }.frame(maxHeight: model.notices.isEmpty && model.error.isEmpty && !model.missingTool ? 0 : 92)
            HStack {
                Button(L10n.text("Scan again")) { model.refresh() }.disabled(model.busy)
                Button(L10n.text("Add remote Mac")) { remote = true }.disabled(model.busy || !model.ready)
                if model.busy { ProgressView().controlSize(.small) }
                Spacer()
                Button(L10n.text("Done")) { model.finish() }.disabled(model.busy || !model.ready)
            }
        }.padding(22).frame(minWidth: 510, minHeight: 380).onAppear { model.refresh() }
    }
    static func notice(_ raw: String) -> String {
        let parts = raw.components(separatedBy: ": ")
        let messages = ["adb_unavailable":"Install Android SDK Platform-Tools in Android Studio, then scan again.",
                        "emulator_sdk_missing":"Install Android Emulator in Android Studio, then scan again.",
                        "unauthorized":"Unlock the phone and allow USB debugging", "offline":"Device offline",
                        "invalid_avd":"Cannot verify AVD descriptor", "identity_unavailable":"Cannot verify device identity"]
        return ([L10n.text(messages[parts[0]] ?? parts[0])] + parts.dropFirst()).joined(separator: " · ")
    }
}

@MainActor
final class SetupWindow: NSObject, NSApplicationDelegate {
    private var window: NSWindow?
    func applicationDidFinishLaunching(_ notification: Notification) {
        let window = NSWindow(contentRect: NSRect(x: 0,y: 0,width: 580,height: 470), styleMask: [.titled,.closable,.resizable], backing: .buffered, defer: false)
        window.title = L10n.text("Device Library")
        window.isReleasedWhenClosed = false
        window.contentView = NSHostingView(rootView: SetupView())
        self.window = window
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
}

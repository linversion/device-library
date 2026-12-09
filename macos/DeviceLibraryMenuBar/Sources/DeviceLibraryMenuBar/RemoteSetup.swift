import AppKit
import SwiftUI

private struct HostKey: Decodable {
    let ssh_target: String
    let host_key: String
    let host_identity: String
}

private enum RemoteStep { case address, confirm, devices }

struct RemoteSetupView: View {
    let client: SetupClient
    let back: () -> Void
    @ViewState private var target = ""
    @ViewState private var pinsLoaded = false
    @ViewState private var saved = [String: HostKey]()
    @ViewState private var key: HostKey?
    @ViewState private var step = RemoteStep.address
    @ViewState private var devices = [Candidate]()
    @ViewState private var added = Set<String>()
    @ViewState private var error = ""
    @ViewState private var busy = false
    @ViewState private var pairing = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text(L10n.text("Add remote Mac")).font(.title.bold())
            switch step {
            case .address:
                Text(L10n.text("Enable Remote Login on the Mac running the emulator. Enter its SSH account and address, or an SSH alias."))
                TextField("user@mac.local", text: $target).textFieldStyle(.roundedBorder)
                if !saved.isEmpty {
                    Menu(L10n.text("Previously added Macs")) {
                        ForEach(saved.keys.sorted(), id: \.self) { host in Button(host) { target = host } }
                    }
                }
                Button(L10n.text("Check host")) { check() }
                    .disabled(target.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || busy || !pinsLoaded)
            case .confirm:
                if let key {
                    Text(key.ssh_target).font(.headline)
                    Text(L10n.text("Compare this fingerprint with the one in SSH setup on the remote Mac."))
                    Text(key.host_identity).font(.system(.body, design: .monospaced)).textSelection(.enabled)
                    Button(L10n.text("Trust and connect")) { scan(key) }.disabled(busy)
                }
            case .devices:
                Text(key?.ssh_target ?? "").font(.headline)
                if devices.isEmpty {
                    Text(L10n.text("Start an Android emulator on the remote Mac, then scan again."))
                } else {
                    List(devices) { device in
                        HStack {
                            Image(systemName: "rectangle.connected.to.line.below")
                            Text(device.alias)
                            Spacer()
                            if added.contains(device.id) {
                                Label(L10n.text("Added"), systemImage: "checkmark")
                            } else {
                                Button(L10n.text("Add")) { register(device) }
                                    .accessibilityIdentifier("add-remote-" + device.alias)
                                    .disabled(busy)
                            }
                        }
                    }
                }
                Button(L10n.text("Scan again")) { if let key { scan(key) } }.disabled(busy)
            }
            if !error.isEmpty { Text(error).foregroundStyle(.red).textSelection(.enabled) }
            if busy { ProgressView().controlSize(.small) }
            Spacer()
            HStack {
                Button(L10n.text("SSH setup")) { pairing = true }
                Spacer()
                Button(L10n.text("Back")) {
                    if step == .address { back() } else { step = .address; error = "" }
                }.disabled(busy)
                if step == .devices {
                    Button(L10n.text("Done")) { back() }.disabled(busy)
                }
            }
        }
        .padding(22).frame(minWidth: 510, minHeight: 380)
        .sheet(isPresented: $pairing) { SSHPairingView(client: client) }
        .task {
            do {
                let existing = try await Task.detached { [client] in try client.cli.devices().devices }.value
                for device in existing where device.kind == "remote-emulator" && device.state != "retired" {
                    guard let spec = device.spec, let target = spec["ssh_target"]?.stringValue,
                          let key = spec["host_key"]?.stringValue, let pin = spec["host_identity"]?.stringValue else { continue }
                    saved[target] = HostKey(ssh_target: target, host_key: key, host_identity: pin)
                    added.insert(Candidate(kind: device.kind, alias: device.alias, spec: spec).id)
                }
                pinsLoaded = true
            } catch { self.error = error.localizedDescription }
        }
    }

    private func perform(_ work: @escaping @MainActor () async throws -> Void) {
        guard !busy else { return }
        busy = true
        error = ""
        Task { @MainActor in
            defer { busy = false }
            do { try await work() }
            catch {
                let reason = error.localizedDescription
                let messages = [
                    "remote_login_unreachable":"Cannot reach SSH. Check the address and Remote Login.",
                    "remote_auth_or_peer_failed":"Could not open a verified SSH session. Check Remote Login and authorize this account in SSH setup.",
                    "invalid_ssh_target":"Enter a valid SSH host or account@host.",
                    "identity_already_registered":"This emulator has already been added."
                ]
                self.error = L10n.text(messages[reason] ?? reason)
            }
        }
    }

    private func check() {
        let host = target.trimmingCharacters(in: .whitespacesAndNewlines)
        perform {
            if let pin = saved[host] {
                key = pin
                try await loadDevices(pin)
            } else {
                key = try await Task.detached { [client] in
                    try JSONDecoder().decode(Envelope<HostKey>.self,
                        from: client.run(client.cli.cliPath, ["remote-host-key",host])).result
                }.value
                step = .confirm
            }
        }
    }

    private func loadDevices(_ pin: HostKey) async throws {
        devices = try await Task.detached { [client] in
            try JSONDecoder().decode(Envelope<Scan>.self, from: client.run(client.cli.cliPath,
                ["remote-discover",pin.ssh_target,pin.host_key])).result.devices
        }.value
        step = .devices
    }

    private func scan(_ pin: HostKey) { perform { try await loadDevices(pin) } }

    private func register(_ device: Candidate) {
        perform {
            try await Task.detached { [client] in try client.add(device) }.value
            added.insert(device.id)
            if let key { saved[key.ssh_target] = key }
        }
    }
}

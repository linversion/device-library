import AppKit
import Darwin
import SwiftUI

/// Both ends of pairing are explicit user actions. Only the public key is exchanged.
struct SSHPairingView: View {
    let client: SetupClient
    @Environment(\.dismiss) private var dismiss
    @ViewState private var pasted = ""
    @ViewState private var message = ""
    @ViewState private var hostFingerprint = ""
    @ViewState private var pendingKey = ""
    @ViewState private var loginFingerprint = ""
    @ViewState private var confirm = false

    private var directory: URL { client.home.appendingPathComponent(".ssh") }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(L10n.text("SSH setup")).font(.title2.bold())
            Text(L10n.text("On the borrowing Mac")).font(.headline)
            Text(L10n.text("Copy the public login key and send it to the owner of the emulator Mac. A default Ed25519 key is created if needed."))
            Button(L10n.text("Copy my public key")) { attempt {
                try ensureDirectory()
                let path = directory.appendingPathComponent("id_ed25519")
                let pub = path.appendingPathExtension("pub")
                if !FileManager.default.fileExists(atPath: pub.path) {
                    guard !FileManager.default.fileExists(atPath: path.path) else {
                        throw SetupFailure(L10n.text("The existing private key has no public key file. Choose an existing SSH login instead."))
                    }
                    _ = try client.run("/usr/bin/ssh-keygen", ["-q","-t","ed25519","-N","","-f",path.path])
                }
                let key = try publicKey(String(contentsOf: pub, encoding: .utf8))
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(key, forType: .string)
                message = L10n.text("Public key copied.")
            } }
            Divider()
            Text(L10n.text("On the emulator Mac")).font(.headline)
            Button(L10n.text("Open Sharing settings")) {
                NSWorkspace.shared.open(URL(string: "x-apple.systempreferences:com.apple.Sharing-Settings.extension")!)
            }
            Text(L10n.text("Enable Remote Login for this account. Share this Mac’s host fingerprint with the borrower."))
            Text("\(NSUserName())@\(ProcessInfo.processInfo.hostName)").textSelection(.enabled)
            Text(hostFingerprint).font(.system(.caption, design: .monospaced)).textSelection(.enabled)
            TextField(L10n.text("Borrower’s SSH public key"), text: $pasted).textFieldStyle(.roundedBorder)
            Button(L10n.text("Review login key")) { attempt {
                pendingKey = try publicKey(pasted)
                let temp = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
                try Data(pendingKey.utf8).write(to: temp, options: .withoutOverwriting)
                defer { try? FileManager.default.removeItem(at: temp) }
                loginFingerprint = String(decoding: try client.run("/usr/bin/ssh-keygen",
                    ["-E","sha256","-lf",temp.path]), as: UTF8.self)
                confirm = true
            } }.disabled(pasted.isEmpty)
            if !message.isEmpty { Text(message).font(.callout).textSelection(.enabled) }
            HStack { Spacer(); Button(L10n.text("Done")) { dismiss() } }
        }
        .padding(20).frame(width: 510)
        .alert(L10n.text("Allow SSH login to this account?"), isPresented: $confirm) {
            Button(L10n.text("Cancel"), role: .cancel) {}
            Button(L10n.text("Authorize login")) { attempt {
                try authorize(pendingKey)
                pasted = ""
                message = L10n.text("Login key authorized.")
            } }
        } message: { Text("\(NSUserName())\n\(loginFingerprint)") }
        .task {
            hostFingerprint = (try? await Task.detached { [client] in
                let data = try client.run(client.cli.cliPath, ["remote-host-key","127.0.0.1"])
                struct LocalKey: Decodable { let host_identity: String }
                return try JSONDecoder().decode(Envelope<LocalKey>.self, from: data).result.host_identity
            }.value) ?? L10n.text("Enable Remote Login, then reopen SSH setup to see the fingerprint.")
        }
    }

    private func attempt(_ work: () throws -> Void) {
        do { try work() } catch { message = error.localizedDescription }
    }

    private func ensureDirectory() throws {
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
    }

    private func publicKey(_ raw: String) throws -> String {
        let line = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let parts = line.split(whereSeparator: \.isWhitespace)
        guard !line.contains(where: \.isNewline), parts.count >= 2,
              ["ssh-ed25519","ssh-rsa","ecdsa-sha2-nistp256","ecdsa-sha2-nistp384","ecdsa-sha2-nistp521"].contains(String(parts[0])),
              Data(base64Encoded: String(parts[1])) != nil else {
            throw SetupFailure(L10n.text("Paste a single SSH public key."))
        }
        return parts.prefix(2).joined(separator: " ")
    }

    private func authorize(_ key: String) throws {
        try ensureDirectory()
        let path = directory.appendingPathComponent("authorized_keys").path
        let fd = Darwin.open(path, O_RDWR | O_APPEND | O_CREAT | O_NOFOLLOW | O_NONBLOCK, 0o600)
        guard fd >= 0 else { throw POSIXError(.EACCES) }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? file.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_uid == getuid(),
              flock(fd, LOCK_EX | LOCK_NB) == 0 else { throw POSIXError(.EACCES) }
        let existing = String(decoding: try file.readToEnd() ?? Data(), as: UTF8.self)
        if existing.components(separatedBy: .newlines).contains(where: { $0 == key || $0.hasPrefix(key + " ") }) { return }
        let newline = existing.isEmpty || existing.hasSuffix("\n") ? "" : "\n"
        try file.write(contentsOf: Data((newline + key + "\n").utf8))
        try file.synchronize()
    }
}

import DeviceLibraryCore
import Foundation
import Darwin

struct PanelState: Codable {
    let devices: [Device]
    let claims: [Claim]
    let doctor: Doctor?
    let lastError: String?
    let lastRefresh: Date?
    let isRefreshing: Bool
    let reconcilingIDs: Set<String>
    let actionMessages: [String: ActionMessage]
    let operatorCredentialAvailable: Bool
    let cliAvailable: Bool
}

struct PanelUpdate: Decodable {
    let action: String
    let messages: [String: ActionMessage]?
    let busy: Set<String>?
}

struct PanelEvent: Encodable {
    let action: String
    var id: String? = nil
    var status: String? = nil
}

enum PanelAction {
    case setup, refresh, release(String), quit
}

/// Private inherited pipes. Read and write off the UI thread, in wire order.
final class PanelConnection<Outgoing: Encodable, Incoming: Decodable> {
    private let input: FileHandle
    private let output: FileHandle
    private let writer = DispatchQueue(label: "DeviceLibraryMenuBar.panel.write")

    init(input: FileHandle, output: FileHandle) {
        self.input = input
        self.output = output
        _ = fcntl(output.fileDescriptor, F_SETNOSIGPIPE, 1)
    }

    func receive(_ handle: @escaping @MainActor (Incoming) -> Void,
                 ended: @escaping @MainActor () -> Void) {
        DispatchQueue.global(qos: .userInitiated).async { [input] in
            defer { DispatchQueue.main.async { ended() } }
            var pending = Data()
            do {
                var buffer = [UInt8](repeating: 0, count: 16384)
                while true {
                    let count = Darwin.read(input.fileDescriptor, &buffer, buffer.count)
                    if count < 0 && errno == EINTR { continue }
                    guard count > 0 else { return }
                    pending.append(contentsOf: buffer.prefix(count))
                    while let newline = pending.firstIndex(of: 10) {
                        let message = try JSONDecoder().decode(Incoming.self, from: pending[..<newline])
                        pending.removeSubrange(...newline)
                        DispatchQueue.main.async { handle(message) }
                    }
                }
            } catch { return }
        }
    }

    func send(_ message: Outgoing) {
        writer.async { [output] in
            do {
                var data = try JSONEncoder().encode(message)
                data.append(10)
                try output.write(contentsOf: data)
            } catch { /* Peer exit is also delivered by the read side. */ }
        }
    }
}

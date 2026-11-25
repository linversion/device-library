import Foundation

public enum DeviceLibraryError: Error, Equatable {
    case cliNotFound(searched: [String])
    case operatorCredentialMissing(path: String)
    case commandFailed(CommandError)
    case nonZeroExit(exitCode: Int32, stderr: String)
    case serverRefused(reason: String, exitCode: Int?)
    case invalidResponse(String)
}

/// Thin typed wrapper over the local `device-library` JSON CLI. It never
/// opens the ledger itself and never bypasses coordinator checks: reads go
/// through `devices list` / `doctor`, recovery goes through the formal
/// operator `reconcile` command with both attestations.
public final class DeviceLibraryClient: @unchecked Sendable {
    // Immutable after init; runner implementations are Sendable.
    public let runner: CommandRunning
    public let cliPath: String
    public let operatorCredentialPath: String

    public init(runner: CommandRunning, cliPath: String, operatorCredentialPath: String) {
        self.runner = runner
        self.cliPath = cliPath
        self.operatorCredentialPath = operatorCredentialPath
    }

    /// Convenience client for the real host: resolve the CLI from
    /// DEVICE_LIBRARY_CLI, then well-known install locations, then PATH.
    /// The operator credential is read from its standard runtime location
    /// (overridable via DEVICE_LIBRARY_OPERATOR_CREDENTIAL); only the path
    /// is referenced, never the secret value.
    public static func live(runner: CommandRunning = ProcessCommandRunner()) -> DeviceLibraryClient {
        DeviceLibraryClient(
            runner: runner,
            cliPath: resolveCLIPath() ?? "device-library",
            operatorCredentialPath: defaultOperatorCredentialPath()
        )
    }

    public static func resolveCLIPath(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        fileManager: FileManager = .default
    ) -> String? {
        if let override = environment["DEVICE_LIBRARY_CLI"],
           fileManager.isExecutableFile(atPath: override) {
            return override
        }
        let home = NSHomeDirectory()
        let candidates = [
            home + "/.local/bin/device-library",
            "/opt/homebrew/bin/device-library",
            "/usr/local/bin/device-library",
        ]
        for candidate in candidates where fileManager.isExecutableFile(atPath: candidate) {
            return candidate
        }
        // Last resort: ask the user's login shell PATH.
        if let found = which("device-library"), fileManager.isExecutableFile(atPath: found) {
            return found
        }
        return nil
    }

    public static func defaultOperatorCredentialPath(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> String {
        if let override = environment["DEVICE_LIBRARY_OPERATOR_CREDENTIAL"], !override.isEmpty {
            return override
        }
        return NSHomeDirectory() + "/.device-library-runtime/operator.credential"
    }

    private static func which(_ name: String) -> String? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/which")
        process.arguments = [name]
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = FileHandle.nullDevice
        guard let _ = try? process.run() else { return nil }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { return nil }
        let path = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        return path.isEmpty ? nil : path
    }

    // MARK: - Reads

    public func snapshot() throws -> DeviceSnapshot {
        let payload = try devices()
        let doctor = try? doctor()
        return DeviceSnapshot(devices: payload.devices,
                              claims: payload.claims,
                              inventoryComplete: payload.inventoryComplete,
                              doctor: doctor)
    }

    public func devices() throws -> DevicesPayload {
        try invoke(["devices", "list"], credential: false)
    }

    public func doctor() throws -> Doctor {
        try invoke(["doctor"], credential: false)
    }

    // MARK: - Recovery

    /// Release one device's quarantine through the formal operator path.
    /// Always sends both attestations: the operator confirms in the UI
    /// that old direct actions stopped and old coordinator operations
    /// ended. The coordinator performs all safety checks; this client
    /// never force-deletes or cleans device data.
    public func reconcile(deviceID: String, reason: String) throws -> ReconcileResult {
        guard FileManager.default.fileExists(atPath: operatorCredentialPath) else {
            throw DeviceLibraryError.operatorCredentialMissing(path: operatorCredentialPath)
        }
        return try invoke([
            "reconcile",
            "--device", deviceID,
            "--reason", reason,
            "--old-client-stopped",
            "--old-operations-ended",
        ], credential: true)
    }

    // MARK: - Envelope handling

    private struct Envelope<T: Decodable>: Decodable {
        let ok: Bool
        let reason: String?
        let exitCode: Int?
        let result: T?

        enum CodingKeys: String, CodingKey {
            case ok, reason, result
            case exitCode = "exit_code"
        }
    }

    private func invoke<T: Decodable>(_ arguments: [String], credential: Bool) throws -> T {
        var full: [String] = []
        if credential {
            full += ["--credential-file", operatorCredentialPath]
        }
        full += arguments
        let output: CommandOutput
        do {
            output = try runner.run(executable: cliPath, arguments: full)
        } catch let error as CommandError {
            throw DeviceLibraryError.commandFailed(error)
        }
        let envelope: Envelope<T>
        do {
            envelope = try JSONDecoder().decode(Envelope<T>.self, from: output.stdout)
        } catch {
            if output.exitCode != 0 {
                throw DeviceLibraryError.nonZeroExit(
                    exitCode: output.exitCode,
                    stderr: String(decoding: output.stderr, as: UTF8.self)
                        .trimmingCharacters(in: .whitespacesAndNewlines))
            }
            throw DeviceLibraryError.invalidResponse(String(describing: error))
        }
        guard envelope.ok, let result = envelope.result else {
            throw DeviceLibraryError.serverRefused(
                reason: envelope.reason ?? "unknown",
                exitCode: envelope.exitCode)
        }
        return result
    }
}

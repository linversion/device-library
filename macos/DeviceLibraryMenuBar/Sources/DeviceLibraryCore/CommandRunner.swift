import Foundation

public struct CommandOutput: Equatable {
    public let stdout: Data
    public let stderr: Data
    public let exitCode: Int32

    public init(stdout: Data, stderr: Data, exitCode: Int32) {
        self.stdout = stdout
        self.stderr = stderr
        self.exitCode = exitCode
    }
}

public enum CommandError: Error, Equatable {
    case executableNotFound(String)
    case launchFailed(String)
    case timedOut(seconds: TimeInterval)
}

/// Abstraction over spawning the `device-library` CLI, so the client can
/// be unit-tested against recorded fixtures without touching the host.
public protocol CommandRunning: Sendable {
    func run(executable: String, arguments: [String]) throws -> CommandOutput
}

/// Runs a local executable with a bounded wait. Output is drained on
/// background threads so a large JSON reply can never deadlock the pipe.
public struct ProcessCommandRunner: CommandRunning {
    public let timeout: TimeInterval

    public init(timeout: TimeInterval = 30) {
        self.timeout = timeout
    }

    private final class DataBox {
        var data = Data()
    }

    public func run(executable: String, arguments: [String]) throws -> CommandOutput {
        guard FileManager.default.isExecutableFile(atPath: executable) else {
            throw CommandError.executableNotFound(executable)
        }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments
        let outPipe = Pipe()
        let errPipe = Pipe()
        process.standardOutput = outPipe
        process.standardError = errPipe
        do {
            try process.run()
        } catch {
            throw CommandError.launchFailed(String(describing: error))
        }
        let outBox = DataBox()
        let errBox = DataBox()
        let group = DispatchGroup()
        group.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            outBox.data = outPipe.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
        group.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            errBox.data = errPipe.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
        if group.wait(timeout: .now() + timeout) == .timedOut {
            process.terminate()
            throw CommandError.timedOut(seconds: timeout)
        }
        process.waitUntilExit()
        return CommandOutput(stdout: outBox.data, stderr: errBox.data,
                             exitCode: process.terminationStatus)
    }
}

import Foundation
import DeviceLibraryCore

/// One-shot user-visible outcome of a reconcile attempt.
struct ActionMessage: Equatable, Codable {
    let succeeded: Bool
    let text: String
}

@MainActor
final class DeviceViewModel: ObservableObject {
    @Published private(set) var devices: [Device] = []
    @Published private(set) var claims: [Claim] = []
    @Published private(set) var doctor: Doctor?
    @Published private(set) var lastError: String?
    @Published private(set) var lastRefresh: Date?
    @Published private(set) var isRefreshing = false
    @Published private(set) var reconcilingIDs: Set<String> = []
    @Published var actionMessages: [String: ActionMessage] = [:]

    let client: DeviceLibraryClient
    private(set) var operatorCredentialAvailable: Bool
    private(set) var cliAvailable: Bool

    /// 适度自动刷新：默认 30 秒一次，另有手动刷新按钮。
    static let refreshInterval: TimeInterval = 30
    private var timer: Timer?

    init(client: DeviceLibraryClient) {
        self.client = client
        self.cliAvailable = FileManager.default.isExecutableFile(atPath: client.cliPath)
        self.operatorCredentialAvailable =
            FileManager.default.fileExists(atPath: client.operatorCredentialPath)
    }

    var panelState: PanelState {
        PanelState(devices: devices, claims: claims, doctor: doctor, lastError: lastError,
                   lastRefresh: lastRefresh, isRefreshing: isRefreshing, reconcilingIDs: reconcilingIDs,
                   actionMessages: actionMessages, operatorCredentialAvailable: operatorCredentialAvailable,
                   cliAvailable: cliAvailable)
    }

    func display(_ state: PanelState) {
        operatorCredentialAvailable = state.operatorCredentialAvailable
        cliAvailable = state.cliAvailable
        devices = state.devices
        claims = state.claims
        doctor = state.doctor
        lastError = state.lastError
        lastRefresh = state.lastRefresh
        isRefreshing = state.isRefreshing
        reconcilingIDs = state.reconcilingIDs
        actionMessages = state.actionMessages
    }

    func start() {
        guard timer == nil else { return }
        timer = Timer.scheduledTimer(withTimeInterval: Self.refreshInterval, repeats: true) { [weak self] _ in
            Task { await self?.refresh() }
        }
        Task { await refresh() }
    }

    // MARK: - Derived state

    /// Retired registrations are history, not manageable devices.
    var visibleDevices: [Device] {
        devices.filter { $0.state != "retired" }
    }

    var anomalies: [Device] {
        visibleDevices.filter(\.isAnomaly)
    }

    /// The borrower purpose label (借用时填的 --task) reported for this
    /// device, falling back to a claim for older coordinator responses.
    func task(for device: Device) -> String? {
        device.borrowTask(fallbackClaims: claims)
    }

    var serviceDegraded: Bool {
        guard let doctor = doctor else { return false }
        if doctor.state != nil && doctor.state != "running" { return true }
        if doctor.inventoryComplete == false { return true }
        if let maintenance = doctor.maintenance {
            if let control = maintenance.control?.state, control != "ok" { return true }
            if let executor = maintenance.executor?.state, executor != "ok" { return true }
        }
        return false
    }

    var menuBarSymbol: String {
        if !anomalies.isEmpty { return "exclamationmark.triangle.fill" }
        if lastError != nil || serviceDegraded { return "exclamationmark.circle" }
        return "square.on.square"
    }

    /// Latest anomaly explanation for a device: the lease attention record
    /// first, then the coordinator's per-device isolation reason.
    func anomalyDetail(for device: Device) -> String? {
        if let attention = device.attention {
            var parts: [String] = []
            if let reason = attention.reason { parts.append(reason) }
            if let borrower = attention.borrower { parts.append(L10n.format("Borrower: %@", borrower)) }
            return parts.isEmpty ? attention.message : parts.joined(separator: " · ")
        }
        return doctor?.isolationReason(for: device.id)
    }

    // MARK: - Actions

    func refresh() async {
        guard !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }
        do {
            let snapshot = try await runBlocking { try self.client.snapshot() }
            devices = snapshot.devices
            claims = snapshot.claims
            doctor = snapshot.doctor
            lastError = nil
            lastRefresh = Date()
        } catch {
            lastError = Self.describe(error)
        }
    }

    func reconcile(_ device: Device) async {
        guard !reconcilingIDs.contains(device.id) else { return }
        reconcilingIDs.insert(device.id)
        defer { reconcilingIDs.remove(device.id) }
        let reason = "操作员通过菜单栏确认:旧客户端已停止,旧协调操作已结束"
        do {
            let result = try await runBlocking { try self.client.reconcile(deviceID: device.id, reason: reason) }
            if result.complete == false {
                actionMessages[device.id] = ActionMessage(
                    succeeded: false,
                    text: L10n.format("Observation incomplete. Device state unchanged: %@", result.reason ?? L10n.text("Unknown reason")))
            } else {
                actionMessages[device.id] = ActionMessage(
                    succeeded: true,
                    text: L10n.format("Recovery submitted. Current state: %@", DevicePresenter.stateLabel(result.state ?? "unknown")))
            }
        } catch {
            actionMessages[device.id] = ActionMessage(succeeded: false, text: Self.describe(error))
        }
        await refresh()
    }

    // MARK: - Helpers

    private func runBlocking<T: Sendable>(_ work: @escaping @Sendable () throws -> T) async throws -> T {
        try await Task.detached(priority: .userInitiated, operation: work).value
    }

    static func describe(_ error: Error) -> String {
        switch error {
        case DeviceLibraryError.cliNotFound(let searched):
            return L10n.format("device-library CLI not found (searched %@)", searched.joined(separator: ", "))
        case DeviceLibraryError.operatorCredentialMissing(let path):
            return L10n.format("Missing operator credential: %@", path)
        case DeviceLibraryError.commandFailed(let failure):
            switch failure {
            case .executableNotFound(let path):
                return L10n.format("CLI is not executable: %@", path)
            case .launchFailed(let message):
                return L10n.format("CLI launch failed: %@", message)
            case .timedOut(let seconds):
                return L10n.format("CLI timed out after %ld s", Int(seconds))
            }
        case DeviceLibraryError.nonZeroExit(let code, let stderr):
            return L10n.format("CLI exited with code %d%@", code, stderr.isEmpty ? "" : ": "+stderr)
        case DeviceLibraryError.serverRefused(let reason, let code):
            return L10n.format("Coordinator refused: %@%@", reason, code.map { L10n.format(" (exit %d)", $0) } ?? "")
        case DeviceLibraryError.invalidResponse(let detail):
            return L10n.format("Invalid CLI response: %@", detail)
        default:
            return String(describing: error)
        }
    }
}

/// Presentation mapping for device rows (labels and colors live in the
/// view; this keeps the string tables in one place).
enum DevicePresenter {
    static func stateLabel(_ state: String) -> String {
        switch state {
        case "available": return L10n.text("Available")
        case "loaned": return L10n.text("On loan")
        case "quarantined": return L10n.text("Quarantined")
        case "offline": return L10n.text("Offline")
        case "preparing": return L10n.text("Preparing")
        case "returning": return L10n.text("Returning")
        case "unknown": return L10n.text("Unknown")
        case "retired": return L10n.text("Retired")
        default: return state
        }
    }

    static func kindLabel(_ kind: String) -> String {
        switch kind {
        case "emulator": return L10n.text("Local emulator")
        case "physical": return L10n.text("Local device")
        case "remote-emulator": return L10n.text("Remote emulator")
        case "remote-physical": return L10n.text("Remote device")
        default: return kind
        }
    }

    /// Menu label for the borrower purpose tag; unlabeled loans read 未标注.
    static func taskLabel(_ task: String?) -> String {
        guard let task, !task.isEmpty else { return L10n.text("Unspecified") }
        return task
    }
}

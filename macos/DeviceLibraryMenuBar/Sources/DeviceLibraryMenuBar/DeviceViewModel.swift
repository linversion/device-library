import Foundation
import DeviceLibraryCore

/// One-shot user-visible outcome of a reconcile attempt.
struct ActionMessage: Equatable {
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
    @Published var reconcileCandidate: Device?

    let client: DeviceLibraryClient
    let operatorCredentialAvailable: Bool
    let cliAvailable: Bool

    /// 适度自动刷新：默认 30 秒一次，另有手动刷新按钮。
    static let refreshInterval: TimeInterval = 30
    private var timer: Timer?

    init(client: DeviceLibraryClient) {
        self.client = client
        self.cliAvailable = FileManager.default.isExecutableFile(atPath: client.cliPath)
        self.operatorCredentialAvailable =
            FileManager.default.fileExists(atPath: client.operatorCredentialPath)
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

    /// The borrower purpose label (借用时填的 --task) claimed for this
    /// device; nil when the loan carried no label or the device is not
    /// claimed.
    func task(for device: Device) -> String? {
        claims.task(forDevice: device.id)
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
        return "iphone"
    }

    var headline: String {
        if let error = lastError { return error }
        if !anomalies.isEmpty { return "\(anomalies.count) 台设备异常" }
        if serviceDegraded { return "协调器状态降级" }
        return "全部正常"
    }

    /// Latest anomaly explanation for a device: the lease attention record
    /// first, then the coordinator's per-device isolation reason.
    func anomalyDetail(for device: Device) -> String? {
        if let attention = device.attention {
            var parts: [String] = []
            if let reason = attention.reason { parts.append(reason) }
            if let borrower = attention.borrower { parts.append("借用人: \(borrower)") }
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

    /// Ask for confirmation; the actual reconcile runs in
    /// `confirmReconcile()` once the operator attests in the dialog.
    func requestReconcile(_ device: Device) {
        reconcileCandidate = device
    }

    /// Run the reconcile for the device captured when the confirmation
    /// dialog was presented. The device arrives by value: the dialog's
    /// isPresented binding clears `reconcileCandidate` on dismissal, which
    /// happens before the button's Task executes, so re-reading it here
    /// would always find nil and silently skip the reconcile.
    func confirmReconcile(_ device: Device) async {
        reconcileCandidate = nil
        guard !reconcilingIDs.contains(device.id) else { return }
        reconcilingIDs.insert(device.id)
        defer { reconcilingIDs.remove(device.id) }
        let reason = "操作员通过菜单栏确认:旧客户端已停止,旧协调操作已结束"
        do {
            let result = try await runBlocking { try self.client.reconcile(deviceID: device.id, reason: reason) }
            if result.complete == false {
                actionMessages[device.id] = ActionMessage(
                    succeeded: false,
                    text: "协调器未能完成观测,设备状态未变: \(result.reason ?? "未知原因")")
            } else {
                actionMessages[device.id] = ActionMessage(
                    succeeded: true,
                    text: "已提交解除异常,当前状态: \(DevicePresenter.stateLabel(result.state ?? "unknown"))")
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
            return "找不到 device-library CLI(已搜索: \(searched.joined(separator: ", ")))"
        case DeviceLibraryError.operatorCredentialMissing(let path):
            return "缺少操作员凭据: \(path)"
        case DeviceLibraryError.commandFailed(let failure):
            switch failure {
            case .executableNotFound(let path):
                return "CLI 不可执行: \(path)"
            case .launchFailed(let message):
                return "CLI 启动失败: \(message)"
            case .timedOut(let seconds):
                return "CLI 调用超时(\(Int(seconds))s)"
            }
        case DeviceLibraryError.nonZeroExit(let code, let stderr):
            return "CLI 退出码 \(code)\(stderr.isEmpty ? "" : ": \(stderr)")"
        case DeviceLibraryError.serverRefused(let reason, let code):
            return "协调器拒绝: \(reason)\(code.map { " (exit \($0))" } ?? "")"
        case DeviceLibraryError.invalidResponse(let detail):
            return "无法解析 CLI 输出: \(detail)"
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
        case "available": return "可用"
        case "loaned": return "被借用"
        case "quarantined": return "被隔离"
        case "offline": return "离线"
        case "preparing": return "准备中"
        case "returning": return "归还中"
        case "retired": return "已退役"
        default: return state
        }
    }

    static func kindLabel(_ kind: String) -> String {
        switch kind {
        case "emulator": return "模拟器"
        case "physical": return "真机"
        default: return kind
        }
    }

    static func kindSymbol(_ kind: String) -> String {
        kind == "physical" ? "iphone" : "desktopcomputer"
    }

    /// Menu label for the borrower purpose tag; unlabeled loans read 未标注.
    static func taskLabel(_ task: String?) -> String {
        guard let task, !task.isEmpty else { return "未标注" }
        return task
    }
}

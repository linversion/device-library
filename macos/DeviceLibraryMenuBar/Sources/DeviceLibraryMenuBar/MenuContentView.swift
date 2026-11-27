import AppKit
import SwiftUI
import DeviceLibraryCore

struct MenuContentView: View {
    @ObservedObject var model: DeviceViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            Divider()
            deviceList
            if let device = model.reconcileCandidate {
                Divider()
                reconcileConfirm(device)
            }
            Divider()
            footer
        }
        .frame(width: 400)
        .task { model.start() }
    }

    // MARK: - Header

    private var header: some View {
        HStack(spacing: 10) {
            Image(systemName: model.menuBarSymbol)
                .font(.title2)
                .foregroundStyle(headerColor)
            VStack(alignment: .leading, spacing: 2) {
                Text(model.headline).font(.headline)
                Text(subtitle)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            if model.isRefreshing {
                ProgressView().controlSize(.small)
            } else {
                Button {
                    Task { await model.refresh() }
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.borderless)
                .help("手动刷新")
                .disabled(!model.cliAvailable)
            }
        }
        .padding(12)
    }

    private var headerColor: Color {
        if !model.anomalies.isEmpty { return .red }
        if model.lastError != nil || model.serviceDegraded { return .orange }
        return .green
    }

    private var subtitle: String {
        var parts: [String] = []
        if let doctor = model.doctor, let state = doctor.state {
            parts.append("协调器: \(state)")
        }
        if let last = model.lastRefresh {
            parts.append("更新于 " + last.formatted(date: .omitted, time: .standard))
        }
        if parts.isEmpty { parts.append("尚未刷新") }
        return parts.joined(separator: " · ")
    }

    // MARK: - Device list

    private var deviceList: some View {
        Group {
            if !model.cliAvailable {
                missingCLI
            } else if model.visibleDevices.isEmpty {
                Text(model.lastError == nil ? "暂无已注册设备" : "无法读取设备列表")
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .center)
                    .padding(24)
            } else {
                // No scroll container: every device is laid out in full so
                // the menu panel grows with the device count instead of
                // clipping content behind a fixed-height ScrollView.
                VStack(spacing: 0) {
                    ForEach(model.visibleDevices) { device in
                        DeviceRow(
                            device: device,
                            task: model.task(for: device),
                            anomalyDetail: model.anomalyDetail(for: device),
                            actionMessage: model.actionMessages[device.id],
                            isReconciling: model.reconcilingIDs.contains(device.id),
                            canReconcile: model.operatorCredentialAvailable,
                            onReconcile: { model.requestReconcile(device) }
                        )
                        if device.id != model.visibleDevices.last?.id {
                            Divider().padding(.leading, 40)
                        }
                    }
                }
            }
        }
    }

    private var missingCLI: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("找不到 device-library 命令行工具")
                .font(.headline)
            Text("请先安装 device-library(pip install),或设置环境变量 DEVICE_LIBRARY_CLI 指向可执行文件后重启本应用。")
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(16)
    }

    private func reconcileConfirm(_ device: Device) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("确认解除「\(device.alias)」的异常状态?")
                .font(.caption.weight(.semibold))
            Text("将附带两项确认:旧客户端已停止、旧协调操作已结束。请确认该设备上没有仍在运行的操作。")
                .font(.caption2)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                Button("取消") { model.reconcileCandidate = nil }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                Button("确认解除") {
                    let target = device
                    model.reconcileCandidate = nil
                    Task { await model.confirmReconcile(target) }
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.small)
            }
        }
        .padding(12)
    }

    // MARK: - Footer

    private var footer: some View {
        HStack {
            if !model.operatorCredentialAvailable {
                Label("无操作员凭据,解除异常不可用", systemImage: "key.slash")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Spacer()
            Text("每 \(Int(DeviceViewModel.refreshInterval))s 自动刷新")
                .font(.caption2)
                .foregroundStyle(.tertiary)
            Button("退出") {
                NSApplication.shared.terminate(nil)
            }
            .buttonStyle(.borderless)
            .font(.caption)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
    }
}

private struct DeviceRow: View {
    @Environment(\.colorScheme) private var colorScheme

    let device: Device
    let task: String?
    let anomalyDetail: String?
    let actionMessage: ActionMessage?
    let isReconciling: Bool
    let canReconcile: Bool
    let onReconcile: () -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: DevicePresenter.kindSymbol(device.kind))
                .frame(width: 20)
                .foregroundStyle(.secondary)
            VStack(alignment: .leading, spacing: 3) {
                HStack {
                    Text(device.alias).font(.body.weight(.medium))
                    statusBadge
                }
                Text(metaLine)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                Text("任务: \(DevicePresenter.taskLabel(task))")
                    .font(.caption)
                    .foregroundStyle(hasTask ? taskAccentColor : Color.secondary.opacity(0.55))
                    .lineLimit(hasTask ? 2 : 1)
                    .truncationMode(.tail)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: 280, alignment: .leading)
                if device.isAnomaly, let detail = anomalyDetail, !detail.isEmpty {
                    Text(detail)
                        .font(.caption)
                        .foregroundStyle(.red)
                        .lineLimit(3)
                }
                if let message = actionMessage {
                    Text(message.text)
                        .font(.caption)
                        .foregroundStyle(message.succeeded ? Color.green : Color.red)
                        .lineLimit(3)
                }
            }
            Spacer()
            if device.isAnomaly {
                if isReconciling {
                    ProgressView().controlSize(.small)
                } else {
                    Button("解除异常", action: onReconcile)
                        .buttonStyle(.borderedProminent)
                        .controlSize(.small)
                        .tint(.orange)
                        .disabled(!canReconcile)
                        .help(canReconcile
                              ? "调用 device-library reconcile 解除隔离"
                              : "缺少操作员凭据 ~/.device-library-runtime/operator.credential")
                }
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
        .background(device.isAnomaly ? Color.red.opacity(0.08) : Color.clear)
    }

    private var hasTask: Bool {
        task.map { !$0.isEmpty } ?? false
    }

    private var taskAccentColor: Color {
        colorScheme == .dark
            ? Color(red: 0.78, green: 0.68, blue: 0.84)
            : Color(red: 0.40, green: 0.31, blue: 0.46)
    }

    private var statusBadge: some View {
        Text(DevicePresenter.stateLabel(device.state))
            .font(.caption2.weight(.semibold))
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(badgeColor.opacity(0.15))
            .foregroundStyle(badgeColor)
            .clipShape(Capsule())
    }

    private var badgeColor: Color {
        switch device.state {
        case "available": return .green
        case "loaned": return .blue
        case "quarantined": return .red
        case "preparing", "returning": return .orange
        default: return .gray
        }
    }

    private var metaLine: String {
        var parts = [DevicePresenter.kindLabel(device.kind)]
        if let online = device.observation?.online {
            if online {
                parts.append("在线" + (device.observation?.serial.map { " · \($0)" } ?? ""))
            } else {
                parts.append("离线")
            }
        }
        if let api = device.spec?["capabilities"]?.objectValue?["api"]?.stringValue {
            parts.append("API \(api)")
        }
        if device.state == "loaned", let borrower = device.attention?.borrower {
            parts.append("借用人: \(borrower)")
        }
        return parts.joined(separator: " · ")
    }
}

private extension JSONValue {
    var objectValue: [String: JSONValue]? {
        if case .object(let object) = self { return object }
        return nil
    }
}

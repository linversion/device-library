import AppKit
import SwiftUI
import DeviceLibraryCore

struct MenuContentView: View {
    @ObservedObject var model: DeviceViewModel

    let maximumHeight: CGFloat
    let perform: (PanelAction) -> Void

    var body: some View {
        ViewThatFits(in: .vertical) {
            content
            ScrollView { content }
        }
        .frame(maxHeight: maximumHeight)
        .fixedSize(horizontal: false, vertical: true)
        .background {
            GeometryReader { geometry in
                MenuWindowHeight(contentHeight: geometry.size.height)
            }
        }
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: 0) {
            header
            Divider()
            deviceList
            Divider()
            footer
        }
        .frame(width: 400)
        .foregroundStyle(.primary)
        .background { PanelGlass().overlay(Color(red: 0.13, green: 0.33, blue: 0.45).opacity(0.21)) }
        .environment(\.colorScheme, .dark)
        .fixedSize(horizontal: false, vertical: true)
    }

    // MARK: - Header

    private var header: some View {
        HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 3) {
                Text(L10n.text("Device Library")).font(.system(size: 19, weight: .semibold))
                Text(summary).font(.callout).foregroundStyle(.secondary)
                if let error = model.lastError {
                    Text(error).font(.caption).foregroundStyle(.orange)
                } else if model.serviceDegraded {
                    Text(L10n.text("Coordinator degraded")).font(.caption).foregroundStyle(.orange)
                }
            }
            Spacer()
            if model.isRefreshing {
                ProgressView().controlSize(.small)
            } else {
                Button {
                    perform(.refresh)
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.borderless)
                .help(L10n.text("Refresh now"))
                .disabled(!model.cliAvailable)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
    }

    private var summary: String {
        let devices = model.visibleDevices
        let isolated = devices.filter(\.isQuarantined).count
        let format = devices.count == 1 ? "%ld device · %ld quarantined" : "%ld devices · %ld quarantined"
        return L10n.format(format, devices.count, isolated)
    }

    // MARK: - Device list

    private var deviceList: some View {
        Group {
            if !model.cliAvailable {
                missingCLI
            } else if model.visibleDevices.isEmpty {
                Text(model.lastError == nil ? L10n.text("No registered devices") : L10n.text("Couldn’t load devices"))
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, alignment: .center)
                    .padding(24)
            } else {
                // No scroll container: every device is laid out in full so
                // the menu panel grows with the device count instead of
                // clipping content behind a fixed-height ScrollView.
                VStack(spacing: 0) {
                    let devices = model.visibleDevices
                    let ordered = devices.filter(\.isAnomaly) + devices.filter { !$0.isAnomaly }
                    ForEach(ordered) { device in
                        DeviceRow(
                            device: device,
                            task: model.task(for: device),
                            anomalyDetail: model.anomalyDetail(for: device),
                            actionMessage: model.actionMessages[device.id],
                            isReconciling: model.reconcilingIDs.contains(device.id),
                            canReconcile: model.operatorCredentialAvailable,
                            onReconcile: { perform(.release(device.id)) }
                        )
                        if device.id != ordered.last?.id {
                            Divider().padding(.horizontal, 16)
                        }
                    }
                }
            }
        }
    }

    private var missingCLI: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(L10n.text("device-library CLI not found"))
                .font(.headline)
            Text(L10n.text("Install Device Library from the macOS DMG, or set DEVICE_LIBRARY_CLI to the Rust executable and restart the app."))
                .font(.caption)
                .foregroundStyle(.secondary)
        }
        .padding(16)
    }

    // MARK: - Footer

    private var footer: some View {
        HStack {
            if !model.operatorCredentialAvailable {
                Label(L10n.text("Operator credential required for recovery"), systemImage: "key.slash")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            Text(L10n.format("Refresh every %ld s", Int(DeviceViewModel.refreshInterval)))
                .font(.caption2)
                .foregroundStyle(.tertiary)
            Spacer()
            Button(L10n.text("Add devices")) { perform(.setup) }
                .buttonStyle(.borderless).font(.caption)
            Button(L10n.text("Quit")) {
                perform(.quit)
            }
            .buttonStyle(.borderless)
            .font(.caption)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 8)
    }
}

private struct DeviceRow: View {

    let device: Device
    let task: String?
    let anomalyDetail: String?
    let actionMessage: ActionMessage?
    let isReconciling: Bool
    let canReconcile: Bool
    let onReconcile: () -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Image(nsImage: device.glyph.image)
                .renderingMode(.template)
                .resizable()
                .frame(width: 19, height: 19)
                .foregroundStyle(.secondary)
                .frame(width: 24)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 8) {
                    Text(device.alias).font(.system(size: 15, weight: .semibold))
                        .lineLimit(1).help(device.alias)
                    HStack(spacing: 5) {
                        Circle().fill(badgeColor).frame(width: 6, height: 6)
                        Text(DevicePresenter.stateLabel(device.state))
                            .foregroundStyle(device.isQuarantined ? Color.orange : Color.secondary)
                    }
                    .font(.caption)
                    .fixedSize()
                }
                Text(metaLine).font(.callout).foregroundStyle(.secondary)
                if device.state == "loaned" || task?.isEmpty == false {
                    Text(L10n.format("Task: %@", DevicePresenter.taskLabel(task)))
                        .font(.callout).foregroundStyle(.secondary).lineLimit(2)
                }
                if device.isAnomaly {
                    ViewThatFits(in: .horizontal) {
                        HStack {
                            reason.fixedSize(horizontal: true, vertical: false)
                            Spacer(minLength: 4)
                            recoveryAction
                        }
                        VStack(alignment: .trailing, spacing: 4) {
                            reason.frame(maxWidth: .infinity, alignment: .leading)
                            recoveryAction
                        }
                    }
                }
                if let message = actionMessage {
                    Text(message.text).font(.caption)
                        .foregroundStyle(message.succeeded ? Color.mint : Color.orange)
                        .lineLimit(3).help(message.text)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 10)
        .background(device.isAnomaly ? Color.orange.opacity(0.075) : Color.clear)
    }

    @ViewBuilder private var reason: some View {
        if let detail = anomalyDetail, !detail.isEmpty {
            Text(detail).font(.callout).foregroundStyle(.secondary)
                .lineLimit(3).help(detail)
        }
    }

    @ViewBuilder private var recoveryAction: some View {
        if isReconciling {
            ProgressView().controlSize(.small)
        } else {
            Button(L10n.text("Release from quarantine"), action: onReconcile)
                .buttonStyle(.borderedProminent).controlSize(.small)
                .tint(.orange).fixedSize().disabled(!canReconcile)
        }
    }

    private var badgeColor: Color {
        switch device.state {
        case "available": return .mint
        case "loaned": return .blue
        case "quarantined": return .orange
        case "preparing", "returning": return .orange
        default: return .gray
        }
    }

    private var metaLine: String {
        var parts = [DevicePresenter.kindLabel(device.kind)]
        if device.kind.hasPrefix("remote-"), let target = device.spec?["ssh_target"]?.stringValue {
            parts.append(String(target.split(separator: "@").last ?? Substring(target)))
        }
        if let online = device.observation?.online {
            if online {
                parts.append(L10n.text("Online") + (device.observation?.serial.map { " · \($0)" } ?? ""))
            } else {
                parts.append(L10n.text("Offline"))
            }
        }
        if let api = device.spec?["capabilities"]?.objectValue?["api"]?.stringValue {
            parts.append("API \(api)")
        }
        if device.state == "loaned", let borrower = device.attention?.borrower {
            parts.append(L10n.format("Borrower: %@", borrower))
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

private enum DeviceGlyph: String, CaseIterable {
    case phone, tablet, foldable

    // SwiftPM ships standalone vector PDFs, outside an asset catalog.
    private static let images = Dictionary(uniqueKeysWithValues: allCases.map { glyph in
        let url = Bundle.module.url(forResource: glyph.rawValue, withExtension: "pdf")!
        return (glyph, NSImage(contentsOf: url)!)
    })

    var image: NSImage { Self.images[self]! }
}

private extension Device {
    var glyph: DeviceGlyph {
        let capabilities = spec?["capabilities"]?.objectValue
        let names = [capabilities?["form_factor"]?.stringValue, spec?["model"]?.stringValue,
                     spec?["avd_name"]?.stringValue, alias].compactMap { $0?.lowercased() }
        for name in names {
            if name.contains("fold") || name.contains("flip") || name.contains("折叠") { return .foldable }
            if name.contains("tablet") || name.contains("ipad") || name.contains("平板")
                || name.contains("galaxy tab") || name.contains("pixel_tab") { return .tablet }
            if name == "phone" { return .phone }
        }
        return .phone
    }
}

/// Sample the desktop behind the panel. AppKit owns the window's rounded edge.
private struct PanelGlass: NSViewRepresentable {
    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = .hudWindow
        view.blendingMode = .behindWindow
        view.state = .active
        view.appearance = NSAppearance(named: .darkAqua)
        return view
    }

    func updateNSView(_ view: NSVisualEffectView, context: Context) {}
}

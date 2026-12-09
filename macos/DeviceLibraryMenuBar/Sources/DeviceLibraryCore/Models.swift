import Foundation

/// Loosely typed JSON value, used for the heterogeneous `spec` /
/// `details` fields of the device-library JSON envelope.
public enum JSONValue: Codable, Equatable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case array([JSONValue])
    case object([String: JSONValue])
    case null

    public init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let value = try? container.decode(Bool.self) {
            self = .bool(value)
        } else if let value = try? container.decode(Double.self) {
            self = .number(value)
        } else if let value = try? container.decode(String.self) {
            self = .string(value)
        } else if let value = try? container.decode([JSONValue].self) {
            self = .array(value)
        } else {
            self = .object(try container.decode([String: JSONValue].self))
        }
    }

    public func encode(to encoder: Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case .string(let s): try value.encode(s)
        case .number(let n): try value.encode(n)
        case .bool(let b): try value.encode(b)
        case .array(let a): try value.encode(a)
        case .object(let o): try value.encode(o)
        case .null: try value.encodeNil()
        }
    }

    /// Human-readable scalar form; nil for arrays/objects/null.
    public var stringValue: String? {
        switch self {
        case .string(let value): return value
        case .number(let value):
            return value.truncatingRemainder(dividingBy: 1) == 0 ? String(Int(value)) : String(value)
        case .bool(let value): return value ? "true" : "false"
        case .array, .object, .null: return nil
        }
    }
}

/// One registered device from `device-library devices list`.
public struct Device: Codable, Equatable, Identifiable {
    public let id: String
    public let kind: String
    public let alias: String
    public let state: String
    public let task: String?
    public let fence: Int?
    public let spec: [String: JSONValue]?
    public let observation: Observation?
    public let observed: Double?
    public let attention: Attention?

    public struct Observation: Codable, Equatable {
        public let online: Bool?
        public let serial: String?
        public let transport: String?
        public let avd: String?
        public let identity: String?
    }

    /// Non-nil while the coordinator reports a lease on this device that
    /// needs manual intervention (expired/fenced/revoked with occupancy
    /// retained). `reason`/`message` describe the latest anomaly.
    public struct Attention: Codable, Equatable {
        public let state: String?
        public let reason: String?
        public let message: String?
        public let remedy: String?
        public let borrower: String?
        public let session: String?
        public let task: String?
        public let lease: String?
    }

    public var isQuarantined: Bool { state == "quarantined" }

    /// A device the operator should look at: quarantined by the
    /// coordinator, or holding a lease flagged for manual intervention.
    public var isAnomaly: Bool { isQuarantined || attention != nil }

    /// The latest anomaly explanation, if any.
    public var anomalyReason: String? {
        if let attention = attention {
            return attention.reason ?? attention.message
        }
        return nil
    }
}

/// One coordinator claim from `device-library devices list`. `task` is
/// the borrower purpose label recorded at borrow time, surfaced from the
/// request body by the coordinator: "" when the loan carried no label,
/// and absent entirely from older coordinators.
public struct Claim: Codable, Equatable {
    public let key: String
    public let device: String?
    public let state: String?
    public let task: String?
}

public extension Sequence where Element == Claim {
    /// First non-empty borrower purpose label among claims on the device.
    func task(forDevice id: String) -> String? {
        first(where: { $0.device == id && !($0.task ?? "").isEmpty })?.task
    }
}

public extension Device {
    /// The device-record task is authoritative; claims keep older coordinators
    /// and emulator responses readable while they transition to device tasks.
    func borrowTask(fallbackClaims claims: [Claim]) -> String? {
        if let task, !task.isEmpty { return task }
        return claims.task(forDevice: id)
    }
}

/// Result payload of `device-library devices list`.
public struct DevicesPayload: Decodable, Equatable {
    public let devices: [Device]
    public let claims: [Claim]
    public let inventoryComplete: Bool?

    enum CodingKeys: String, CodingKey {
        case devices, claims
        case inventoryComplete = "inventory_complete"
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        devices = try container.decode([Device].self, forKey: .devices)
        // Older coordinators omit claims entirely; treat as "no labels".
        claims = try container.decodeIfPresent([Claim].self, forKey: .claims) ?? []
        inventoryComplete = try container.decodeIfPresent(Bool.self, forKey: .inventoryComplete)
    }
}

/// Result payload of `device-library doctor`.
public struct Doctor: Codable, Equatable {
    public let state: String?
    public let inventoryComplete: Bool?
    public let observationReason: String?
    public let isolatedDevices: [String: String]?
    public let maintenance: Maintenance?

    public struct Maintenance: Codable, Equatable {
        public let control: Loop?
        public let executor: Loop?

        public struct Loop: Codable, Equatable {
            public let state: String?
            public let lastError: String?

            enum CodingKeys: String, CodingKey {
                case state
                case lastError = "last_error"
            }
        }
    }

    enum CodingKeys: String, CodingKey {
        case state
        case inventoryComplete = "inventory_complete"
        case observationReason = "observation_reason"
        case isolatedDevices = "isolated_devices"
        case maintenance
    }

    /// Quarantine/isolation reason recorded by the coordinator for a
    /// device, when the device entry itself carries none.
    public func isolationReason(for deviceID: String) -> String? {
        isolatedDevices?[deviceID]
    }
}

/// Result payload of the operator `reconcile` command. When the
/// coordinator could not finish a fresh observation it instead returns
/// `complete == false` plus a `reason`, and the device stays untouched.
public struct ReconcileResult: Decodable, Equatable {
    public let state: String?
    public let occupancyRetained: Bool?
    public let complete: Bool?
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case state, complete, reason
        case occupancyRetained = "occupancy_retained"
    }
}

/// Combined read model for one refresh pass.
public struct DeviceSnapshot: Equatable {
    public let devices: [Device]
    public let claims: [Claim]
    public let inventoryComplete: Bool?
    public let doctor: Doctor?

    /// The borrower purpose label (正在做啥) claimed for the device.
    public func task(forDevice id: String) -> String? {
        guard let device = devices.first(where: { $0.id == id }) else {
            return claims.task(forDevice: id)
        }
        return device.borrowTask(fallbackClaims: claims)
    }
}

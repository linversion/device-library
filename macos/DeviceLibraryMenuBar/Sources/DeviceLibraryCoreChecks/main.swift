import Foundation
import DeviceLibraryCore

/// Standalone validation harness for DeviceLibraryCore.
///
/// This host ships Command Line Tools without XCTest, so the checks live in
/// an executable instead of a test target: `swift run DeviceLibraryCoreChecks`
/// exits 0 when every check passes and 1 otherwise.
///
/// Covers the two things the menu bar app relies on: JSON parsing of the
/// `devices list` / `doctor` envelopes, and the exact reconcile invocation
/// (formal operator command, credential file, both attestations).

var failures = 0
var passed = 0

func check(_ condition: Bool, _ name: String) {
    if condition {
        passed += 1
        print("ok - \(name)")
    } else {
        failures += 1
        print("FAIL - \(name)")
    }
}

final class FakeRunner: CommandRunning, @unchecked Sendable {
    struct Call: Equatable {
        let executable: String
        let arguments: [String]
    }

    private(set) var calls: [Call] = []
    var responses: [Result<CommandOutput, CommandError>] = []

    func run(executable: String, arguments: [String]) throws -> CommandOutput {
        calls.append(Call(executable: executable, arguments: arguments))
        guard !responses.isEmpty else { throw CommandError.launchFailed("no stubbed response") }
        return try responses.removeFirst().get()
    }

    static func json(_ body: String, exitCode: Int32 = 0) -> Result<CommandOutput, CommandError> {
        .success(CommandOutput(stdout: Data(body.utf8), stderr: Data(), exitCode: exitCode))
    }
}

// Shape captured from a live `device-library devices list` reply.
let devicesListFixture = """
{
  "schema_version": 1, "ok": true,
  "library_id": "387beed6e7334a29a32390ba8e5773a1",
  "epoch": "324ec17b88bc452b80fd6befb89df966",
  "result": {
    "devices": [
      {
        "id": "4d39988de0e84d9dba565b2482a6033d",
        "kind": "emulator",
        "alias": "AOSP_ROOT_API35",
        "spec": {
          "avd_name": "AOSP_ROOT_API35",
          "avd_path": "/Users/x/.android/avd/AOSP_ROOT_API35.avd",
          "avd_identity": "abc",
          "sdk_root": "/Users/x/Library/Android/sdk",
          "capabilities": {"api": "35"}
        },
        "state": "available",
        "fence": 86,
        "observation": {"online": false, "identity": "abc"},
        "observed": 1795611255.746474,
        "version": 153066,
        "attention": null
      },
      {
        "id": "13a6744c1152447da5e495f87c8ae4b7",
        "kind": "emulator",
        "alias": "NativeListV1_API35",
        "spec": {"avd_name": "NativeListV1_API35", "capabilities": {"api": "35"}},
        "state": "quarantined",
        "fence": 4,
        "observation": {"serial": "emulator-5554", "transport": "4", "online": true,
                        "avd": "NativeListV1_API35", "identity": "def"},
        "observed": 1795611255.746688,
        "version": 12546,
        "attention": {
          "state": "manual_intervention_required",
          "lease": "L1", "request": "R1", "borrower": "alice",
          "session": "run-42", "task": "checkout-test",
          "reason": "borrower_process_exited",
          "occupancy_retained": true,
          "message": "Lease unusable; stop all direct actions and streams.",
          "remedy": "Stop all direct actions/streams, return the lease with --stopped.",
          "reclaim": null
        }
      },
      {
        "id": "pixel-7",
        "kind": "physical",
        "alias": "Pixel 7",
        "spec": {"hardware_serial": "fixture-pixel", "model": "Pixel 7", "serials": ["fixture-pixel"]},
        "state": "loaned",
        "fence": 7,
        "observation": {"online": true, "serial": "fixture-pixel", "transport": "1", "identity": "fixture-pixel"},
        "observed": 1795611255.746700,
        "version": 7,
        "task": "Play Mahjong original mode through the end of level 6 on Pixel 7",
        "attention": null
      }
    ],
    "claims": [
      {"key": "emulator-5554", "device": "13a6744c1152447da5e495f87c8ae4b7", "state": "live", "task": "checkout-test"},
      {"key": "emulator-5556", "device": "4d39988de0e84d9dba565b2482a6033d", "state": "live", "task": ""}
    ],
    "inventory_complete": true
  }
}
"""

let doctorFixture = """
{
  "schema_version": 1, "ok": true,
  "result": {
    "state": "running",
    "inventory_complete": true,
    "observation_reason": null,
    "isolated_devices": {"13a6744c1152447da5e495f87c8ae4b7": "avd_identity_mismatch"},
    "claims": 1,
    "maintenance": {
      "control": {"state": "ok", "last_success": 1795611252.27, "last_duration": 0.004, "last_error": null},
      "executor": {"state": "ok", "last_success": 1795611251.40, "last_duration": 0.21, "last_error": null,
                   "in_flight": [], "queued": 0}
    }
  }
}
"""

func makeClient(_ runner: FakeRunner, credential: String = "/fake/operator.credential") -> DeviceLibraryClient {
    DeviceLibraryClient(runner: runner, cliPath: "/fake/device-library",
                        operatorCredentialPath: credential)
}

// 1. devices list parsing: devices, anomaly classification, attention detail.
do {
    let runner = FakeRunner()
    runner.responses = [FakeRunner.json(devicesListFixture)]
    let payload = try makeClient(runner).devices()
    check(payload.inventoryComplete == true, "devices list: inventory_complete parsed")
    check(payload.devices.count == 3, "devices list: three devices parsed")
    let healthy = payload.devices[0]
    check(healthy.alias == "AOSP_ROOT_API35" && healthy.state == "available" && !healthy.isAnomaly,
          "devices list: healthy device classified")
    check(healthy.observation?.online == false, "devices list: offline observation parsed")
    let broken = payload.devices[1]
    check(broken.isQuarantined && broken.isAnomaly, "devices list: quarantined device flagged as anomaly")
    check(broken.anomalyReason == "borrower_process_exited", "devices list: anomaly reason surfaced")
    check(broken.attention?.borrower == "alice", "devices list: attention borrower parsed")
    check(broken.observation?.serial == "emulator-5554", "devices list: serial parsed")
    let physical = payload.devices[2]
    let physicalTask = "Play Mahjong original mode through the end of level 6 on Pixel 7"
    check(physical.kind == "physical" && physical.task == physicalTask,
          "devices list: physical device task parsed")
    check(physical.borrowTask(fallbackClaims: payload.claims) == physicalTask,
          "menu task lookup: device task used when no claim exists")
    check(broken.borrowTask(fallbackClaims: payload.claims) == "checkout-test",
          "menu task lookup: emulator claim remains the fallback")
    let preferredDevice = try JSONDecoder().decode(Device.self, from: Data(
        #"{"id":"preferred","kind":"physical","alias":"Pixel 7","state":"loaned","task":"device task"}"#.utf8))
    let legacyClaim = try JSONDecoder().decode(Claim.self, from: Data(
        #"{"key":"legacy","device":"preferred","state":"live","task":"claim task"}"#.utf8))
    check(preferredDevice.borrowTask(fallbackClaims: [legacyClaim]) == "device task",
          "menu task lookup: device task takes precedence over claim")
    let blankDeviceTask = try JSONDecoder().decode(Device.self, from: Data(
        #"{"id":"preferred","kind":"physical","alias":"Pixel 7","state":"loaned","task":""}"#.utf8))
    check(blankDeviceTask.borrowTask(fallbackClaims: [legacyClaim]) == "claim task",
          "menu task lookup: blank device task falls back to claim")
    check(payload.claims.count == 2, "devices list: claims parsed")
    check(payload.claims[0].task == "checkout-test", "devices list: claim task label parsed")
    check(payload.claims[1].task == "", "devices list: unlabeled claim task parsed as empty")
    check(payload.claims.task(forDevice: "13a6744c1152447da5e495f87c8ae4b7") == "checkout-test",
          "claims: task lookup by device")
    check(payload.claims.task(forDevice: "4d39988de0e84d9dba565b2482a6033d") == nil,
          "claims: unlabeled device has no task (menu shows 未标注)")
    check(payload.claims.task(forDevice: "unknown") == nil,
          "claims: unclaimed device has no task")
    check(runner.calls == [FakeRunner.Call(executable: "/fake/device-library",
                                           arguments: ["devices", "list"])],
          "devices list: exact CLI invocation")
} catch {
    check(false, "devices list parsing threw: \(error)")
}

// 2. doctor parsing: service state and per-device isolation reasons.
do {
    let runner = FakeRunner()
    runner.responses = [FakeRunner.json(doctorFixture)]
    let doctor = try makeClient(runner).doctor()
    check(doctor.state == "running", "doctor: state parsed")
    check(doctor.isolationReason(for: "13a6744c1152447da5e495f87c8ae4b7") == "avd_identity_mismatch",
          "doctor: per-device isolation reason parsed")
    check(doctor.isolationReason(for: "unknown") == nil, "doctor: unknown device has no isolation reason")
    check(doctor.maintenance?.executor?.state == "ok", "doctor: maintenance loop state parsed")
} catch {
    check(false, "doctor parsing threw: \(error)")
}

// 3. a legacy devices list reply without claims decodes with none, and
//    the snapshot read model carries task labels through.
do {
    let runner = FakeRunner()
    runner.responses = [FakeRunner.json(
        #"{"schema_version":1,"ok":true,"result":{"devices":[],"inventory_complete":true}}"#)]
    let payload = try makeClient(runner).devices()
    check(payload.claims.isEmpty, "devices list: missing claims decodes as empty (legacy coordinator)")
} catch {
    check(false, "legacy devices list parsing threw: \(error)")
}

do {
    let runner = FakeRunner()
    runner.responses = [FakeRunner.json(devicesListFixture), FakeRunner.json(doctorFixture)]
    let snapshot = try makeClient(runner).snapshot()
    check(snapshot.task(forDevice: "13a6744c1152447da5e495f87c8ae4b7") == "checkout-test",
          "snapshot: emulator claim task carried through as fallback")
    check(snapshot.task(forDevice: "pixel-7") == "Play Mahjong original mode through the end of level 6 on Pixel 7",
          "snapshot: physical device task takes precedence")
    check(snapshot.task(forDevice: "4d39988de0e84d9dba565b2482a6033d") == nil,
          "snapshot: unlabeled device reads as no task (menu shows 未标注)")
} catch {
    check(false, "snapshot threw: \(error)")
}

// 4. reconcile builds the formal operator command with both attestations.
do {
    let credential = FileManager.default.temporaryDirectory
        .appendingPathComponent("op-\(UUID().uuidString).credential")
    FileManager.default.createFile(atPath: credential.path, contents: Data("token".utf8))
    defer { try? FileManager.default.removeItem(at: credential) }

    let runner = FakeRunner()
    runner.responses = [FakeRunner.json(#"{"schema_version":1,"ok":true,"result":{"state":"available","occupancy_retained":false}}"#)]
    let result = try makeClient(runner, credential: credential.path)
        .reconcile(deviceID: "dev-1", reason: "verified stopped")
    check(result.state == "available" && result.occupancyRetained == false,
          "reconcile: result parsed")
    check(runner.calls.count == 1 &&
          runner.calls[0].arguments == [
              "--credential-file", credential.path,
              "reconcile",
              "--device", "dev-1",
              "--reason", "verified stopped",
              "--old-client-stopped",
              "--old-operations-ended",
          ],
          "reconcile: exact formal operator invocation")
} catch {
    check(false, "reconcile threw: \(error)")
}

// 5. reconcile refuses before touching the CLI when the operator
//    credential file is missing.
do {
    let runner = FakeRunner()
    let client = makeClient(runner, credential: "/nonexistent/operator.credential")
    var caught: Error?
    do {
        _ = try client.reconcile(deviceID: "dev-1", reason: "x")
    } catch {
        caught = error
    }
    if case DeviceLibraryError.operatorCredentialMissing(let path)? = caught {
        check(path == "/nonexistent/operator.credential", "reconcile: missing credential refused with path")
    } else {
        check(false, "reconcile: missing credential refusal (\(String(describing: caught)))")
    }
    check(runner.calls.isEmpty, "reconcile: CLI never invoked without credential")
}

// 6. server refusal surfaces the reason and exit code.
do {
    let runner = FakeRunner()
    runner.responses = [FakeRunner.json(
        #"{"schema_version":1,"ok":false,"reason":"device_operation_in_progress","exit_code":5}"#,
        exitCode: 5)]
    var caught: Error?
    do {
        _ = try makeClient(runner).devices()
    } catch {
        caught = error
    }
    if case DeviceLibraryError.serverRefused(let reason, let code)? = caught {
        check(reason == "device_operation_in_progress" && code == 5,
              "refusal: reason and exit code surfaced")
    } else {
        check(false, "refusal: wrong error (\(String(describing: caught)))")
    }
}

// 7. non-JSON crash output surfaces stderr instead of a decode error.
do {
    let runner = FakeRunner()
    runner.responses = [.success(CommandOutput(stdout: Data("not json".utf8),
                                               stderr: Data("boom".utf8), exitCode: 6))]
    var caught: Error?
    do {
        _ = try makeClient(runner).devices()
    } catch {
        caught = error
    }
    if case DeviceLibraryError.nonZeroExit(let code, let stderr)? = caught {
        check(code == 6 && stderr == "boom", "crash: exit code and stderr surfaced")
    } else {
        check(false, "crash: wrong error (\(String(describing: caught)))")
    }
}

// 8. an incomplete observation during reconcile is reported, not mistaken
//    for success.
do {
    let credential = FileManager.default.temporaryDirectory
        .appendingPathComponent("op-\(UUID().uuidString).credential")
    FileManager.default.createFile(atPath: credential.path, contents: Data("token".utf8))
    defer { try? FileManager.default.removeItem(at: credential) }

    let runner = FakeRunner()
    runner.responses = [FakeRunner.json(
        #"{"schema_version":1,"ok":true,"result":{"complete":false,"reason":"observation_superseded","claims":1}}"#)]
    let result = try makeClient(runner, credential: credential.path)
        .reconcile(deviceID: "dev-1", reason: "x")
    check(result.complete == false && result.reason == "observation_superseded" && result.state == nil,
          "reconcile: incomplete observation surfaced")
} catch {
    check(false, "reconcile incomplete threw: \(error)")
}

print("\n\(passed) passed, \(failures) failed")
exit(failures == 0 ? 0 : 1)

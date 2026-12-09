// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "DeviceLibraryMenuBar",
    defaultLocalization: "en",
    platforms: [.macOS(.v13)],
    targets: [
        .target(
            name: "DeviceLibraryCore",
            path: "Sources/DeviceLibraryCore"
        ),
        .executableTarget(
            name: "DeviceLibraryStatusItem",
            path: "Sources/StatusItem",
            linkerSettings: [.linkedFramework("AppKit")]
        ),
        .executableTarget(
            name: "DeviceLibraryMenuBar",
            dependencies: ["DeviceLibraryCore", "DeviceLibraryStatusItem"],
            path: "Sources/DeviceLibraryMenuBar",
            resources: [.process("Icons"), .process("Localization")]
        ),
        .executableTarget(
            name: "DeviceLibraryCoreChecks",
            dependencies: ["DeviceLibraryCore"],
            path: "Sources/DeviceLibraryCoreChecks"
        ),
    ]
)

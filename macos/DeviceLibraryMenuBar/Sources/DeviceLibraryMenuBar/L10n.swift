import Foundation

enum L10n {
    // The CLI launcher and the installed menu app both load the SwiftPM resource bundle.
    private static let strings: Bundle = {
        let resources = Bundle.module
        let preferences = Locale.preferredLanguages + ["en"]
        let language = Bundle.preferredLocalizations(from: resources.localizations, forPreferences: preferences).first ?? "en"
        guard let path = resources.path(forResource: language, ofType: "lproj"),
              let localized = Bundle(path: path) else { return resources }
        return localized
    }()

    static func text(_ key: String) -> String {
        strings.localizedString(forKey: key, value: key, table: nil)
    }

    static func format(_ key: String, _ arguments: CVarArg...) -> String {
        String(format: text(key), locale: Locale.current, arguments: arguments)
    }
}

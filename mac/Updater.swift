// Finds a newer release on GitHub and installs it after the user asks for it.
// An update is only accepted when it carries this developer's Apple signature.
import AppKit
import CryptoKit
import Security

struct Release: Equatable {
    static let latest = URL(string: "https://api.github.com/repos/doghsiao412/Auto-IPSW-Downloader/releases/latest")!
    static let downloads = "https://github.com/doghsiao412/Auto-IPSW-Downloader/releases/download/"

    let version: String
    let page: URL
    let image: URL
    let sha256: String?

    /// Reads GitHub's answer. Returns nil when the release has no disk image for this app.
    init?(_ data: Data, downloads: String = Release.downloads) {
        guard let value = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              value["draft"] as? Bool != true, value["prerelease"] as? Bool != true,
              let tag = value["tag_name"] as? String, tag.range(of: #"^v\d+(\.\d+)+$"#, options: .regularExpression) != nil,
              let page = (value["html_url"] as? String).flatMap(URL.init(string:)), page.scheme == "https" else { return nil }
        let version = String(tag.dropFirst())
        let name = "Auto-IPSW-Downloader-Mac-\(version).dmg"
        guard let asset = (value["assets"] as? [[String: Any]])?.first(where: { $0["name"] as? String == name }),
              let link = asset["browser_download_url"] as? String, link.hasPrefix(downloads), let image = URL(string: link) else { return nil }
        self.version = version
        self.page = page
        self.image = image
        sha256 = (asset["digest"] as? String).flatMap { $0.hasPrefix("sha256:") ? String($0.dropFirst(7)) : nil }
    }

    static func isNewer(_ version: String, than current: String) -> Bool {
        let parts = { (text: String) in text.split(separator: ".").map { Int($0) ?? 0 } }
        let (a, b) = (parts(version), parts(current))
        for i in 0..<max(a.count, b.count) {
            let (x, y) = (i < a.count ? a[i] : 0, i < b.count ? b[i] : 0)
            if x != y { return x > y }
        }
        return false
    }
}

/// Throws unless the app at `url` is this app, signed by this developer with a Developer ID, and newer than `current`.
func verifyUpdate(at url: URL, version: String, current: String) throws {
    let rule = """
    anchor apple generic and identifier "com.doghsiao412.auto-ipsw-downloader.app" \
    and certificate 1[field.1.2.840.113635.100.6.2.6] and certificate leaf[field.1.2.840.113635.100.6.1.13] \
    and certificate leaf[subject.OU] = "P97GT4S4XG"
    """
    let values = try url.resourceValues(forKeys: [.isSymbolicLinkKey, .isDirectoryKey])
    var code: SecStaticCode?
    var requirement: SecRequirement?
    let flags = SecCSFlags(rawValue: kSecCSCheckAllArchitectures | kSecCSCheckNestedCode | kSecCSStrictValidate)
    guard values.isSymbolicLink != true, values.isDirectory == true,
          SecStaticCodeCreateWithPath(url as CFURL, [], &code) == errSecSuccess, let code,
          SecRequirementCreateWithString(rule as CFString, [], &requirement) == errSecSuccess, let requirement,
          SecStaticCodeCheckValidity(code, flags, requirement) == errSecSuccess else {
        throw ServiceError(message: "更新檔的開發者簽章不符，沒有安裝")
    }
    // The signature covers Info.plist, so an old signed release cannot pose as a new one.
    let info = NSDictionary(contentsOf: url.appendingPathComponent("Contents/Info.plist"))
    guard info?["CFBundleShortVersionString"] as? String == version, Release.isNewer(version, than: current) else {
        throw ServiceError(message: "更新檔的版本不符，沒有安裝")
    }
}

@MainActor
final class Updater: ObservableObject {
    enum State: Equatable { case none, available(Release), working(String), failed(String, Release) }

    @Published var state = State.none
    let current = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0"
    private var timer: Timer?

    func start() {
        guard timer == nil else { return }
        Task { await check() }
        timer = Timer.scheduledTimer(withTimeInterval: 6 * 3600, repeats: true) { [weak self] _ in
            Task { @MainActor in await self?.check() }
        }
    }

    /// Returns what to tell the user when they asked for the check themselves.
    @discardableResult
    func check() async -> String {
        if case .working = state { return "" }
        var request = URLRequest(url: Release.latest, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20)
        request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
        guard let (data, response) = try? await URLSession.shared.data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200 else { return "暫時無法檢查更新，請稍後再試" }
        guard let release = Release(data), Release.isNewer(release.version, than: current) else {
            state = .none
            return "目前已是最新版（\(current)）"
        }
        state = .available(release)
        return ""
    }

    func install(_ release: Release) async {
        if case .working = state { return }
        state = .working("正在下載 \(release.version)…")
        do {
            try relaunch(try await replaceApp(with: release))
        } catch {
            state = .failed(error.localizedDescription, release)
        }
    }

    /// Returns the updated app. Temporary files are gone by then, as relaunching ends this process.
    private func replaceApp(with release: Release) async throws -> URL {
        let files = FileManager.default
        let app = Bundle.main.bundleURL
        let parent = app.deletingLastPathComponent()
        guard app.pathExtension == "app", !app.path.hasPrefix("/Volumes/"), !app.path.contains("/AppTranslocation/"),
              files.isWritableFile(atPath: parent.path) else {
            throw ServiceError(message: "請先把 App 拖進「應用程式」再打開，才能自動更新")
        }
        let work = files.temporaryDirectory.appendingPathComponent("auto-ipsw-update-" + UUID().uuidString)
        try files.createDirectory(at: work, withIntermediateDirectories: true)
        defer { try? files.removeItem(at: work) }

        let (downloaded, response) = try await URLSession.shared.download(from: release.image)
        let image = work.appendingPathComponent("update.dmg")
        try files.moveItem(at: downloaded, to: image)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { throw ServiceError(message: "更新檔下載失敗，請稍後再試") }
        if let expected = release.sha256 {
            let actual = SHA256.hash(data: try Data(contentsOf: image)).map { String(format: "%02x", $0) }.joined()
            guard actual == expected.lowercased() else { throw ServiceError(message: "更新檔不完整，請再試一次") }
        }

        state = .working("正在檢查並安裝 \(release.version)…")
        let mount = work.appendingPathComponent("mount")
        let (attached, _) = await runTool("/usr/bin/hdiutil", ["attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mount.path, image.path])
        guard attached == 0 else { throw ServiceError(message: "更新檔無法開啟") }
        // Copied next to the app first: checked where it will be used, then swapped in one step.
        let staged = parent.appendingPathComponent(".Auto IPSW Downloader.update.app")
        try? files.removeItem(at: staged)
        defer { try? files.removeItem(at: staged) }
        let (copied, _) = await runTool("/usr/bin/ditto", [mount.appendingPathComponent("Auto IPSW Downloader.app").path, staged.path])
        _ = await runTool("/usr/bin/hdiutil", ["detach", "-force", mount.path])
        guard copied == 0 else { throw ServiceError(message: "更新檔無法複製") }
        try verifyUpdate(at: staged, version: release.version, current: current)
        _ = try files.replaceItemAt(app, withItemAt: staged)
        return app
    }

    private func relaunch(_ app: URL) throws {
        let helper = Process()
        helper.executableURL = URL(fileURLWithPath: "/bin/sh")
        helper.arguments = ["-c", "while /bin/kill -0 \"$0\" 2>/dev/null; do sleep 0.2; done; exec /usr/bin/open \"$1\"",
                            String(ProcessInfo.processInfo.processIdentifier), app.path]
        try helper.run()
        NSApp.terminate(nil)
    }
}

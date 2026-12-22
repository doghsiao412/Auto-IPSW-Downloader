"""Update checks in mac/Updater.swift: compiled with a small driver. No network and no installation."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DRIVER = '''
import Foundation
struct ServiceError: LocalizedError { let message: String; var errorDescription: String? { message } }
func runTool(_ path: String, _ arguments: [String]) async -> (Int32, String) { (1, "") }
@main struct Driver {
    static func main() {
        let input = try! JSONSerialization.jsonObject(with: FileHandle.standardInput.readDataToEndOfFile()) as! [String: Any]
        let newer = (input["versions"] as! [[String]]).map { Release.isNewer($0[0], than: $0[1]) }
        let found = (input["releases"] as! [String]).map { text -> [String] in
            guard let release = Release(text.data(using: .utf8)!) else { return [] }
            return [release.version, release.image.absoluteString, release.sha256 ?? ""]
        }
        var refused = false
        do { try verifyUpdate(at: URL(fileURLWithPath: input["app"] as! String), version: "9.0", current: "1.0") } catch { refused = true }
        print(String(data: try! JSONSerialization.data(withJSONObject: ["newer": newer, "found": found, "refused": refused]), encoding: .utf8)!)
    }
}
'''
LINK = 'https://github.com/doghsiao412/Auto-IPSW-Downloader/releases/download/v1.7/Auto-IPSW-Downloader-Mac-1.7.dmg'


def release(tag='v1.7', name='Auto-IPSW-Downloader-Mac-1.7.dmg', link=LINK, **kw):
    return json.dumps({'tag_name': tag, 'html_url': 'https://github.com/x', 'draft': False, 'prerelease': False,
                       'assets': [{'name': name, 'browser_download_url': link, 'digest': 'sha256:abc'}], **kw})


@unittest.skipUnless(shutil.which('xcrun'), 'needs the Swift compiler')
class UpdateChecks(unittest.TestCase):
    def test_versions_releases_and_unsigned_apps(self):
        versions = [('1.7', '1.6'), ('1.10', '1.9'), ('2.0', '1.9.9'), ('1.6.1', '1.6'), ('1.6', '1.6'), ('1.6.0', '1.6'), ('1.5', '1.6')]
        good = [release()]
        bad = [release(tag='latest'), release(prerelease=True), release(draft=True), release(assets=[]), release(name='Other.dmg'),
               release(link='https://github.com/someone-else/repo/releases/download/v1.7/a.dmg'), release(link='http://example.com/a.dmg'),
               '{"message": "Not Found"}', 'not json']
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / 'Driver.swift').write_text(DRIVER)
            app = base / 'Fake.app' / 'Contents'; app.mkdir(parents=True)
            (app / 'Info.plist').write_text('<plist version="1.0"><dict><key>CFBundleShortVersionString</key><string>9.0</string></dict></plist>')
            subprocess.run(['xcrun', 'swiftc', '-swift-version', '5', '-parse-as-library', '-target', 'arm64-apple-macos13.0',
                            str(ROOT / 'mac/Updater.swift'), str(base / 'Driver.swift'), '-o', str(base / 'driver')], check=True, capture_output=True)
            result = json.loads(subprocess.run([str(base / 'driver')], capture_output=True, text=True, check=True, input=json.dumps(
                {'versions': versions, 'releases': good + bad, 'app': str(app.parent)})).stdout)
        self.assertEqual(result['newer'], [True, True, True, True, False, False, False])
        self.assertEqual(result['found'], [['1.7', LINK, 'abc']] + [[]] * len(bad))
        self.assertTrue(result['refused'])


if __name__ == '__main__':
    unittest.main()

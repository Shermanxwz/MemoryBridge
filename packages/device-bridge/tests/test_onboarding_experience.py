"""Exercise browser delivery, retry identity and pinned package-cache failures."""
import hashlib
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import zipfile
from unittest.mock import patch
from urllib.parse import urlsplit

import bootstrap
import bridge
import onboarding_page
import windows_packages
import test_bootstrap as fixtures


class BrowserOnboardingTests(fixtures.BootstrapFixture):
    def setUp(self):
        super().setUp()
        self.server = bootstrap.make_server(self.controller, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def get(self, path):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=10)
        try:
            connection.request('GET', path)
            response = connection.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            connection.close()

    def test_page_contains_copyable_commands_and_does_not_register(self):
        status, body, headers = self.get(urlsplit(self.settings['setup_url']).path)
        self.assertEqual(status, 200)
        self.assertIn('复制 Linux 命令'.encode(), body)
        self.assertIn('下载安装文件'.encode(), body)
        self.assertIn(b'Preview', body.replace('预览版'.encode(), b'Preview'))
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertIn(onboarding_page._hash(onboarding_page.SCRIPT), headers['Content-Security-Policy'])
        self.assertIn(onboarding_page._hash(onboarding_page.STYLE), headers['Content-Security-Policy'])
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_wrong_capability_cannot_read_page(self):
        status, _, _ = self.get('/device-bridge/incorrect/setup')
        self.assertEqual(status, 404)

    def test_public_vendor_mirror_never_registers_or_returns_device_keys(self):
        with patch.object(bootstrap, 'cached_package', return_value=b'vendor-public-zip') as cached:
            status, body, _ = self.get('/device-bridge/packages/openssh.zip')
        self.assertEqual((status, body), (200, b'vendor-public-zip'))
        cached.assert_called_once_with(self.controller.state)
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_mirror_rejects_wrong_paths_and_queries_before_download(self):
        with patch.object(bootstrap, 'cached_package') as cached:
            for path in ('/device-bridge/wrong/openssh.zip', '/device-bridge/packages/openssh.zip?url=evil'):
                self.assertEqual(self.get(path)[0], 404)
        cached.assert_not_called()


class WindowsRetryTests(fixtures.BootstrapFixture):
    def test_legacy_pending_bundle_gets_current_scripts_without_rotating_identity(self):
        service = bootstrap.BootstrapService(self.controller)
        service.register('d' * 32, 'legacy-device', platform='windows')
        row = self.controller.records()[0]
        path = self.controller.state / 'bundles' / (row['name'] + '-windows.zip')
        files = self.windows_payload(path.read_bytes())
        config = json.loads(files['WindowsDeviceBridge/device.json'])
        config.pop('WindowsOpenSSH')
        config.pop('OpenSSHDownloadUrl')
        files['WindowsDeviceBridge/device.json'] = json.dumps(config).encode()
        files['WindowsDeviceBridge/scripts/Install-Bridge.ps1'] = b'# previous installer version'
        manifest = json.loads(files['WindowsDeviceBridge/manifest.json'])
        for name in ('device.json', 'scripts/Install-Bridge.ps1'):
            manifest['Files'][name] = hashlib.sha256(files['WindowsDeviceBridge/' + name]).hexdigest()
        files['WindowsDeviceBridge/manifest.json'] = json.dumps(manifest).encode()
        with zipfile.ZipFile(path, 'w') as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        saved = path.read_bytes()
        refreshed = self.windows_payload(service.register('d' * 32, 'legacy-device', platform='windows'))
        self.assertNotEqual(refreshed['WindowsDeviceBridge/scripts/Install-Bridge.ps1'], b'# previous installer version')
        refreshed_config = json.loads(refreshed['WindowsDeviceBridge/device.json'])
        self.assertEqual(refreshed_config['WindowsOpenSSH'], 'auto')
        for name, value in config.items():
            self.assertEqual(refreshed_config[name], value)
        for name in files:
            if '/keys/' in name:
                self.assertEqual(refreshed[name], files[name])
        self.assertEqual(len(self.controller.records()), 1)
        self.assertEqual(path.read_bytes(), saved)

    def test_new_windows_device_uses_auto_and_nonsecret_mirror(self):
        payload = bootstrap.BootstrapService(self.controller).register('a' * 32, 'win-test', platform='windows')
        files = self.windows_payload(payload)
        config = json.loads(files['WindowsDeviceBridge/device.json'])
        self.assertEqual(config['WindowsOpenSSH'], 'auto')
        self.assertEqual(config['OpenSSHDownloadUrl'], 'https://bridge.example.test/device-bridge/packages/openssh.zip')
        token = bootstrap.load_config(self.controller.state)['token']
        self.assertNotIn(token, config['OpenSSHDownloadUrl'])
        self.assertIn('WindowsDeviceBridge/scripts/OpenSSH.ps1', files)
        self.assertIn('WindowsDeviceBridge/openssh-runtime.json', files)

    def test_repeat_delivery_preserves_identity_keys_expiry_and_permissions(self):
        service = bootstrap.BootstrapService(self.controller)
        first = service.register('b' * 32, 'win-test', platform='windows')
        second = service.register('b' * 32, 'win-test', platform='windows')
        self.assertEqual(first, second)
        self.assertEqual(len(self.controller.records()), 1)
        row = self.controller.records()[0]
        saved = (self.controller.state / 'bundles' / (row['name'] + '-windows.zip')).read_bytes()
        before, after = self.windows_payload(saved), self.windows_payload(first)
        for name in before:
            if '/keys/' in name:
                self.assertEqual(before[name], after[name])
        before_config = json.loads(before['WindowsDeviceBridge/device.json'])
        after_config = json.loads(after['WindowsDeviceBridge/device.json'])
        for name in ('DeviceId', 'WindowsUser', 'AdminAccess', 'InstallBeforeUtc', 'ReversePort'):
            self.assertEqual(before_config[name], after_config[name])
        manifest = json.loads(after['WindowsDeviceBridge/manifest.json'])
        for name, digest in manifest['Files'].items():
            self.assertEqual(hashlib.sha256(after['WindowsDeviceBridge/' + name]).hexdigest(), digest)

    def test_explicit_system_mode_remains_system_when_controller_default_changes(self):
        bootstrap.configure(self.controller.state, 'https://bridge.example.test/device-bridge', windows_openssh='system')
        service = bootstrap.BootstrapService(self.controller)
        service.register('c' * 32, 'system-device', platform='windows')
        bootstrap.configure(self.controller.state, 'https://bridge.example.test/device-bridge', windows_openssh='auto')
        files = self.windows_payload(service.register('c' * 32, 'system-device', platform='windows'))
        self.assertEqual(json.loads(files['WindowsDeviceBridge/device.json'])['WindowsOpenSSH'], 'system')

    def test_invalid_mode_leaves_configuration_unchanged(self):
        path = self.controller.state / 'bootstrap/config.json'
        original = path.read_bytes()
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap.configure(self.controller.state, 'https://bridge.example.test/device-bridge', windows_openssh='latest')
        self.assertEqual(path.read_bytes(), original)

    def test_prepare_rejects_untrusted_mirror_before_creating_device(self):
        for url in ('http://example.test/file', 'https://user@example.test/file'):
            with self.assertRaises(bridge.BridgeError):
                self.controller.prepare('bad-url', None, None, False, openssh_download_url=url)
        self.assertEqual(self.controller.records(), [])


class FakeDownload(io.BytesIO):
    def geturl(self):
        return 'https://vendor.example.test/fixed.zip'


class PackageCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = b'fixed vendor package bytes'
        self.digest = hashlib.sha256(self.data).hexdigest()
        metadata = self.root / 'metadata.json'
        metadata.write_text(json.dumps({'Size': len(self.data), 'Sha256': self.digest,
                                        'DownloadUrl': 'https://vendor.example.test/fixed.zip'}))
        self.metadata = patch.object(windows_packages, 'MANIFEST', metadata)
        self.metadata.start()
        self.addCleanup(self.metadata.stop)

    def test_verified_cache_is_reused_without_network(self):
        with patch.object(windows_packages, 'urlopen', return_value=FakeDownload(self.data)) as download:
            self.assertEqual(windows_packages.cached_package(self.root), self.data)
            self.assertEqual(windows_packages.cached_package(self.root), self.data)
        download.assert_called_once()
        self.assertEqual((self.root / 'package-cache').stat().st_mode & 0o777, 0o700)

    def test_bad_hash_truncation_and_oversize_leave_no_download(self):
        for bad in (b'x' * len(self.data), self.data[:-1], self.data + b'x'):
            with self.subTest(data=bad), patch.object(windows_packages, 'urlopen', return_value=FakeDownload(bad)):
                with self.assertRaises(ValueError):
                    windows_packages.cached_package(self.root)
                self.assertEqual(list((self.root / 'package-cache').iterdir()), [])

    def test_corrupt_existing_cache_is_not_served(self):
        directory = self.root / 'package-cache'
        directory.mkdir()
        (directory / ('openssh-' + self.digest + '.zip')).write_bytes(b'x' * len(self.data))
        with patch.object(windows_packages, 'urlopen', return_value=FakeDownload(self.data)):
            self.assertEqual(windows_packages.cached_package(self.root), self.data)

    def test_symlink_cache_is_rejected_without_network(self):
        outside = self.root / 'outside'
        outside.mkdir()
        (self.root / 'package-cache').symlink_to(outside, target_is_directory=True)
        with patch.object(windows_packages, 'urlopen') as download:
            with self.assertRaises(ValueError):
                windows_packages.cached_package(self.root)
        download.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [])

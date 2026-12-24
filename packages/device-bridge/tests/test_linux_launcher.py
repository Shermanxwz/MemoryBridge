"""Run the generated Linux command with isolated package and network commands."""

import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import launchers


class LinuxLauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="device-bridge-launcher-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.downloads = self.directory / "downloads"
        self.downloads.mkdir()
        self.ca = self.directory / "ca-bundle.crt"
        self.ca.write_text("test certificate bundle\n")
        self.curl_available = self.directory / "curl-available"
        self.curl_available.touch()
        self.packages = self.directory / "packages.log"
        self.marker = self.directory / "installed"
        self.url_log = self.directory / "url.log"
        self.mode_log = self.directory / "download-mode.log"
        self.payload = self.directory / "bootstrap.sh"
        self.payload.write_text(
            '#!/bin/bash\nprintf "installed\\n" >> "$DB_TEST_MARKER"\n'
            'exit "${DB_TEST_INSTALL_STATUS:-0}"\n' + launchers.BOOTSTRAP_END + "\n")
        self.bin = self.directory / "bin"
        self.bin.mkdir()
        self.curl_stub = self.directory / "curl-stub"
        self.curl_stub.write_text(r'''#!/bin/sh
output=; last=
while [ "$#" -gt 0 ]; do
    case $1 in
        --output) output=$2; shift 2 ;;
        *) last=$1; shift ;;
    esac
done
printf '%s' "$last" > "$DB_TEST_URL_LOG"
stat -c %a -- "$output" > "$DB_TEST_MODE_LOG"
cat -- "$DB_TEST_PAYLOAD" > "$output"
if [ "$DB_TEST_CURL_STATUS" = signal ]; then kill -TERM "$PPID"; exit 1; fi
exit "$DB_TEST_CURL_STATUS"
''')
        self.curl_stub.chmod(0o755)

    def run_command(self, *, url="https://example.test/private/install.sh", uid="0",
                    manager="apt-get", curl_status="0", package_status="0", sudo="1",
                    install_status="0", bash_available=True, shell="sh"):
        # An allowlisted PATH runs the actual POSIX launcher; no real sudo,
        # package manager or network client can be reached by the fixtures.
        for path in self.bin.iterdir():
            path.unlink()
        for tool in ("sh", "mktemp", "stat", "cat", "rm", "grep", "ln"):
            executable = shutil.which(tool)
            self.assertIsNotNone(executable, tool)
            (self.bin / tool).symlink_to(executable)
        if shell == "busybox":
            (self.bin / "sh").unlink()
            (self.bin / "sh").write_text('#!/bin/sh\nexec "' + shutil.which("busybox") + '" sh "$@"\n')
            (self.bin / "sh").chmod(0o755)
        if bash_available:
            (self.bin / "bash").symlink_to(shutil.which("bash"))
        if self.curl_available.exists():
            (self.bin / "curl").symlink_to(self.curl_stub)
        (self.bin / "id").write_text('#!/bin/sh\nprintf "%s\\n" "$DB_TEST_UID"\n')
        (self.bin / "id").chmod(0o755)
        if sudo == "1":
            (self.bin / "sudo").write_text(
                '#!/bin/sh\nprintf "sudo\\n" >> "$DB_TEST_PACKAGES"\n'
                '[ "${1:-}" != -- ] || shift\nexport DB_TEST_UID=0\nexec "$@"\n')
            (self.bin / "sudo").chmod(0o755)
        if manager != "unavailable":
            package = self.bin / manager
            package.write_text(r'''#!/bin/sh
printf '%s\n' "$DB_TEST_MANAGER $*" >> "$DB_TEST_PACKAGES"
[ "$DB_TEST_PACKAGE_STATUS" = 0 ] || exit "$DB_TEST_PACKAGE_STATUS"
case " $* " in
    *' curl '*)
        : > "$DB_TEST_CURL_AVAILABLE"
        printf 'test CA\n' > "$DB_TEST_CA"
        [ -e "$DB_TEST_BIN/curl" ] || ln -s "$DB_TEST_CURL_STUB" "$DB_TEST_BIN/curl"
        ;;
esac
case " $* " in
    *' bash '*) [ -e "$DB_TEST_BIN/bash" ] || ln -s "$DB_TEST_BASH_EXE" "$DB_TEST_BIN/bash" ;;
esac
''')
            package.chmod(0o755)
        with patch.object(launchers, "CA_BUNDLES", (str(self.ca),)):
            command = launchers.linux_command(url)
        self.assertNotIn("\n", command)
        environment = dict(
            os.environ, PATH=str(self.bin),
            TMPDIR=str(self.downloads), DB_TEST_UID=uid,
            DB_TEST_MANAGER=manager, DB_TEST_CURL_STATUS=curl_status,
            DB_TEST_PACKAGE_STATUS=package_status, DB_TEST_INSTALL_STATUS=install_status,
            DB_TEST_CA=str(self.ca), DB_TEST_PACKAGES=str(self.packages),
            DB_TEST_CURL_AVAILABLE=str(self.curl_available), DB_TEST_MARKER=str(self.marker),
            DB_TEST_PAYLOAD=str(self.payload), DB_TEST_URL_LOG=str(self.url_log),
            DB_TEST_MODE_LOG=str(self.mode_log), DB_TEST_BIN=str(self.bin),
            DB_TEST_CURL_STUB=str(self.curl_stub), DB_TEST_BASH_EXE=shutil.which("bash"),
        )
        return subprocess.run([shutil.which("sh"), "-c", command], env=environment,
                              capture_output=True, text=True, timeout=15)

    def test_missing_curl_is_installed_before_download_for_supported_package_managers(self):
        for manager in ("apt-get", "dnf", "yum", "zypper", "pacman", "apk"):
            with self.subTest(manager=manager):
                self.curl_available.unlink(missing_ok=True)
                self.packages.unlink(missing_ok=True)
                self.marker.unlink(missing_ok=True)
                result = self.run_command(manager=manager)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("curl ca-certificates", self.packages.read_text())
                self.assertIn(manager, self.packages.read_text())
                self.assertTrue(self.marker.exists())
                self.assertEqual(list(self.downloads.iterdir()), [])

    def test_existing_curl_and_ca_skip_package_installation(self):
        result = self.run_command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.packages.exists())
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.mode_log.read_text().strip(), "600")

    def test_missing_bash_is_installed_before_running_the_download(self):
        result = self.run_command(bash_available=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("bash curl ca-certificates", self.packages.read_text())
        self.assertTrue(self.marker.exists())
        self.assertEqual(list(self.downloads.iterdir()), [])

    @unittest.skipUnless(shutil.which("busybox"), "BusyBox is not installed")
    def test_minimal_busybox_shell_bootstraps_missing_bash_and_curl(self):
        self.curl_available.unlink()
        result = self.run_command(bash_available=False, shell="busybox", manager="apk")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("apk add --no-cache bash curl ca-certificates", self.packages.read_text())
        self.assertTrue(self.marker.exists())

    def test_missing_ca_is_installed_even_when_curl_exists(self):
        self.ca.unlink()
        result = self.run_command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("apt-get update", self.packages.read_text())
        self.assertIn("curl ca-certificates", self.packages.read_text())

    def test_normal_user_is_elevated_once_without_requiring_sudo_i(self):
        result = self.run_command(uid="1000")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.packages.read_text().splitlines(), ["sudo"])
        self.assertTrue(self.marker.exists())

    def test_normal_user_without_sudo_gets_actionable_error_before_download(self):
        result = self.run_command(uid="1000", sudo="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("root or install sudo", result.stderr)
        self.assertFalse(self.url_log.exists())
        self.assertFalse(self.marker.exists())

    def test_private_url_is_literal_and_not_interpreted_as_shell_code(self):
        injected = self.directory / "injected"
        url = f"https://example.test/a'b;$(touch {injected})/install.sh"
        result = self.run_command(url=url)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.url_log.read_text(), url)
        self.assertFalse(injected.exists())
        self.assertNotIn(url, result.stdout + result.stderr)

    def test_failed_download_is_not_executed_and_preserves_exit_status(self):
        result = self.run_command(curl_status="22")
        self.assertEqual(result.returncode, 22, result.stderr)
        self.assertFalse(self.marker.exists())
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_incomplete_http_success_is_not_executed(self):
        self.payload.write_text('printf "should not run\\n" > "$DB_TEST_MARKER"\n')
        result = self.run_command()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("download is incomplete", result.stderr)
        self.assertFalse(self.marker.exists())
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_failed_installation_preserves_exit_status_and_cleans_download(self):
        result = self.run_command(install_status="17")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_failed_package_installation_does_not_download(self):
        self.curl_available.unlink()
        result = self.run_command(package_status="53")
        self.assertEqual(result.returncode, 53, result.stderr)
        self.assertFalse(self.url_log.exists())
        self.assertFalse(self.marker.exists())

    def test_missing_package_manager_has_clear_error_and_does_not_download(self):
        self.curl_available.unlink()
        result = self.run_command(manager="unavailable")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("with your package manager", result.stderr)
        self.assertFalse(self.url_log.exists())
        self.assertFalse(self.marker.exists())

    def test_termination_cleans_private_download_without_executing_it(self):
        result = self.run_command(curl_status="signal")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(self.marker.exists())
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_non_https_installation_url_is_rejected(self):
        with self.assertRaises(ValueError):
            launchers.linux_command("http://example.test/install.sh")

    def test_installation_url_cannot_break_the_one_line_command(self):
        for separator in ("\n", "\r", "\x00", "\x7f"):
            with self.subTest(separator=repr(separator)), self.assertRaises(ValueError):
                launchers.linux_command("https://example.test/a" + separator + "b/install.sh")


if __name__ == "__main__":
    unittest.main()

"""Run only the sudo prerequisite helper with isolated package-manager functions."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class LinuxAdminDependencyTests(unittest.TestCase):
    def run_scenario(self, *, administrator=True, sudo=True, visudo=True,
                     manager="apt-get", fail=False, installed=True):
        # Sourcing the real installer defines helpers; its guarded main is not run.
        # Every package manager and sudo availability probe is intercepted below.
        script = r'''
source "$DB_TEST_INSTALLER"
ADMIN_ACCESS=$DB_TEST_ADMIN
available_sudo=$DB_TEST_SUDO
available_visudo=$DB_TEST_VISUDO
command() {
    if [[ ${1:-} == -v ]]; then
        case ${2:-} in
            sudo) [[ $available_sudo == 1 ]]; return ;;
            visudo) [[ $available_visudo == 1 ]]; return ;;
            apt-get|dnf|yum|zypper|pacman|apk)
                [[ $2 == "$DB_TEST_MANAGER" ]]; return ;;
        esac
    fi
    builtin command "$@"
}
package() {
    printf '%s\n' "$*" >> "$DB_TEST_LOG"
    [[ $DB_TEST_FAIL == 0 ]] || return 31
    if [[ $DB_TEST_INSTALLED == 1 ]]; then
        available_sudo=1
        available_visudo=1
    fi
}
apt-get() { package apt-get "$@"; }
dnf() { package dnf "$@"; }
yum() { package yum "$@"; }
zypper() { package zypper "$@"; }
pacman() { package pacman "$@"; }
apk() { package apk "$@"; }
install_admin_dependencies
'''
        with tempfile.TemporaryDirectory(prefix="devicebridge-sudo-") as temp:
            log = Path(temp) / "packages.log"
            env = dict(os.environ, DB_TEST_INSTALLER=str(ROOT / "linux/install.sh"),
                       DB_TEST_ADMIN=str(administrator).lower(), DB_TEST_SUDO=str(int(sudo)),
                       DB_TEST_VISUDO=str(int(visudo)), DB_TEST_MANAGER=manager,
                       DB_TEST_FAIL=str(int(fail)), DB_TEST_INSTALLED=str(int(installed)),
                       DB_TEST_LOG=str(log))
            result = subprocess.run(["bash", "-c", script], env=env, capture_output=True,
                                    text=True, timeout=10)
            return result, log.read_text().splitlines() if log.exists() else []

    def test_ordinary_access_does_not_install_sudo(self):
        result, calls = self.run_scenario(administrator=False, sudo=False, visudo=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])

    def test_existing_sudo_and_visudo_skip_package_manager(self):
        result, calls = self.run_scenario()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])

    def test_root_install_automatically_supplies_authorized_sudo(self):
        for manager in ("apt-get", "dnf", "yum", "zypper", "pacman", "apk"):
            with self.subTest(manager=manager):
                result, calls = self.run_scenario(sudo=False, visudo=False, manager=manager)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 1)
                self.assertTrue(calls[0].startswith(manager + " "))
                self.assertTrue(calls[0].endswith(" sudo"))

    def test_missing_visudo_is_repaired_even_when_sudo_exists(self):
        result, calls = self.run_scenario(visudo=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)

    def test_failed_installation_returns_actionable_error(self):
        result, calls = self.run_scenario(sudo=False, visudo=False, fail=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("apt-get install sudo failed", result.stderr)
        self.assertEqual(len(calls), 2)  # Initial install and failed index refresh.

    def test_package_success_without_required_binaries_is_not_success(self):
        result, _ = self.run_scenario(sudo=False, visudo=False, installed=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("still missing after package install", result.stderr)

    def test_unknown_package_manager_stops_without_installing(self):
        result, calls = self.run_scenario(sudo=False, visudo=False, manager="unavailable")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("install sudo with your package manager", result.stderr)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()

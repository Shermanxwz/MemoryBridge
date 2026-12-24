"""Unit tests for controller-side GUI (cua-driver) management and private registry export."""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import stat
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import bridge
import device_gui
import device_gui_registry


class RelayAndManifestTests(unittest.TestCase):
    def setUp(self):
        self.pin = "ssh-ed25519 " + "A" * 68
        # Build a valid 51-byte base64 Ed25519 key blob
        import base64
        self.key = "ssh-ed25519 " + base64.b64encode(b"\x00" * 51).decode("ascii")

    def test_relay_authorization_preserves_legacy_and_supports_extra_gui_port(self):
        single = bridge.relay_authorization(self.key, 23002, "win-a")
        self.assertEqual(
            single,
            f'restrict,port-forwarding,permitlisten="127.0.0.1:23002",command="/usr/sbin/nologin" {self.key} DeviceBridge:v1:win-a\n',
        )
        dual = bridge.relay_authorization(self.key, 23002, "win-a", extra_ports=(23502,))
        self.assertEqual(
            dual,
            f'restrict,port-forwarding,permitlisten="127.0.0.1:23002",permitlisten="127.0.0.1:23502",command="/usr/sbin/nologin" {self.key} DeviceBridge:v1:win-a\n',
        )
        with self.assertRaises(bridge.BridgeError):
            bridge.relay_authorization(self.key, 23002, "win-a", extra_ports=(80,))

    def test_pinned_cua_runtime_manifests_validate(self):
        win = device_gui.load_runtime_manifest("windows")
        lin = device_gui.load_runtime_manifest("linux")
        self.assertEqual(win["Version"], "0.71.1")
        self.assertEqual(lin["Version"], "0.71.1")
        self.assertEqual(win["SignerOrganization"], "Cua AI, Inc.")
        self.assertIn("cua-driver.exe", win["Files"])
        self.assertIn("cua-driver-uia.exe", win["Files"])
        self.assertIn("cua-driver", lin["Files"])
        for plat, manifest in (("windows", win), ("linux", lin)):
            cached = device_gui.cached_archive_path(Path("/var/lib/device-bridge-controller"), manifest)
            if cached.is_file():
                if plat == "windows":
                    with zipfile.ZipFile(cached) as zf:
                        actual = {i.filename: hashlib.sha256(zf.read(i.filename)).hexdigest()
                                  for i in zf.infolist() if not i.is_dir()}
                else:
                    with tarfile.open(cached, "r:gz") as tf:
                        actual = {m.name: hashlib.sha256(tf.extractfile(m).read()).hexdigest()
                                  for m in tf.getmembers() if m.isfile()}
                self.assertEqual(manifest["Files"], actual)

    def test_windows_and_linux_gui_bundles_have_verified_manifests_and_disable_telemetry(self):
        win_manifest = device_gui.load_runtime_manifest("windows")
        token = secrets.token_hex(32)
        zbytes = device_gui.build_windows_gui_bundle(
            device_id="win-pilot",
            gui_port=23501,
            local_port=22123,
            token=token,
            permission_mode="standard",
            interactive_user="",
            elevated=False,
            manifest=win_manifest,
        )
        with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
            names = set(zf.namelist())
            self.assertIn("gui-manifest.json", names)
            pkg_manifest = json.loads(zf.read("gui-manifest.json"))
            self.assertEqual(set(pkg_manifest["Files"]), names - {"gui-manifest.json"})
            for rel, expected in pkg_manifest["Files"].items():
                self.assertEqual(hashlib.sha256(zf.read(rel)).hexdigest(), expected)
            run_gui = zf.read("scripts/Run-Gui.ps1").decode("utf-8")
            self.assertIn("CUA_DRIVER_RS_TELEMETRY_ENABLED", run_gui)
            self.assertIn("CUA_TELEMETRY_ENABLED", run_gui)
            self.assertIn("CUA_DRIVER_RS_MCP_HTTP_TOKEN", run_gui)
            install_gui = zf.read("scripts/Install-Gui.ps1").decode("utf-8")
            self.assertIn("Test-CuaAuthenticodeSignature", install_gui)

        lin_manifest = device_gui.load_runtime_manifest("linux")
        tbytes = device_gui.build_linux_gui_bundle(
            device_id="lin-pilot",
            gui_port=23502,
            local_port=22123,
            token=token,
            permission_mode="standard",
            interactive_user="",
            manifest=lin_manifest,
        )
        with tarfile.open(fileobj=io.BytesIO(tbytes), mode="r:gz") as tf:
            members = {m.name: tf.extractfile(m).read() for m in tf.getmembers() if m.isfile()}
            pkg_manifest = json.loads(members["gui-manifest.json"])
            self.assertEqual(set(pkg_manifest["Files"]), set(members) - {"gui-manifest.json"})
            for rel, expected in pkg_manifest["Files"].items():
                self.assertEqual(hashlib.sha256(members[rel]).hexdigest(), expected)


class ControllerGuiLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.export_dir = self.root / "gui-export"
        self.export_dir.mkdir(mode=0o700)
        self.auth_keys = self.root / "authorized_keys"
        self.auth_keys.write_text("", encoding="utf-8")
        import base64
        host_pin = "ssh-ed25519 " + base64.b64encode(b"\x01" * 51).decode("ascii")
        bridge.write_private(
            self.state / "relay.json",
            json.dumps({
                "relay_host": "198.51.100.42",
                "relay_port": 22,
                "relay_user": "wdb-relay",
                "relay_host_key": host_pin,
                "authorized_keys": str(self.auth_keys),
            }),
        )
        bridge.write_private(
            self.state / "gui-export.json",
            json.dumps({"output": str(self.export_dir / "registry.json")}),
        )
        self.controller = bridge.Controller(self.state)
        self.controller.prepare("win-pilot", None, None, admin=True, platform="windows")

    def tearDown(self):
        self.tmp.cleanup()

    def test_gui_enable_disable_and_revoke_lifecycle(self):
        res = device_gui.gui_enable(self.controller, "win-pilot", no_remote_install=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["gui_enabled"])
        gui_port = res["gui_port"]
        self.assertIn(gui_port, device_gui.GUI_PORTS)

        # Verify relay authorized_keys contains BOTH reverse_port and gui_port permitlisten directives.
        auth_text = self.auth_keys.read_text(encoding="utf-8")
        row = self.controller.record("win-pilot")
        self.assertIn(f'permitlisten="127.0.0.1:{row["reverse_port"]}"', auth_text)
        self.assertIn(f'permitlisten="127.0.0.1:{gui_port}"', auth_text)

        # Verify private token file permissions & exported registry permissions/contents.
        token_path = self.state / "devices" / "win-pilot" / "gui-token"
        self.assertEqual(stat.S_IMODE(token_path.stat().st_mode), 0o600)
        reg_path = self.export_dir / "registry.json"
        self.assertEqual(stat.S_IMODE(reg_path.stat().st_mode), 0o600)
        reg = device_gui_registry.read_gui_registry(reg_path)
        self.assertEqual(len(reg["devices"]), 1)
        self.assertEqual(reg["devices"][0]["device_name"], "win-pilot")
        self.assertEqual(reg["devices"][0]["gui_port"], gui_port)
        self.assertEqual(reg["devices"][0]["token"], token_path.read_text().strip())

        # Unrestricted without explicit bypass acknowledgement must fail closed.
        with self.assertRaises(bridge.BridgeError):
            device_gui.gui_enable(
                self.controller,
                "win-pilot",
                permission_mode="unrestricted",
                dangerously_bypass_approvals=False,
                no_remote_install=True,
            )

        # Disable GUI: primary SSH permitlisten stays intact, gui_port grant and registry entry removed.
        with patch.object(bridge, "run", return_value=""):
            dis = device_gui.gui_disable(self.controller, "win-pilot", keep_remote=True)
        self.assertTrue(dis["ok"])
        self.assertFalse(dis["gui_enabled"])
        auth_after = self.auth_keys.read_text(encoding="utf-8")
        self.assertIn(f'permitlisten="127.0.0.1:{row["reverse_port"]}"', auth_after)
        self.assertNotIn(f'permitlisten="127.0.0.1:{gui_port}"', auth_after)
        self.assertFalse(token_path.exists())
        reg_after = device_gui_registry.read_gui_registry(reg_path)
        self.assertEqual(reg_after["devices"], [])

    def test_revoke_removes_both_ssh_and_gui_grants_and_registry(self):
        en = device_gui.gui_enable(self.controller, "win-pilot", no_remote_install=True)
        reg_path = self.export_dir / "registry.json"
        self.assertEqual(len(device_gui_registry.read_gui_registry(reg_path)["devices"]), 1)

        with patch.object(bridge, "run", return_value=""):
            rev = self.controller.revoke("win-pilot")
        self.assertTrue(rev["ok"])
        self.assertEqual(self.auth_keys.read_text(encoding="utf-8"), "")
        self.assertEqual(device_gui_registry.read_gui_registry(reg_path)["devices"], [])
        self.assertFalse((self.state / "devices" / "win-pilot" / "gui-token").exists())
        self.assertGreater(en["gui_port"], 0)

    def test_registry_rejects_world_readable_and_symlinks(self):
        device_gui.gui_enable(self.controller, "win-pilot", no_remote_install=True)
        reg_path = self.export_dir / "registry.json"
        reg_path.chmod(0o644)
        with self.assertRaisesRegex(device_gui_registry.GuiRegistryError, "gui_registry_unsafe_permissions"):
            device_gui_registry.read_gui_registry(reg_path)
        reg_path.chmod(0o600)
        link = self.export_dir / "link.json"
        link.symlink_to(reg_path)
        with self.assertRaises(device_gui_registry.GuiRegistryError):
            device_gui_registry.read_gui_registry(link)

    def test_gui_sync_auto_enables_online_defers_offline_and_respects_opt_out(self):
        self.controller.prepare("win-offline", None, None, admin=True, platform="windows")
        self.controller.prepare("win-optout", None, None, admin=True, platform="windows")
        # Mark win-optout as manually disabled (opt_out=True)
        with patch.object(bridge, "run", return_value=""):
            device_gui.gui_disable(self.controller, "win-optout", keep_remote=True, opt_out=True)

        online_port = self.controller.record("win-pilot")["reverse_port"]
        with patch.object(device_gui, "_probe_loopback_port", side_effect=lambda p, timeout=1.0: p == online_port):
            dry = device_gui.gui_sync(self.controller, dry_run=True)
            self.assertEqual(dry["would_enable"], ["win-pilot"])
            self.assertEqual(dry["opted_out"], ["win-optout"])
            self.assertEqual([d["device"] for d in dry["deferred"]], ["win-offline"])

            synced = device_gui.gui_sync(self.controller, no_remote_install=True)
            self.assertTrue(synced["ok"])
            self.assertEqual([e["device"] for e in synced["enabled"]], ["win-pilot"])
            self.assertEqual(synced["opted_out"], ["win-optout"])
            self.assertEqual([d["device"] for d in synced["deferred"]], ["win-offline"])

            # Second sync sees win-pilot already enabled and does not re-run it
            synced2 = device_gui.gui_sync(self.controller, no_remote_install=True)
            self.assertEqual(synced2["already_enabled"], ["win-pilot"])
            self.assertEqual(synced2["enabled"], [])

    def test_bootstrap_package_url_resolution(self):
        self.assertIsNone(device_gui.bootstrap_package_url(self.state, "windows"))
        boot_dir = self.state / "bootstrap"
        boot_dir.mkdir(mode=0o700, exist_ok=True)
        (boot_dir / "config.json").write_text(
            json.dumps({"public_url": "https://api.example.test/device-bridge"}), encoding="utf-8"
        )
        self.assertEqual(
            device_gui.bootstrap_package_url(self.state, "windows"),
            "https://api.example.test/device-bridge/packages/cua-driver-windows-x64.zip",
        )
        self.assertEqual(
            device_gui.bootstrap_package_url(self.state, "linux"),
            "https://api.example.test/device-bridge/packages/cua-driver-linux-x64.tar.gz",
        )


if __name__ == "__main__":
    unittest.main()

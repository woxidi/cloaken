"""Unit tests for cloaken."""

from __future__ import annotations

import contextlib
import io
import os
import plistlib
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import cloaken


def create_app_bundle(
    root: Path,
    name: str,
    info: dict[str, Any] | None = None,
    *,
    fmt: plistlib.PlistFormat = plistlib.FMT_XML,
    backup_info: dict[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Create a minimal .app bundle in root and return (app_path, plist_path)."""
    app_path = root / name
    contents_dir = app_path / "Contents"
    contents_dir.mkdir(parents=True, exist_ok=True)
    plist_path = contents_dir / "Info.plist"
    payload = info if info is not None else {"CFBundleName": name.removesuffix(".app")}
    plist_path.write_bytes(plistlib.dumps(payload, fmt=fmt))
    if backup_info is not None:
        (contents_dir / "Info.plist.bak").write_bytes(plistlib.dumps(backup_info, fmt=fmt))
    return app_path, plist_path


class IsolatedCloakenTestCase(unittest.TestCase):
    """Base test case isolating state file and blocking accidental subprocess/kill calls."""

    def setUp(self) -> None:
        super().setUp()
        self._state_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._state_tmp.cleanup)
        self.state_file = Path(self._state_tmp.name) / "state.json"

        env_patch = mock.patch.dict(os.environ, {"CLOAKEN_STATE_FILE": str(self.state_file)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("XDG_CONFIG_HOME", None)
        os.environ.pop("CLOAKEN_IDENTITY", None)

        def _fail_subprocess(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(
                f"Unexpected subprocess.run call: args={args!r}, kwargs={kwargs!r}"
            )

        def _fail_kill(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError(f"Unexpected os.kill call: args={args!r}, kwargs={kwargs!r}")

        sub_patch = mock.patch.object(cloaken.subprocess, "run", side_effect=_fail_subprocess)
        sub_patch.start()
        self.addCleanup(sub_patch.stop)

        kill_patch = mock.patch.object(cloaken.os, "kill", side_effect=_fail_kill)
        kill_patch.start()
        self.addCleanup(kill_patch.stop)


class HelperTests(IsolatedCloakenTestCase):
    def test_is_lsuielement_enabled(self) -> None:
        self.assertTrue(cloaken.is_lsuielement_enabled({"LSUIElement": True}))
        self.assertFalse(cloaken.is_lsuielement_enabled({"LSUIElement": False}))
        self.assertTrue(cloaken.is_lsuielement_enabled({"LSUIElement": 1}))
        self.assertFalse(cloaken.is_lsuielement_enabled({"LSUIElement": 0}))
        self.assertTrue(cloaken.is_lsuielement_enabled({"LSUIElement": "1"}))
        self.assertTrue(cloaken.is_lsuielement_enabled({"LSUIElement": "true"}))
        self.assertTrue(cloaken.is_lsuielement_enabled({"LSUIElement": "YES"}))
        self.assertTrue(cloaken.is_lsuielement_enabled({"LSUIElement": " yes "}))
        self.assertFalse(cloaken.is_lsuielement_enabled({"LSUIElement": "0"}))
        self.assertFalse(cloaken.is_lsuielement_enabled({"LSUIElement": "false"}))
        self.assertFalse(cloaken.is_lsuielement_enabled({"LSUIElement": "no"}))
        self.assertFalse(cloaken.is_lsuielement_enabled({"LSUIElement": None}))
        self.assertFalse(cloaken.is_lsuielement_enabled({"LSUIElement": []}))
        self.assertFalse(cloaken.is_lsuielement_enabled({}))

    def test_is_protected_system_app(self) -> None:
        self.assertTrue(cloaken.is_protected_system_app("/System/Applications/Music.app"))
        self.assertTrue(cloaken.is_protected_system_app("/System/Library/CoreServices/Finder.app"))
        self.assertFalse(cloaken.is_protected_system_app("/Applications/VLC.app"))
        self.assertFalse(cloaken.is_protected_system_app("~/Applications/MyApp.app"))

    def test_build_privileged_command(self) -> None:
        with mock.patch.object(cloaken, "is_running_as_root", return_value=False):
            self.assertEqual(
                cloaken.build_privileged_command(["xattr", "-rd", "k", "app"]),
                ["sudo", "xattr", "-rd", "k", "app"],
            )
        with mock.patch.object(cloaken, "is_running_as_root", return_value=True):
            self.assertEqual(
                cloaken.build_privileged_command(["xattr", "-rd", "k", "app"]),
                ["xattr", "-rd", "k", "app"],
            )

    def test_normalize_app_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(root, "Demo.app")

            normalized, found_plist = cloaken.normalize_app_path(f"{app_path}/")
            self.assertEqual(normalized, os.path.abspath(app_path))
            self.assertEqual(found_plist, os.path.abspath(plist_path))

            with mock.patch.dict(os.environ, {"HOME": str(root)}):
                home_norm, home_plist = cloaken.normalize_app_path("~/Demo.app")
                self.assertEqual(home_norm, os.path.abspath(app_path))
                self.assertEqual(home_plist, os.path.abspath(plist_path))

            with self.assertRaisesRegex(cloaken.CloakenError, "empty"):
                cloaken.normalize_app_path("")
            with self.assertRaisesRegex(cloaken.CloakenError, "empty"):
                cloaken.normalize_app_path("///")
            with self.assertRaisesRegex(cloaken.CloakenError, r"\.app"):
                cloaken.normalize_app_path(str(root / "NotAnApp"))
            with self.assertRaisesRegex(cloaken.CloakenError, "not found"):
                cloaken.normalize_app_path(str(root / "Missing.app"))

            incomplete = root / "Incomplete.app"
            incomplete.mkdir()
            with self.assertRaisesRegex(cloaken.CloakenError, "Info.plist not found"):
                cloaken.normalize_app_path(incomplete)

    def test_run_command_errors(self) -> None:
        failed = subprocess.CompletedProcess(["codesign"], 1, stdout="", stderr="boom")
        patch_fail = mock.patch.object(cloaken.subprocess, "run", return_value=failed)
        with patch_fail, self.assertRaisesRegex(cloaken.CloakenError, "boom"):
            cloaken.run_command(["codesign"], "Re-signing")

        failed_stdout = subprocess.CompletedProcess(["codesign"], 2, stdout="out err", stderr="")
        patch_stdout = mock.patch.object(cloaken.subprocess, "run", return_value=failed_stdout)
        with patch_stdout, self.assertRaisesRegex(cloaken.CloakenError, "out err"):
            cloaken.run_command(["codesign"], "Re-signing")

        patch_missing = mock.patch.object(
            cloaken.subprocess, "run", side_effect=FileNotFoundError("no")
        )
        err_ctx = self.assertRaisesRegex(cloaken.CloakenError, "command not found: xattr")
        with patch_missing, err_ctx:
            cloaken.run_command(["xattr"], "Removing quarantine")


class PlistIOTests(IsolatedCloakenTestCase):
    def test_xml_and_binary_format_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, xml_plist = create_app_bundle(root, "Xml.app", {"CFBundleName": "Xml"})
            _, bin_plist = create_app_bundle(
                root,
                "Bin.app",
                {"CFBundleName": "Bin"},
                fmt=plistlib.FMT_BINARY,
            )

            self.assertEqual(cloaken.detect_plist_format(xml_plist), plistlib.FMT_XML)
            self.assertEqual(cloaken.detect_plist_format(bin_plist), plistlib.FMT_BINARY)

            os.chmod(bin_plist, 0o640)
            data = cloaken.read_plist(bin_plist)
            data["LSUIElement"] = True
            cloaken.write_plist(bin_plist, data, fmt=plistlib.FMT_BINARY)

            self.assertEqual(cloaken.detect_plist_format(bin_plist), plistlib.FMT_BINARY)
            self.assertEqual(stat.S_IMODE(os.stat(bin_plist).st_mode), 0o640)
            self.assertEqual(cloaken.read_plist(bin_plist)["LSUIElement"], True)

    def test_write_plist_atomic_on_serialization_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, plist_path = create_app_bundle(root, "Safe.app", {"CFBundleName": "Safe"})
            original = plist_path.read_bytes()

            with self.assertRaisesRegex(cloaken.CloakenError, "serialize"):
                cloaken.write_plist(plist_path, {"Bad": object()})

            self.assertEqual(plist_path.read_bytes(), original)
            leftovers = list(plist_path.parent.glob("*.tmp"))
            self.assertEqual(leftovers, [])

    def test_read_plist_invalid_and_non_dict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "bad.plist"
            bad.write_bytes(b"not a plist")
            with self.assertRaisesRegex(cloaken.CloakenError, "Invalid plist"):
                cloaken.read_plist(bad)

            list_plist = root / "list.plist"
            list_plist.write_bytes(plistlib.dumps(["a", "b"]))
            with self.assertRaisesRegex(cloaken.CloakenError, "dictionary root"):
                cloaken.read_plist(list_plist)


class ToggleCloakingTests(IsolatedCloakenTestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, value in (
            ("extract_entitlements", None),
            ("refresh_launch_services", None),
            ("get_running_pid", None),
        ):
            patcher = mock.patch.object(cloaken, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_cloak_non_root_and_root_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(root, "Player.app", {"CFBundleName": "Player"})
            backup_path = plist_path.with_name("Info.plist.bak")

            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(cloaken, "is_running_as_root", return_value=False)
                )
                mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                changed = cloaken.toggle_cloaking(str(app_path))

            self.assertTrue(changed)
            self.assertTrue(backup_path.is_file())
            self.assertIs(cloaken.read_plist(plist_path)["LSUIElement"], True)
            self.assertNotIn("LSUIElement", cloaken.read_plist(backup_path))
            self.assertEqual(
                [call.args[0] for call in mock_run.call_args_list],
                [
                    ["sudo", "xattr", "-rd", "com.apple.quarantine", os.path.abspath(app_path)],
                    [
                        "sudo",
                        "codesign",
                        "--force",
                        "--deep",
                        "--sign",
                        "-",
                        os.path.abspath(app_path),
                    ],
                ],
            )

            app_root, plist_root = create_app_bundle(root, "RootApp.app", {"CFBundleName": "Root"})
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(cloaken, "is_running_as_root", return_value=True)
                )
                mock_run_root = stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                cloaken.toggle_cloaking(str(app_root))

            self.assertEqual(
                [call.args[0][0] for call in mock_run_root.call_args_list],
                ["xattr", "codesign"],
            )
            self.assertIs(cloaken.read_plist(plist_root)["LSUIElement"], True)

    def test_cloak_preserves_binary_plist_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(
                root,
                "BinaryApp.app",
                {"CFBundleName": "BinaryApp"},
                fmt=plistlib.FMT_BINARY,
            )
            with contextlib.redirect_stdout(io.StringIO()):
                changed = cloaken.toggle_cloaking(str(app_path), skip_resign=True)
            self.assertTrue(changed)
            self.assertEqual(cloaken.detect_plist_format(plist_path), plistlib.FMT_BINARY)
            self.assertIs(cloaken.read_plist(plist_path)["LSUIElement"], True)

    def test_cloak_idempotent_when_already_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(
                root,
                "Already.app",
                {"CFBundleName": "Already", "LSUIElement": True},
            )
            backup_path = plist_path.with_name("Info.plist.bak")
            buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(buf))
                changed = cloaken.toggle_cloaking(str(app_path))

            self.assertFalse(changed)
            self.assertFalse(backup_path.exists())
            mock_run.assert_not_called()
            self.assertIn("already cloakened", buf.getvalue())

    def test_skip_resign_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(root, "Dry.app", {"CFBundleName": "Dry"})
            backup_path = plist_path.with_name("Info.plist.bak")
            original = plist_path.read_bytes()

            buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(buf))
                changed = cloaken.toggle_cloaking(str(app_path), dry_run=True)

            self.assertTrue(changed)
            self.assertEqual(plist_path.read_bytes(), original)
            self.assertFalse(backup_path.exists())
            mock_run.assert_not_called()
            self.assertIn("[dry-run]", buf.getvalue())

            with contextlib.ExitStack() as stack:
                mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                changed = cloaken.toggle_cloaking(str(app_path), skip_resign=True)

            self.assertTrue(changed)
            self.assertTrue(backup_path.is_file())
            self.assertIs(cloaken.read_plist(plist_path)["LSUIElement"], True)
            mock_run.assert_not_called()

    def test_undo_removes_key_preserves_updates_and_cleans_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(
                root,
                "Updated.app",
                {"CFBundleName": "Updated", "CFBundleVersion": "2.0", "LSUIElement": "1"},
                backup_info={"CFBundleName": "Updated", "CFBundleVersion": "1.0"},
            )
            backup_path = plist_path.with_name("Info.plist.bak")

            with contextlib.redirect_stdout(io.StringIO()):
                changed = cloaken.toggle_cloaking(str(app_path), undo=True, skip_resign=True)

            self.assertTrue(changed)
            updated = cloaken.read_plist(plist_path)
            self.assertNotIn("LSUIElement", updated)
            self.assertEqual(updated["CFBundleVersion"], "2.0")
            self.assertFalse(backup_path.exists())

    def test_undo_restores_original_false_value_from_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(
                root,
                "RestoreFalse.app",
                {"CFBundleName": "RestoreFalse", "LSUIElement": True},
                backup_info={"CFBundleName": "RestoreFalse", "LSUIElement": False},
            )
            backup_path = plist_path.with_name("Info.plist.bak")

            with contextlib.redirect_stdout(io.StringIO()):
                changed = cloaken.toggle_cloaking(str(app_path), undo=True, skip_resign=True)

            self.assertTrue(changed)
            self.assertIs(cloaken.read_plist(plist_path)["LSUIElement"], False)
            self.assertFalse(backup_path.exists())

    def test_undo_dry_run_does_not_modify_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(
                root,
                "UndoDry.app",
                {"CFBundleName": "UndoDry", "LSUIElement": True},
                backup_info={"CFBundleName": "UndoDry", "LSUIElement": False},
            )
            backup_path = plist_path.with_name("Info.plist.bak")
            original = plist_path.read_bytes()

            buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(buf))
                changed = cloaken.toggle_cloaking(str(app_path), undo=True, dry_run=True)

            self.assertTrue(changed)
            self.assertEqual(plist_path.read_bytes(), original)
            self.assertTrue(backup_path.exists())
            mock_run.assert_not_called()
            self.assertIn("[dry-run]", buf.getvalue())
            self.assertIn("restore LSUIElement = False", buf.getvalue())

    def test_undo_idempotent_without_creating_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(root, "Visible.app", {"CFBundleName": "Vis"})
            backup_path = plist_path.with_name("Info.plist.bak")

            buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(buf))
                changed = cloaken.toggle_cloaking(str(app_path), undo=True)

            self.assertFalse(changed)
            self.assertFalse(backup_path.exists())
            mock_run.assert_not_called()
            self.assertIn("already visible", buf.getvalue())

    def test_refuses_protected_system_app(self) -> None:
        sys_app = "/System/Applications/Music.app"
        sys_plist = "/System/Applications/Music.app/Contents/Info.plist"
        patch_norm = mock.patch.object(
            cloaken, "normalize_app_path", return_value=(sys_app, sys_plist)
        )
        with patch_norm, mock.patch.object(cloaken, "write_plist") as mock_write:
            with self.assertRaisesRegex(cloaken.CloakenError, "SIP-protected"):
                cloaken.toggle_cloaking(sys_app)
            mock_write.assert_not_called()


class StatusTests(IsolatedCloakenTestCase):
    def setUp(self) -> None:
        super().setUp()
        pid_patch = mock.patch.object(cloaken, "get_running_pid", return_value=None)
        pid_patch.start()
        self.addCleanup(pid_patch.stop)

    def test_find_and_show_status_separates_managed_and_native(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            managed_app, _ = create_app_bundle(
                root,
                "Managed.app",
                {"LSUIElement": True},
                backup_info={},
            )
            native_app, _ = create_app_bundle(root, "Native.app", {"LSUIElement": "1"})
            create_app_bundle(root, "Visible.app", {"LSUIElement": False})

            # Non-directory .app entry and corrupt plist should be skipped silently.
            (root / "FakeFile.app").write_text("not a dir", encoding="utf-8")
            corrupt_dir = root / "Corrupt.app" / "Contents"
            corrupt_dir.mkdir(parents=True)
            (corrupt_dir / "Info.plist").write_bytes(b"corrupt")

            missing_dir = str(root / "DoesNotExist")
            found = cloaken.find_cloakened_apps([str(root), missing_dir])
            self.assertEqual(
                found,
                [
                    ("Managed.app", str(managed_app), True),
                    ("Native.app", str(native_app), False),
                ],
            )

            default_buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(cloaken, "find_cloakened_apps", return_value=found)
                )
                stack.enter_context(
                    mock.patch.object(cloaken, "get_signing_status", return_value=(True, "ok"))
                )
                stack.enter_context(contextlib.redirect_stdout(default_buf))
                cloaken.show_status()

            default_out = default_buf.getvalue()
            self.assertIn("Managed.app", default_out)
            self.assertNotIn("Native.app", default_out)
            self.assertIn("1 native agent app(s)", default_out)
            self.assertIn("--status --all", default_out)

            all_buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(cloaken, "find_cloakened_apps", return_value=found)
                )
                stack.enter_context(
                    mock.patch.object(cloaken, "get_signing_status", return_value=(False, "bad"))
                )
                stack.enter_context(contextlib.redirect_stdout(all_buf))
                cloaken.show_status(include_all=True)

            all_out = all_buf.getvalue()
            self.assertIn("[managed] Managed.app", all_out)
            self.assertIn("[native]  Native.app", all_out)

    def test_single_app_status_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, _ = create_app_bundle(
                root,
                "Single.app",
                {"LSUIElement": True},
                backup_info={},
            )
            buf = io.StringIO()
            patch_sign = mock.patch.object(cloaken, "get_signing_status", return_value=(True, "ok"))
            with patch_sign, contextlib.redirect_stdout(buf):
                cloaken.show_status(str(app_path))

            out = buf.getvalue()
            self.assertIn("Single.app", out)
            self.assertIn("managed by cloaken", out)
            self.assertIn("Backup:   ✓ Present", out)
            self.assertIn("Signing:  ✓ Signed", out)
            self.assertIn("Details:  ok", out)

    def test_find_ignores_unreadable_directory(self) -> None:
        patch_listdir = mock.patch.object(
            cloaken.os, "listdir", side_effect=PermissionError("denied")
        )
        with tempfile.TemporaryDirectory() as tmp, patch_listdir:
            self.assertEqual(cloaken.find_cloakened_apps([tmp]), [])


class CliTests(IsolatedCloakenTestCase):
    def test_version_and_missing_path(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as ctx:
            cloaken.main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn(cloaken.__version__, buf.getvalue())

        with contextlib.redirect_stdout(io.StringIO()) as help_buf:
            code = cloaken.main([])
        self.assertEqual(code, 1)
        self.assertIn("LSUIElement", help_buf.getvalue())
        self.assertIn("APP_PATH", help_buf.getvalue())

    def test_conflicting_flags_exit_2(self) -> None:
        invalid_invocations = [
            ["--status", "--undo"],
            ["--status", "--skip-resign"],
            ["--status", "--dry-run"],
            ["--all"],
            ["--status", "--all", "/Applications/VLC.app"],
        ]
        for argv in invalid_invocations:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    cloaken.main(argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_error_and_interrupt_exit_codes(self) -> None:
        err_buf = io.StringIO()
        patch_err = mock.patch.object(
            cloaken, "toggle_cloaking", side_effect=cloaken.CloakenError("nope")
        )
        with patch_err, contextlib.redirect_stderr(err_buf):
            self.assertEqual(cloaken.main(["/Applications/VLC.app"]), 1)
        self.assertIn("Error: nope", err_buf.getvalue())

        int_buf = io.StringIO()
        patch_int = mock.patch.object(cloaken, "toggle_cloaking", side_effect=KeyboardInterrupt)
        with patch_int, contextlib.redirect_stderr(int_buf):
            self.assertEqual(cloaken.main(["/Applications/VLC.app"]), 130)
        self.assertIn("Interrupted.", int_buf.getvalue())


if __name__ == "__main__":
    unittest.main()

"""Comprehensive unit and CLI tests for cloaken v0.3.0 features."""

from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

import cloaken
from tests.test_cloaken import IsolatedCloakenTestCase, create_app_bundle

REAL_SUBPROCESS_RUN = subprocess.run


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


class StateManifestTests(IsolatedCloakenTestCase):
    def test_get_state_file_path_precedence(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "CLOAKEN_STATE_FILE": "/custom/state.json",
                "XDG_CONFIG_HOME": "/xdg",
                "HOME": "/home/tester",
            },
            clear=True,
        ):
            self.assertEqual(cloaken.get_state_file_path(), "/custom/state.json")

        with mock.patch.dict(
            os.environ,
            {
                "CLOAKEN_STATE_FILE": "",
                "XDG_CONFIG_HOME": "/xdg",
                "HOME": "/home/tester",
            },
            clear=True,
        ):
            self.assertEqual(cloaken.get_state_file_path(), "/xdg/cloaken/state.json")

        with mock.patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": "",
                "HOME": "/home/tester",
            },
            clear=True,
        ):
            self.assertEqual(
                cloaken.get_state_file_path(),
                "/home/tester/.config/cloaken/state.json",
            )

    def test_missing_state_returns_empty_and_save_creates_parent_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nested_state = Path(tmp) / "deep" / "nested" / "state.json"
            with mock.patch.dict(os.environ, {"CLOAKEN_STATE_FILE": str(nested_state)}):
                self.assertEqual(cloaken._load_state(), {"version": 1, "apps": {}})
                sample = {
                    "version": 1,
                    "apps": {
                        "/Applications/Demo.app": {
                            "name": "Demo.app",
                            "bundle_id": "com.example.demo",
                            "original_lsuielement_present": False,
                            "original_lsuielement": None,
                            "identity": "-",
                            "cloaked_at": "2026-12-31T10:00:00Z",
                        }
                    },
                }
                cloaken._save_state(sample)
                self.assertTrue(nested_state.is_file())
                self.assertEqual(cloaken._load_state(), sample)
                self.assertEqual(list(nested_state.parent.glob("*.tmp")), [])

    def test_malformed_state_raises_and_status_warns_without_crashing(self) -> None:
        invalid_payloads = [
            "{not valid json",
            '["not", "an", "object"]',
            '{"version": 1, "apps": ["bad"]}',
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                self.state_file.write_text(payload, encoding="utf-8")
                with self.assertRaisesRegex(cloaken.CloakenError, "Malformed state file"):
                    cloaken._load_state()

                out_buf = io.StringIO()
                err_buf = io.StringIO()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(
                        mock.patch.object(cloaken, "find_cloakened_apps", return_value=[])
                    )
                    stack.enter_context(contextlib.redirect_stdout(out_buf))
                    stack.enter_context(contextlib.redirect_stderr(err_buf))
                    code = cloaken.main(["--status"])

                self.assertEqual(code, 0)
                self.assertIn("Warning:", err_buf.getvalue())
                self.assertIn("Malformed state file", err_buf.getvalue())

    def test_cloak_records_full_schema_and_updates_existing_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, _ = create_app_bundle(
                root,
                "Player.app",
                {
                    "CFBundleName": "Player",
                    "CFBundleIdentifier": "com.example.player",
                    "LSUIElement": False,
                },
            )
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                changed = cloaken.toggle_cloaking(
                    str(app_path),
                    skip_resign=True,
                )

            self.assertTrue(changed)
            state = _read_json(self.state_file)
            self.assertEqual(state["version"], 1)
            key = os.path.abspath(app_path)
            self.assertIn(key, state["apps"])
            entry = state["apps"][key]
            self.assertEqual(entry["name"], "Player.app")
            self.assertEqual(entry["bundle_id"], "com.example.player")
            self.assertIs(entry["original_lsuielement_present"], True)
            self.assertIs(entry["original_lsuielement"], False)
            self.assertEqual(entry["identity"], "-")
            self.assertTrue(entry["cloaked_at"].endswith("Z"))
            parsed_ts = datetime.fromisoformat(entry["cloaked_at"].replace("Z", "+00:00"))
            self.assertIsNotNone(parsed_ts.tzinfo)

            # Simulate drift via app update, then re-cloak with a custom identity.
            app_path, plist_path = create_app_bundle(
                root,
                "Player.app",
                {
                    "CFBundleName": "Player",
                    "CFBundleIdentifier": "com.example.player",
                },
            )
            # Pre-seed trailing-slash key to verify canonical key replacement.
            _write_json(self.state_file, {"version": 1, "apps": {f"{key}/": entry}})
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                stack.enter_context(
                    mock.patch.object(cloaken, "extract_entitlements", return_value=None)
                )
                stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                cloaken.toggle_cloaking(str(app_path), identity="Local Dev Cert")

            updated_state = _read_json(self.state_file)
            self.assertEqual(list(updated_state["apps"].keys()), [key])
            updated_entry = updated_state["apps"][key]
            self.assertIs(updated_entry["original_lsuielement_present"], False)
            self.assertIsNone(updated_entry["original_lsuielement"])
            self.assertEqual(updated_entry["identity"], "Local Dev Cert")
            self.assertIs(cloaken.read_plist(plist_path)["LSUIElement"], True)

    def test_undo_restore_precedence_backup_then_state_then_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) Backup takes precedence over state.json.
            bak_app, bak_plist = create_app_bundle(
                root,
                "FromBak.app",
                {"CFBundleIdentifier": "com.example.bak", "LSUIElement": True},
                backup_info={"CFBundleIdentifier": "com.example.bak", "LSUIElement": 0},
            )
            # 2) Fallback to state.json when backup is absent.
            state_app, state_plist = create_app_bundle(
                root,
                "FromState.app",
                {"CFBundleIdentifier": "com.example.state", "LSUIElement": True},
            )
            # 3) Delete key when neither backup nor state has an original falsy value.
            del_app, del_plist = create_app_bundle(
                root,
                "DeleteKey.app",
                {"CFBundleIdentifier": "com.example.del", "LSUIElement": True},
            )
            _write_json(
                self.state_file,
                {
                    "version": 1,
                    "apps": {
                        str(bak_app): {
                            "name": "FromBak.app",
                            "original_lsuielement_present": True,
                            "original_lsuielement": False,
                        },
                        str(state_app): {
                            "name": "FromState.app",
                            "original_lsuielement_present": True,
                            "original_lsuielement": "false",
                        },
                        str(del_app): {
                            "name": "DeleteKey.app",
                            "original_lsuielement_present": False,
                            "original_lsuielement": None,
                        },
                    },
                },
            )

            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                self.assertTrue(cloaken.toggle_cloaking(str(bak_app), undo=True, skip_resign=True))
                self.assertTrue(
                    cloaken.toggle_cloaking(str(state_app), undo=True, skip_resign=True)
                )
                self.assertTrue(cloaken.toggle_cloaking(str(del_app), undo=True, skip_resign=True))

            self.assertEqual(cloaken.read_plist(bak_plist)["LSUIElement"], 0)
            self.assertNotIsInstance(cloaken.read_plist(bak_plist)["LSUIElement"], bool)
            self.assertFalse((bak_plist.parent / "Info.plist.bak").exists())

            self.assertEqual(cloaken.read_plist(state_plist)["LSUIElement"], "false")
            self.assertNotIn("LSUIElement", cloaken.read_plist(del_plist))
            self.assertEqual(_read_json(self.state_file)["apps"], {})

    def test_undo_missing_tracked_app_removes_stale_entry_unless_dry_run(self) -> None:
        missing_path = "/nonexistent/dir/GoneApp.app"
        _write_json(
            self.state_file,
            {
                "version": 1,
                "apps": {
                    missing_path: {
                        "name": "GoneApp.app",
                        "bundle_id": "com.example.gone",
                        "original_lsuielement_present": False,
                        "original_lsuielement": None,
                        "identity": "-",
                        "cloaked_at": "2026-12-31T10:00:00Z",
                    }
                },
            },
        )

        # Dry-run by app name does not mutate state.json.
        dry_buf = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(
                    cloaken,
                    "resolve_app_target",
                    side_effect=cloaken._AppNotFoundError("not found"),
                )
            )
            stack.enter_context(contextlib.redirect_stdout(dry_buf))
            changed_dry = cloaken.toggle_cloaking("GoneApp", undo=True, dry_run=True)

        self.assertTrue(changed_dry)
        self.assertIn("[dry-run] Would remove stale state entry", dry_buf.getvalue())
        self.assertIn(missing_path, _read_json(self.state_file)["apps"])

        # Real undo by full path removes the stale entry cleanly.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            changed = cloaken.toggle_cloaking(missing_path, undo=True)

        self.assertTrue(changed)
        self.assertIn("Removed stale state entry", buf.getvalue())
        self.assertEqual(_read_json(self.state_file)["apps"], {})

    def test_undo_drifted_tracked_app_removes_tracking_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(
                root,
                "Drifted.app",
                {"CFBundleName": "Drifted", "LSUIElement": False},
                backup_info={"CFBundleName": "Drifted"},
            )
            backup_path = plist_path.parent / "Info.plist.bak"
            _write_json(
                self.state_file,
                {"version": 1, "apps": {str(app_path): {"name": "Drifted.app"}}},
            )

            dry_buf = io.StringIO()
            with contextlib.redirect_stdout(dry_buf):
                self.assertTrue(cloaken.toggle_cloaking(str(app_path), undo=True, dry_run=True))
            self.assertIn("[dry-run] Would remove state entry", dry_buf.getvalue())
            self.assertTrue(backup_path.is_file())
            self.assertIn(str(app_path), _read_json(self.state_file)["apps"])

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(cloaken.toggle_cloaking(str(app_path), undo=True))
            self.assertFalse(backup_path.exists())
            self.assertEqual(_read_json(self.state_file)["apps"], {})


class StatusStatesAndReapplyTests(IsolatedCloakenTestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, value in (
            ("get_signing_status", (True, "ok")),
            ("get_running_pid", None),
            ("extract_entitlements", None),
            ("refresh_launch_services", None),
        ):
            patcher = mock.patch.object(cloaken, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_app_status_states_and_managed_property(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            managed_bak, _ = create_app_bundle(
                root,
                "ManagedBak.app",
                {"LSUIElement": True},
                backup_info={},
            )
            managed_state, _ = create_app_bundle(
                root,
                "ManagedState.app",
                {"LSUIElement": True},
            )
            drifted_app, _ = create_app_bundle(
                root,
                "Drifted.app",
                {"LSUIElement": False},
            )
            native_app, _ = create_app_bundle(
                root,
                "Native.app",
                {"LSUIElement": True},
            )
            visible_app, _ = create_app_bundle(
                root,
                "Visible.app",
                {"LSUIElement": False},
            )
            missing_app = str(root / "Missing.app")

            _write_json(
                self.state_file,
                {
                    "version": 1,
                    "apps": {
                        str(managed_state): {"name": "ManagedState.app"},
                        str(drifted_app): {"name": "Drifted.app"},
                        missing_app: {"name": "Missing.app", "bundle_id": "com.example.missing"},
                    },
                },
            )

            s_managed_bak = cloaken.check_cloaking_status(str(managed_bak))
            s_managed_state = cloaken.check_cloaking_status(str(managed_state))
            s_drifted = cloaken.check_cloaking_status(str(drifted_app))
            s_native = cloaken.check_cloaking_status(str(native_app))
            s_visible = cloaken.check_cloaking_status(str(visible_app))
            s_missing = cloaken.check_cloaking_status(missing_app)

            self.assertEqual(s_managed_bak.state, "managed")
            self.assertTrue(s_managed_bak.managed)
            self.assertFalse(s_managed_bak.tracked)

            self.assertEqual(s_managed_state.state, "managed")
            self.assertTrue(s_managed_state.managed)
            self.assertTrue(s_managed_state.tracked)

            self.assertEqual(s_drifted.state, "drifted")
            self.assertFalse(s_drifted.managed)

            self.assertEqual(s_native.state, "native")
            self.assertFalse(s_native.managed)

            self.assertEqual(s_visible.state, "visible")
            self.assertFalse(s_visible.managed)

            self.assertEqual(s_missing.state, "missing")
            self.assertFalse(s_missing.managed)
            self.assertEqual(s_missing.bundle_id, "com.example.missing")

            discovered = [
                ("ManagedBak.app", str(managed_bak), True),
                ("ManagedState.app", str(managed_state), False),
                ("Native.app", str(native_app), False),
            ]
            default_buf = io.StringIO()
            with (
                mock.patch.object(cloaken, "find_cloakened_apps", return_value=discovered),
                contextlib.redirect_stdout(default_buf),
            ):
                cloaken.show_status()

            out = default_buf.getvalue()
            self.assertIn("[managed] ManagedBak.app", out)
            self.assertIn("[managed] ManagedState.app", out)
            self.assertIn("[drifted] Drifted.app", out)
            self.assertIn("[missing] Missing.app", out)
            self.assertNotIn("Native.app", out)
            self.assertIn("cloaken --reapply", out)
            self.assertIn("cloaken --reapply --prune", out)

            all_buf = io.StringIO()
            with (
                mock.patch.object(cloaken, "find_cloakened_apps", return_value=discovered),
                contextlib.redirect_stdout(all_buf),
            ):
                cloaken.show_status(include_all=True)

            all_out = all_buf.getvalue()
            self.assertIn("[managed]", all_out)
            self.assertIn("[drifted]", all_out)
            self.assertIn("[missing]", all_out)
            self.assertIn("[native]", all_out)

    def test_reapply_empty_state(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            results = cloaken.reapply_cloaking()
        self.assertEqual(
            results,
            {
                "reapplied": [],
                "already_cloaked": [],
                "missing": [],
                "pruned": [],
                "failed": [],
            },
        )
        self.assertIn("No tracked apps", buf.getvalue())

    def test_reapply_skips_cloaked_reapplies_drifted_warns_missing_and_prunes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cloaked_app, _ = create_app_bundle(root, "Cloaked.app", {"LSUIElement": True})
            drifted_app, drifted_plist = create_app_bundle(
                root,
                "Drifted.app",
                {"CFBundleIdentifier": "com.example.drifted"},
            )
            store_app, _ = create_app_bundle(root, "Store.app", {"CFBundleName": "Store"})
            receipt = store_app / "Contents" / "_MASReceipt" / "receipt"
            receipt.parent.mkdir(parents=True)
            receipt.write_bytes(b"receipt")
            missing_app = str(root / "Deleted.app")

            _write_json(
                self.state_file,
                {
                    "version": 1,
                    "apps": {
                        str(cloaked_app): {"name": "Cloaked.app", "identity": "-"},
                        str(drifted_app): {"name": "Drifted.app", "identity": "Saved Cert"},
                        str(store_app): {"name": "Store.app", "identity": "-"},
                        missing_app: {"name": "Deleted.app", "identity": "-"},
                    },
                },
            )

            # Dry-run with prune must not mutate state or plist.
            dry_out = io.StringIO()
            dry_err = io.StringIO()
            with (
                mock.patch.object(cloaken, "run_command"),
                contextlib.redirect_stdout(dry_out),
                contextlib.redirect_stderr(dry_err),
            ):
                dry_results = cloaken.reapply_cloaking(dry_run=True, prune=True)

            self.assertEqual(dry_results["already_cloaked"], [str(cloaked_app)])
            self.assertEqual(dry_results["reapplied"], [str(drifted_app)])
            self.assertEqual(dry_results["missing"], [missing_app])
            self.assertEqual(dry_results["pruned"], [])
            self.assertEqual(dry_results["failed"], [str(store_app)])
            self.assertIn("[dry-run] Would prune missing entry", dry_out.getvalue())
            self.assertIn(missing_app, _read_json(self.state_file)["apps"])
            self.assertFalse(cloaken.is_lsuielement_enabled(cloaken.read_plist(drifted_plist)))

            # Real run without prune warns on missing, uses saved identity, continues past failure.
            warn_err = io.StringIO()
            with (
                mock.patch.object(cloaken, "run_command") as mock_run,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(warn_err),
            ):
                results = cloaken.reapply_cloaking(prune=False)

            self.assertEqual(results["already_cloaked"], [str(cloaked_app)])
            self.assertEqual(results["reapplied"], [str(drifted_app)])
            self.assertEqual(results["missing"], [missing_app])
            self.assertEqual(results["pruned"], [])
            self.assertEqual(results["failed"], [str(store_app)])
            self.assertIn("Warning: Deleted.app is missing", warn_err.getvalue())
            self.assertIn("--reapply --prune", warn_err.getvalue())
            self.assertIs(cloaken.read_plist(drifted_plist)["LSUIElement"], True)
            codesign_cmd = mock_run.call_args_list[-1].args[0]
            self.assertIn("Saved Cert", codesign_cmd)

            # Real run with prune removes missing entry and override identity applies to drifted.
            create_app_bundle(root, "Drifted.app", {"CFBundleIdentifier": "com.example.drifted"})
            with (
                mock.patch.object(cloaken, "run_command") as mock_run_override,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                pruned_results = cloaken.reapply_cloaking(
                    identity="Override Cert",
                    prune=True,
                )

            self.assertEqual(pruned_results["pruned"], [missing_app])
            self.assertNotIn(missing_app, _read_json(self.state_file)["apps"])
            override_cmd = mock_run_override.call_args_list[-1].args[0]
            self.assertIn("Override Cert", override_cmd)
            self.assertEqual(
                _read_json(self.state_file)["apps"][str(drifted_app)]["identity"],
                "Override Cert",
            )

    def test_main_reapply_exit_codes(self) -> None:
        with (
            mock.patch.object(
                cloaken,
                "reapply_cloaking",
                return_value={
                    "reapplied": [],
                    "already_cloaked": [],
                    "missing": [],
                    "pruned": [],
                    "failed": ["/Applications/Bad.app"],
                },
            ),
        ):
            self.assertEqual(cloaken.main(["--reapply"]), 1)

        with (
            mock.patch.object(
                cloaken,
                "reapply_cloaking",
                return_value={
                    "reapplied": ["/Applications/Good.app"],
                    "already_cloaked": [],
                    "missing": [],
                    "pruned": [],
                    "failed": [],
                },
            ) as mock_reapply,
        ):
            code = cloaken.main(
                [
                    "--reapply",
                    "--prune",
                    "--identity",
                    "My Cert",
                    "--no-preserve-entitlements",
                    "--restart",
                    "--force",
                    "--dry-run",
                ]
            )
        self.assertEqual(code, 0)
        mock_reapply.assert_called_once_with(
            skip_resign=False,
            dry_run=True,
            identity="My Cert",
            preserve_entitlements=False,
            restart=True,
            force=True,
            prune=True,
        )


class AppResolutionTests(IsolatedCloakenTestCase):
    def test_empty_and_explicit_paths(self) -> None:
        with self.assertRaisesRegex(cloaken.CloakenError, "empty"):
            cloaken.resolve_app_target("")
        with self.assertRaisesRegex(cloaken.CloakenError, "empty"):
            cloaken.resolve_app_target("   ")
        for target in ("/Applications/VLC.app", "~/Applications/Demo.app", "./Demo.app", ".app"):
            self.assertEqual(cloaken.resolve_app_target(target), target)

        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            try:
                os.chdir(tmp)
                Path("LocalApp").mkdir()
                self.assertEqual(cloaken.resolve_app_target("LocalApp"), "LocalApp")
            finally:
                os.chdir(cwd)

    def test_exact_match_prefers_non_system_when_unique(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            user_apps = root / "user"
            sys_apps = root / "system"
            user_app, _ = create_app_bundle(user_apps, "Music.app")
            sys_app, _ = create_app_bundle(sys_apps, "Music.app")

            def _is_sys(path: str | os.PathLike[str]) -> bool:
                return str(path).startswith(str(sys_apps))

            with mock.patch.object(cloaken, "is_protected_system_app", side_effect=_is_sys):
                self.assertEqual(
                    cloaken.resolve_app_target("music", [str(sys_apps), str(user_apps)]),
                    str(user_app),
                )
                self.assertEqual(
                    cloaken.resolve_app_target("MUSIC.APP", [str(sys_apps), str(user_apps)]),
                    str(user_app),
                )

            # Two non-system exact matches remain ambiguous and list full paths.
            extra_apps = root / "extra"
            extra_app, _ = create_app_bundle(extra_apps, "Music.app")
            with (
                mock.patch.object(cloaken, "is_protected_system_app", return_value=False),
                self.assertRaises(cloaken.CloakenError) as ctx,
            ):
                cloaken.resolve_app_target(
                    "Music", [str(user_apps), str(extra_apps), str(sys_apps)]
                )
            msg = str(ctx.exception)
            self.assertIn("Ambiguous", msg)
            self.assertIn(str(user_app), msg)
            self.assertIn(str(extra_app), msg)
            self.assertIn(str(sys_app), msg)

    def test_partial_match_unique_ambiguous_and_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apps = root / "Apps"
            iina_app, _ = create_app_bundle(apps, "IINA.app")
            alpha_app, _ = create_app_bundle(apps, "MyPlayerAlpha.app")
            beta_app, _ = create_app_bundle(apps, "MyPlayerBeta.app")
            (apps / "NotDir.app").write_text("file", encoding="utf-8")

            missing_dir = str(root / "MissingDir")
            self.assertEqual(
                cloaken.resolve_app_target("iin", [missing_dir, str(apps)]),
                str(iina_app),
            )
            self.assertEqual(
                cloaken.resolve_app_target("ina", [str(apps)]),
                str(iina_app),
            )

            with self.assertRaises(cloaken.CloakenError) as amb_ctx:
                cloaken.resolve_app_target("player", [str(apps)])
            self.assertIn("Ambiguous", str(amb_ctx.exception))
            self.assertIn(str(alpha_app), str(amb_ctx.exception))
            self.assertIn(str(beta_app), str(amb_ctx.exception))

            with self.assertRaisesRegex(cloaken.CloakenError, "not found"):
                cloaken.resolve_app_target("DoesNotExist", [str(apps)])

    def test_resolve_app_target_wired_into_toggle_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(root, "SignalApp.app", {"CFBundleName": "Sig"})
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(cloaken, "DEFAULT_SEARCH_PATHS", (str(root),))
                )
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                stack.enter_context(
                    mock.patch.object(cloaken, "get_signing_status", return_value=(True, "ok"))
                )
                stack.enter_context(
                    mock.patch.object(cloaken, "get_running_pid", return_value=None)
                )
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

                self.assertTrue(cloaken.toggle_cloaking("signal", skip_resign=True))
                status = cloaken.check_cloaking_status("SIGNALAPP")

            self.assertEqual(status.path, str(app_path))
            self.assertEqual(status.state, "managed")
            self.assertIs(cloaken.read_plist(plist_path)["LSUIElement"], True)


class SigningAndEntitlementsTests(IsolatedCloakenTestCase):
    def test_resolve_signing_identity_precedence_and_validation(self) -> None:
        with mock.patch.dict(os.environ, {"CLOAKEN_IDENTITY": "Env Cert"}):
            self.assertEqual(cloaken.resolve_signing_identity("  Arg Cert  "), "Arg Cert")
            self.assertEqual(cloaken.resolve_signing_identity(None), "Env Cert")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLOAKEN_IDENTITY", None)
            self.assertEqual(cloaken.resolve_signing_identity(None), "-")

        for bad in ("", "   "):
            with self.assertRaisesRegex(cloaken.CloakenError, "empty"):
                cloaken.resolve_signing_identity(bad)
            with (
                mock.patch.dict(os.environ, {"CLOAKEN_IDENTITY": bad}),
                self.assertRaisesRegex(cloaken.CloakenError, "CLOAKEN_IDENTITY"),
            ):
                cloaken.resolve_signing_identity(None)

    def test_extract_entitlements_cases(self) -> None:
        sample_ent = {"com.apple.security.cs.allow-jit": True}
        xml_bytes = plistlib.dumps(sample_ent, fmt=plistlib.FMT_XML)

        ok_bytes = subprocess.CompletedProcess(["codesign"], 0, stdout=xml_bytes, stderr=b"")
        with mock.patch.object(cloaken.subprocess, "run", return_value=ok_bytes):
            self.assertEqual(cloaken.extract_entitlements("/Applications/A.app"), sample_ent)

        ok_empty = subprocess.CompletedProcess(["codesign"], 0, stdout=b"", stderr=b"")
        with mock.patch.object(cloaken.subprocess, "run", return_value=ok_empty):
            self.assertIsNone(cloaken.extract_entitlements("/Applications/A.app"))

        fail_rc = subprocess.CompletedProcess(["codesign"], 1, stdout=xml_bytes, stderr=b"err")
        with mock.patch.object(cloaken.subprocess, "run", return_value=fail_rc):
            self.assertIsNone(cloaken.extract_entitlements("/Applications/A.app"))

        bad_xml = subprocess.CompletedProcess(["codesign"], 0, stdout=b"not xml", stderr=b"")
        with mock.patch.object(cloaken.subprocess, "run", return_value=bad_xml):
            self.assertIsNone(cloaken.extract_entitlements("/Applications/A.app"))

        list_xml = subprocess.CompletedProcess(
            ["codesign"], 0, stdout=plistlib.dumps(["a"]), stderr=b""
        )
        with mock.patch.object(cloaken.subprocess, "run", return_value=list_xml):
            self.assertIsNone(cloaken.extract_entitlements("/Applications/A.app"))

        with mock.patch.object(
            cloaken.subprocess, "run", side_effect=FileNotFoundError("no codesign")
        ):
            self.assertIsNone(cloaken.extract_entitlements("/Applications/A.app"))

    def test_filter_safe_entitlements(self) -> None:
        entitlements: dict[str, Any] = {
            "com.apple.security.cs.allow-jit": True,
            "com.apple.security.device.camera": True,
            "com.apple.security.automation.apple-events": True,
            "com.apple.security.network.client": True,
            "com.apple.security.files.user-selected.read-write": True,
            "com.apple.security.personal-information.addressbook": True,
            "com.apple.security.print": True,
            "com.apple.security.assets.pictures.read-only": True,
            "com.apple.developer.team-identifier": "TEAM123",
            "com.apple.private.security.no-container": True,
            "com.apple.application-identifier": "TEAM123.com.example.app",
            "keychain-access-groups": ["TEAM123.*"],
            "com.apple.security.app-sandbox": True,
        }
        safe, dropped = cloaken.filter_safe_entitlements(entitlements)

        self.assertEqual(
            set(safe.keys()),
            {
                "com.apple.security.cs.allow-jit",
                "com.apple.security.device.camera",
                "com.apple.security.automation.apple-events",
                "com.apple.security.network.client",
                "com.apple.security.files.user-selected.read-write",
                "com.apple.security.personal-information.addressbook",
                "com.apple.security.print",
                "com.apple.security.assets.pictures.read-only",
            },
        )
        self.assertEqual(
            dropped,
            sorted(
                [
                    "com.apple.developer.team-identifier",
                    "com.apple.private.security.no-container",
                    "com.apple.application-identifier",
                    "keychain-access-groups",
                    "com.apple.security.app-sandbox",
                ]
            ),
        )

    def test_resign_passes_identity_and_safe_entitlements_and_cleans_tmp_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, _ = create_app_bundle(root, "Entitled.app", {"CFBundleName": "Entitled"})
            extracted = {
                "com.apple.security.cs.allow-jit": True,
                "com.apple.security.app-sandbox": True,
                "com.apple.developer.icloud-container-identifiers": ["iCloud.demo"],
            }
            captured_tmp: list[Path] = []
            captured_payload: list[dict[str, Any]] = []

            def _inspect_and_fail(command: list[str], description: str) -> None:
                if command[0] == "codesign" or (len(command) > 1 and command[1] == "codesign"):
                    idx = command.index("--entitlements")
                    tmp_ent = Path(command[idx + 1])
                    captured_tmp.append(tmp_ent)
                    self.assertTrue(tmp_ent.is_file())
                    captured_payload.append(cloaken.read_plist(tmp_ent))
                    raise cloaken.CloakenError("codesign exploded")

            out_buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(cloaken, "extract_entitlements", return_value=extracted)
                )
                stack.enter_context(
                    mock.patch.object(cloaken, "is_running_as_root", return_value=True)
                )
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                mock_run = stack.enter_context(
                    mock.patch.object(cloaken, "run_command", side_effect=_inspect_and_fail)
                )
                stack.enter_context(contextlib.redirect_stdout(out_buf))
                with self.assertRaisesRegex(cloaken.CloakenError, "codesign exploded"):
                    cloaken.toggle_cloaking(str(app_path), identity="Local Identity")

            self.assertEqual(len(captured_tmp), 1)
            self.assertFalse(captured_tmp[0].exists())
            self.assertEqual(captured_payload, [{"com.apple.security.cs.allow-jit": True}])
            codesign_cmd = mock_run.call_args_list[-1].args[0]
            self.assertEqual(
                codesign_cmd[:5], ["codesign", "--force", "--deep", "--sign", "Local Identity"]
            )
            self.assertIn("Preserving 1 safe entitlement(s)", out_buf.getvalue())
            self.assertIn("dropping 2 restricted", out_buf.getvalue())

    def test_no_preserve_entitlements_and_only_restricted_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, _ = create_app_bundle(root, "NoEnt.app", {"CFBundleName": "NoEnt"})
            with contextlib.ExitStack() as stack:
                mock_extract = stack.enter_context(
                    mock.patch.object(cloaken, "extract_entitlements")
                )
                stack.enter_context(
                    mock.patch.object(cloaken, "is_running_as_root", return_value=True)
                )
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                cloaken.toggle_cloaking(str(app_path), preserve_entitlements=False)

            mock_extract.assert_not_called()
            self.assertNotIn("--entitlements", mock_run.call_args_list[-1].args[0])

            # Dry-run with restricted-only entitlements prints drop message and no --entitlements.
            app_only_bad, _ = create_app_bundle(root, "BadEnt.app", {"CFBundleName": "BadEnt"})
            dry_buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(
                        cloaken,
                        "extract_entitlements",
                        return_value={"com.apple.security.app-sandbox": True},
                    )
                )
                stack.enter_context(
                    mock.patch.object(cloaken, "is_running_as_root", return_value=True)
                )
                stack.enter_context(contextlib.redirect_stdout(dry_buf))
                cloaken.toggle_cloaking(str(app_only_bad), dry_run=True)

            self.assertIn("drop 1 restricted", dry_buf.getvalue())
            self.assertNotIn("--entitlements", dry_buf.getvalue())


class RiskCheckAndForceTests(IsolatedCloakenTestCase):
    def test_app_store_blocks_unless_forced_and_dry_run_warns_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(
                root, "StoreApp.app", {"CFBundleName": "Store"}
            )
            receipt = app_path / "Contents" / "_MASReceipt" / "receipt"
            receipt.parent.mkdir(parents=True)
            receipt.write_bytes(b"mas-receipt")

            is_store, risks = cloaken.inspect_app_risks(str(app_path))
            self.assertTrue(is_store)
            self.assertTrue(any("_MASReceipt/receipt" in msg for msg in risks))

            with self.assertRaisesRegex(cloaken.CloakenError, "--force"):
                cloaken.toggle_cloaking(str(app_path))
            with self.assertRaisesRegex(cloaken.CloakenError, "--force"):
                cloaken.toggle_cloaking(str(app_path), dry_run=True)
            self.assertNotIn("LSUIElement", cloaken.read_plist(plist_path))
            self.assertFalse(self.state_file.exists())

            # With --force and --dry-run, warns cleanly on stdout without modifying files.
            dry_buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(cloaken, "extract_entitlements", return_value=None)
                )
                stack.enter_context(contextlib.redirect_stdout(dry_buf))
                self.assertTrue(cloaken.toggle_cloaking(str(app_path), force=True, dry_run=True))
            self.assertIn("[dry-run] Warning: Mac App Store app detected", dry_buf.getvalue())
            self.assertNotIn("LSUIElement", cloaken.read_plist(plist_path))

            # With --force real run, warns on stderr and cloaks.
            err_buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(err_buf))
                self.assertTrue(
                    cloaken.toggle_cloaking(str(app_path), force=True, skip_resign=True)
                )
            self.assertIn("Warning: Mac App Store app detected", err_buf.getvalue())
            self.assertIs(cloaken.read_plist(plist_path)["LSUIElement"], True)

            # Undo on App Store app does not require --force.
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                self.assertTrue(cloaken.toggle_cloaking(str(app_path), undo=True, skip_resign=True))
            self.assertNotIn("LSUIElement", cloaken.read_plist(plist_path))

    def test_helper_dirs_warn_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, plist_path = create_app_bundle(root, "Helpers.app", {"CFBundleName": "Help"})
            (app_path / "Contents" / "Library" / "LoginItems" / "Helper.app").mkdir(parents=True)
            (app_path / "Contents" / "XPCServices" / "Svc.xpc").mkdir(parents=True)
            plugins = app_path / "Contents" / "PlugIns"
            plugins.mkdir(parents=True)
            (plugins / "Widget.appex").mkdir()
            (plugins / ".hidden").write_text("ignored", encoding="utf-8")

            is_store, risks = cloaken.inspect_app_risks(str(app_path))
            self.assertFalse(is_store)
            self.assertEqual(len(risks), 3)
            self.assertTrue(any("1 LoginItems" in msg for msg in risks))
            self.assertTrue(any("1 XPCServices" in msg for msg in risks))
            self.assertTrue(any("1 PlugIns" in msg for msg in risks))

            err_buf = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(cloaken, "refresh_launch_services"))
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(err_buf))
                changed = cloaken.toggle_cloaking(str(app_path), skip_resign=True)

            self.assertTrue(changed)
            self.assertIs(cloaken.read_plist(plist_path)["LSUIElement"], True)
            self.assertIn("LoginItems", err_buf.getvalue())
            self.assertIn("XPCServices", err_buf.getvalue())
            self.assertIn("PlugIns", err_buf.getvalue())


class LaunchServicesAndRestartTests(IsolatedCloakenTestCase):
    def test_refresh_launch_services_touches_and_ignores_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_path, _ = create_app_bundle(Path(tmp), "Refresh.app")
            fake_lsreg = Path(tmp) / "lsregister"
            fake_lsreg.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_lsreg.chmod(0o755)

            with (
                mock.patch.object(cloaken, "LSREGISTER_PATH", str(fake_lsreg)),
                mock.patch.object(cloaken.os, "utime") as mock_utime,
                mock.patch.object(
                    cloaken.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([str(fake_lsreg)], 1, "", "err"),
                ) as mock_run,
            ):
                cloaken.refresh_launch_services(str(app_path))

            mock_utime.assert_called_once_with(str(app_path), None)
            mock_run.assert_called_once_with(
                [str(fake_lsreg), "-f", str(app_path)],
                check=False,
                capture_output=True,
                text=True,
            )

            # Non-executable lsregister and utime OSError are ignored safely.
            fake_lsreg.chmod(0o644)
            with (
                mock.patch.object(cloaken, "LSREGISTER_PATH", str(fake_lsreg)),
                mock.patch.object(cloaken.os, "utime", side_effect=OSError("ro")),
            ):
                cloaken.refresh_launch_services(str(app_path))

    def test_get_running_pid_lsappinfo_and_pgrep_fallback(self) -> None:
        ls_ok = subprocess.CompletedProcess(["lsappinfo"], 0, stdout='"pid"=4321\n', stderr="")
        with mock.patch.object(cloaken.subprocess, "run", return_value=ls_ok) as mock_run:
            self.assertEqual(
                cloaken.get_running_pid("/Applications/A.app", "com.example.a"),
                4321,
            )
        mock_run.assert_called_once_with(
            ["lsappinfo", "info", "-only", "pid", "-app", "com.example.a"],
            check=False,
            capture_output=True,
            text=True,
        )

        # Non-zero lsappinfo does not fall back to pgrep.
        ls_miss = subprocess.CompletedProcess(["lsappinfo"], 1, stdout="", stderr="not found")
        with mock.patch.object(cloaken.subprocess, "run", return_value=ls_miss) as mock_run:
            self.assertIsNone(cloaken.get_running_pid("/Applications/A.app", "com.example.a"))
        self.assertEqual(mock_run.call_count, 1)

        # lsappinfo OSError falls back to pgrep.
        pgrep_ok = subprocess.CompletedProcess(["pgrep"], 0, stdout="9876\n9999\n", stderr="")
        with mock.patch.object(
            cloaken.subprocess,
            "run",
            side_effect=[FileNotFoundError("no lsappinfo"), pgrep_ok],
        ) as mock_run:
            self.assertEqual(
                cloaken.get_running_pid("/Applications/A.app", "com.example.a"),
                9876,
            )
        self.assertEqual(
            mock_run.call_args_list[1].args[0],
            ["pgrep", "-f", re.escape("/Applications/A.app/Contents/MacOS/")],
        )

        # Regex metacharacters in app bundle path are escaped for pgrep -f.
        special_app = "/Applications/My App (C++).app"
        pgrep_special = subprocess.CompletedProcess(["pgrep"], 0, stdout="4242\n", stderr="")
        with mock.patch.object(cloaken.subprocess, "run", return_value=pgrep_special) as mock_run:
            self.assertEqual(cloaken.get_running_pid(special_app, None), 4242)
        mock_run.assert_called_once_with(
            ["pgrep", "-f", re.escape(f"{special_app}/Contents/MacOS/")],
            check=False,
            capture_output=True,
            text=True,
        )

        # bundle_id=None goes straight to pgrep; invalid output returns None.
        pgrep_bad = subprocess.CompletedProcess(["pgrep"], 0, stdout="not-a-pid\n", stderr="")
        with mock.patch.object(cloaken.subprocess, "run", return_value=pgrep_bad):
            self.assertIsNone(cloaken.get_running_pid("/Applications/A.app", None))

    def test_restart_app_paths(self) -> None:
        # Not running -> False.
        not_running_buf = io.StringIO()
        with (
            mock.patch.object(cloaken, "get_running_pid", return_value=None),
            contextlib.redirect_stdout(not_running_buf),
        ):
            self.assertFalse(cloaken.restart_app("/Applications/Demo.app", "com.example.demo"))
        self.assertIn("not currently running", not_running_buf.getvalue())

        # Running -> SIGTERM, poll exit, open -a -> True.
        kill_calls: list[tuple[int, int]] = []

        def _kill_then_exit(pid: int, sig: int) -> None:
            kill_calls.append((pid, sig))
            if sig == 0:
                raise ProcessLookupError

        ok_buf = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(cloaken, "get_running_pid", return_value=555))
            stack.enter_context(mock.patch.object(cloaken.os, "kill", side_effect=_kill_then_exit))
            mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
            stack.enter_context(contextlib.redirect_stdout(ok_buf))
            self.assertTrue(cloaken.restart_app("/Applications/Demo.app", "com.example.demo"))

        self.assertEqual(kill_calls, [(555, signal.SIGTERM), (555, 0)])
        mock_run.assert_called_once_with(
            ["open", "-a", "/Applications/Demo.app"], "Relaunching app"
        )
        self.assertIn("Restarted Demo.app", ok_buf.getvalue())

        # Timeout -> warns on stderr, never calls SIGKILL, returns False.
        seen_signals: list[int] = []

        def _stay_alive(pid: int, sig: int) -> None:
            seen_signals.append(sig)

        timeout_err = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(cloaken, "get_running_pid", return_value=777))
            stack.enter_context(mock.patch.object(cloaken.os, "kill", side_effect=_stay_alive))
            stack.enter_context(mock.patch.object(cloaken.time, "sleep"))
            stack.enter_context(
                mock.patch.object(cloaken.time, "monotonic", side_effect=[0.0, 0.2, 6.0])
            )
            mock_run = stack.enter_context(mock.patch.object(cloaken, "run_command"))
            stack.enter_context(contextlib.redirect_stderr(timeout_err))
            self.assertFalse(
                cloaken.restart_app("/Applications/Demo.app", "com.example.demo", timeout=5.0)
            )

        self.assertIn(signal.SIGTERM, seen_signals)
        self.assertNotIn(signal.SIGKILL, seen_signals)
        mock_run.assert_not_called()
        self.assertIn("did not exit within 5.0s", timeout_err.getvalue())

    def test_toggle_cloaking_restart_dry_run_and_real(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, _ = create_app_bundle(
                root,
                "RestartMe.app",
                {"CFBundleIdentifier": "com.example.restart"},
            )

            dry_running = io.StringIO()
            with (
                mock.patch.object(cloaken, "extract_entitlements", return_value=None),
                mock.patch.object(cloaken, "get_running_pid", return_value=123),
                contextlib.redirect_stdout(dry_running),
            ):
                cloaken.toggle_cloaking(str(app_path), dry_run=True, restart=True)
            self.assertIn("Would restart RestartMe.app", dry_running.getvalue())
            self.assertIn("PID 123", dry_running.getvalue())

            dry_stopped = io.StringIO()
            with (
                mock.patch.object(cloaken, "extract_entitlements", return_value=None),
                mock.patch.object(cloaken, "get_running_pid", return_value=None),
                contextlib.redirect_stdout(dry_stopped),
            ):
                cloaken.toggle_cloaking(str(app_path), dry_run=True, restart=True)
            self.assertIn("Would skip restart", dry_stopped.getvalue())

            with (
                mock.patch.object(cloaken, "refresh_launch_services"),
                mock.patch.object(cloaken, "restart_app", return_value=True) as mock_restart,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                cloaken.toggle_cloaking(str(app_path), skip_resign=True, restart=True)
            mock_restart.assert_called_once_with(str(app_path), "com.example.restart")


class JsonStatusAndCompletionsTests(IsolatedCloakenTestCase):
    def test_single_app_status_json_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_path, _ = create_app_bundle(
                root,
                "JsonApp.app",
                {"CFBundleIdentifier": "com.example.json", "LSUIElement": True},
                backup_info={},
            )
            (app_path / "Contents" / "_MASReceipt").mkdir(parents=True)
            (app_path / "Contents" / "_MASReceipt" / "receipt").write_bytes(b"r")

            buf = io.StringIO()
            with (
                mock.patch.object(cloaken, "get_signing_status", return_value=(True, "valid")),
                mock.patch.object(cloaken, "get_running_pid", return_value=2468),
                contextlib.redirect_stdout(buf),
            ):
                code = cloaken.main([str(app_path), "--status", "--json"])

            self.assertEqual(code, 0)
            data = json.loads(buf.getvalue())
            expected_keys = {
                "name",
                "path",
                "bundle_id",
                "state",
                "cloakened",
                "has_backup",
                "tracked",
                "signed",
                "sign_details",
                "running",
                "pid",
                "app_store",
                "risks",
            }
            self.assertEqual(set(data.keys()), expected_keys)
            self.assertEqual(data["name"], "JsonApp.app")
            self.assertEqual(data["path"], str(app_path))
            self.assertEqual(data["bundle_id"], "com.example.json")
            self.assertEqual(data["state"], "managed")
            self.assertIs(data["cloakened"], True)
            self.assertIs(data["has_backup"], True)
            self.assertIs(data["tracked"], False)
            self.assertIs(data["signed"], True)
            self.assertEqual(data["sign_details"], "valid")
            self.assertIs(data["running"], True)
            self.assertEqual(data["pid"], 2468)
            self.assertIs(data["app_store"], True)
            self.assertIsInstance(data["risks"], list)
            self.assertGreaterEqual(len(data["risks"]), 1)

    def test_list_status_json_schema_with_and_without_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            managed_app, _ = create_app_bundle(
                root,
                "Managed.app",
                {"CFBundleIdentifier": "com.example.managed", "LSUIElement": True},
                backup_info={},
            )
            drifted_app, _ = create_app_bundle(
                root,
                "Drifted.app",
                {"CFBundleIdentifier": "com.example.drifted", "LSUIElement": False},
            )
            native_app, _ = create_app_bundle(
                root,
                "Native.app",
                {"CFBundleIdentifier": "com.example.native", "LSUIElement": True},
            )
            missing_app = str(root / "Missing.app")

            _write_json(
                self.state_file,
                {
                    "version": 1,
                    "apps": {
                        str(drifted_app): {"name": "Drifted.app"},
                        missing_app: {"name": "Missing.app", "bundle_id": "com.example.missing"},
                    },
                },
            )
            discovered = [
                ("Managed.app", str(managed_app), True),
                ("Native.app", str(native_app), False),
            ]

            default_buf = io.StringIO()
            with (
                mock.patch.object(cloaken, "find_cloakened_apps", return_value=discovered),
                mock.patch.object(cloaken, "get_signing_status", return_value=(True, "ok")),
                mock.patch.object(cloaken, "get_running_pid", return_value=None),
                contextlib.redirect_stdout(default_buf),
            ):
                self.assertEqual(cloaken.main(["--status", "--json"]), 0)

            default_data = json.loads(default_buf.getvalue())
            self.assertEqual(
                set(default_data.keys()),
                {"state_file", "managed", "drifted", "missing", "native", "native_count"},
            )
            self.assertEqual(default_data["state_file"], str(self.state_file))
            self.assertEqual([item["name"] for item in default_data["managed"]], ["Managed.app"])
            self.assertEqual([item["name"] for item in default_data["drifted"]], ["Drifted.app"])
            self.assertEqual([item["name"] for item in default_data["missing"]], ["Missing.app"])
            self.assertEqual(default_data["native"], [])
            self.assertEqual(default_data["native_count"], 1)

            all_buf = io.StringIO()
            with (
                mock.patch.object(cloaken, "find_cloakened_apps", return_value=discovered),
                mock.patch.object(cloaken, "get_signing_status", return_value=(True, "ok")),
                mock.patch.object(cloaken, "get_running_pid", return_value=None),
                contextlib.redirect_stdout(all_buf),
            ):
                self.assertEqual(cloaken.main(["--status", "--all", "--json"]), 0)

            all_data = json.loads(all_buf.getvalue())
            self.assertEqual(len(all_data["native"]), 1)
            self.assertEqual(all_data["native"][0]["name"], "Native.app")
            self.assertEqual(all_data["native"][0]["state"], "native")
            self.assertEqual(all_data["native_count"], 1)

    def test_generate_completions_and_shell_syntax(self) -> None:
        expected_flags = (
            "--status",
            "--all",
            "--json",
            "--undo",
            "--reapply",
            "--prune",
            "--skip-resign",
            "--identity",
            "--no-preserve-entitlements",
            "--restart",
            "--force",
            "--dry-run",
            "--completions",
        )
        for shell in ("zsh", "bash", "fish"):
            with self.subTest(shell=shell):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(cloaken.main(["--completions", shell]), 0)
                script = buf.getvalue()
                self.assertEqual(script, cloaken.generate_completions(shell))
                for flag in expected_flags:
                    expected_token = f"-l {flag.removeprefix('--')}" if shell == "fish" else flag
                    self.assertIn(expected_token, script)
                if shell == "zsh":
                    self.assertIn(
                        "(( $+functions[compdef] )) && compdef _cloaken cloaken",
                        script,
                    )
                if shell == "fish":
                    self.assertIn('basename -- "$app" .app', script)

                if shell in ("zsh", "bash") and shutil.which(shell) is not None:
                    check = REAL_SUBPROCESS_RUN(
                        [shell, "-n"],
                        input=script,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(check.returncode, 0, msg=check.stderr)

        with self.assertRaisesRegex(cloaken.CloakenError, "Unsupported shell"):
            cloaken.generate_completions("powershell")


class CliV030Tests(IsolatedCloakenTestCase):
    def test_all_new_mutually_exclusive_flag_combinations_exit_2(self) -> None:
        invalid_invocations: list[list[str]] = [
            # --completions with anything else
            ["--completions", "zsh", "VLC"],
            ["--completions", "zsh", "--status"],
            ["--completions", "zsh", "--all"],
            ["--completions", "zsh", "--json"],
            ["--completions", "zsh", "--undo"],
            ["--completions", "zsh", "--reapply"],
            ["--completions", "zsh", "--prune"],
            ["--completions", "zsh", "--skip-resign"],
            ["--completions", "zsh", "--identity", "Dev"],
            ["--completions", "zsh", "--no-preserve-entitlements"],
            ["--completions", "zsh", "--restart"],
            ["--completions", "zsh", "--force"],
            ["--completions", "zsh", "--dry-run"],
            ["--completions", "tcsh"],
            # --reapply conflicts
            ["--reapply", "VLC"],
            ["--reapply", "--status"],
            ["--reapply", "--undo"],
            ["--reapply", "--all"],
            ["--reapply", "--json"],
            # --prune / --json / --all prerequisites
            ["--prune"],
            ["VLC", "--prune"],
            ["--json"],
            ["VLC", "--json"],
            ["--all"],
            ["--status", "--all", "VLC"],
            # --status conflicts
            ["--status", "--undo"],
            ["--status", "--skip-resign"],
            ["--status", "--dry-run"],
            ["--status", "--restart"],
            ["--status", "--force"],
            ["--status", "--identity", "Dev"],
            ["--status", "--no-preserve-entitlements"],
        ]
        for argv in invalid_invocations:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    cloaken.main(argv)
                self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()

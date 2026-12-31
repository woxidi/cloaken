#!/usr/bin/env python3
"""Cloaken: hide macOS app bundles from Dock and Cmd+Tab."""

from __future__ import annotations

import argparse
import contextlib
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__version__ = "0.2.0"

LSUI_KEY = "LSUIElement"
BACKUP_SUFFIX = ".bak"
DEFAULT_SEARCH_PATHS: tuple[str, ...] = (
    "/Applications",
    "/System/Applications",
    "~/Applications",
)
PROTECTED_SYSTEM_PREFIXES: tuple[str, ...] = ("/System/",)


class CloakenError(Exception):
    """Raised when a cloaken operation cannot be completed."""


@dataclass(frozen=True)
class AppStatus:
    """Cloaking and signing state for a macOS app bundle."""

    name: str
    path: str
    cloakened: bool
    has_backup: bool
    signed: bool
    sign_details: str

    @property
    def managed(self) -> bool:
        """Return True when the app is cloakened and has a cloaken backup."""
        return self.cloakened and self.has_backup


def is_lsuielement_enabled(plist_data: Mapping[str, Any]) -> bool:
    """Return True if LSUIElement is enabled in a parsed Info.plist mapping."""
    value = plist_data.get(LSUI_KEY)
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return False


def is_protected_system_app(app_path: str | os.PathLike[str]) -> bool:
    """Return True if app_path points inside a SIP-protected system prefix."""
    normalized = os.path.abspath(os.path.expanduser(os.fspath(app_path)))
    real_path = os.path.realpath(normalized)
    return any(
        candidate.startswith(prefix)
        for candidate in (normalized, real_path)
        for prefix in PROTECTED_SYSTEM_PREFIXES
    )


def is_running_as_root() -> bool:
    """Return True when the current process has effective UID 0."""
    geteuid = getattr(os, "geteuid", None)
    return callable(geteuid) and bool(geteuid() == 0)


def build_privileged_command(command: Sequence[str]) -> list[str]:
    """Prefix a command with sudo unless already running as root."""
    if is_running_as_root():
        return list(command)
    return ["sudo", *command]


def run_command(command: Sequence[str], description: str) -> None:
    """Execute a command and raise a clear error on failure."""
    cmd_list = list(command)
    try:
        result = subprocess.run(cmd_list, check=False, capture_output=True, text=True)
    except FileNotFoundError as error:
        executable = cmd_list[0] if cmd_list else "<empty>"
        raise CloakenError(f"{description} failed: command not found: {executable}") from error
    except OSError as error:
        raise CloakenError(f"{description} failed: {error}") from error

    if result.returncode != 0:
        details = result.stderr.strip() or result.stdout.strip() or "(no output)"
        raise CloakenError(f"{description} failed: {details}")


def normalize_app_path(app_path: str | os.PathLike[str]) -> tuple[str, str]:
    """Normalize and validate a target .app bundle path."""
    raw_path = os.fspath(app_path).rstrip("/")
    if not raw_path:
        raise CloakenError("Target app path cannot be empty.")

    normalized = os.path.abspath(os.path.expanduser(raw_path))

    if not normalized.endswith(".app"):
        raise CloakenError("Target must be a valid macOS .app bundle path ending in '.app'.")
    if not os.path.isdir(normalized):
        raise CloakenError(f"App bundle not found: {normalized}")

    plist_path = os.path.join(normalized, "Contents", "Info.plist")
    if not os.path.isfile(plist_path):
        raise CloakenError(f"Info.plist not found at: {plist_path}")

    return normalized, plist_path


def detect_plist_format(plist_path: str | os.PathLike[str]) -> plistlib.PlistFormat:
    """Detect whether a plist file uses binary or XML encoding."""
    path_str = os.fspath(plist_path)
    try:
        with open(path_str, "rb") as file_handle:
            header = file_handle.read(8)
    except PermissionError as error:
        raise CloakenError(f"Permission denied reading {path_str}.") from error
    except OSError as error:
        raise CloakenError(f"Failed to read plist header: {error}") from error

    return plistlib.FMT_BINARY if header.startswith(b"bplist00") else plistlib.FMT_XML


def read_plist(plist_path: str | os.PathLike[str]) -> dict[str, Any]:
    """Read and validate a dictionary-rooted plist file."""
    path_str = os.fspath(plist_path)
    try:
        with open(path_str, "rb") as file_handle:
            raw = file_handle.read()
        data = plistlib.loads(raw)
    except PermissionError as error:
        raise CloakenError(f"Permission denied reading {path_str}.") from error
    except plistlib.InvalidFileException as error:
        raise CloakenError(f"Invalid plist file: {path_str}") from error
    except OSError as error:
        raise CloakenError(f"Failed to read plist: {error}") from error

    if not isinstance(data, dict):
        raise CloakenError(f"Expected a dictionary root in plist file: {path_str}")
    return data


def write_plist(
    plist_path: str | os.PathLike[str],
    data: dict[str, Any],
    fmt: plistlib.PlistFormat = plistlib.FMT_XML,
) -> None:
    """Atomically write a plist file while preserving its format and mode."""
    plist_str = os.fspath(plist_path)
    try:
        payload = plistlib.dumps(data, fmt=fmt)
    except (TypeError, ValueError, OverflowError) as error:
        raise CloakenError(f"Failed to serialize plist: {error}") from error

    existing_mode: int | None = None
    try:
        existing_mode = os.stat(plist_str).st_mode & 0o7777
    except FileNotFoundError:
        existing_mode = None
    except PermissionError as error:
        raise CloakenError(
            f"Permission denied accessing {plist_str}. Try running with sudo."
        ) from error
    except OSError as error:
        raise CloakenError(f"Failed to stat plist {plist_str}: {error}") from error

    parent_dir = os.path.dirname(plist_str) or "."
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".Info.plist.", suffix=".tmp", dir=parent_dir)
        with os.fdopen(fd, "wb") as file_handle:
            file_handle.write(payload)
            file_handle.flush()
            os.fsync(file_handle.fileno())
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, plist_str)
        tmp_path = None
    except PermissionError as error:
        raise CloakenError(
            f"Permission denied writing to {plist_str}. Try running with sudo."
        ) from error
    except OSError as error:
        raise CloakenError(f"Failed to write plist: {error}") from error
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def get_signing_status(app_path: str) -> tuple[bool, str]:
    """Check if an app bundle is properly signed. Returns (is_signed, details)."""
    try:
        result = subprocess.run(
            ["codesign", "-v", app_path],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as error:
        return False, f"codesign unavailable: {error}"

    is_signed = result.returncode == 0
    details = (result.stdout or result.stderr).strip()
    return is_signed, details


def find_cloakened_apps(
    search_paths: Sequence[str] | None = None,
) -> list[tuple[str, str, bool]]:
    """Find apps with LSUIElement enabled. Returns sorted (name, path, has_backup) tuples."""
    paths = DEFAULT_SEARCH_PATHS if search_paths is None else search_paths
    cloakened_apps: list[tuple[str, str, bool]] = []

    for search_path in paths:
        expanded = os.path.expanduser(search_path)
        if not os.path.isdir(expanded):
            continue

        try:
            entries = os.listdir(expanded)
        except OSError:
            continue

        for item in entries:
            if not item.endswith(".app"):
                continue

            app_path = os.path.join(expanded, item)
            if not os.path.isdir(app_path):
                continue

            plist_path = os.path.join(app_path, "Contents", "Info.plist")
            if not os.path.isfile(plist_path):
                continue

            try:
                plist_data = read_plist(plist_path)
            except (CloakenError, OSError):
                continue

            if is_lsuielement_enabled(plist_data):
                has_backup = os.path.isfile(plist_path + BACKUP_SUFFIX)
                cloakened_apps.append((item, app_path, has_backup))

    return sorted(cloakened_apps)


def check_cloaking_status(app_path: str) -> AppStatus:
    """Check cloaking, backup, and signing status for a single app bundle."""
    target_app, plist_path = normalize_app_path(app_path)
    plist_data = read_plist(plist_path)

    is_cloakened = is_lsuielement_enabled(plist_data)
    has_backup = os.path.isfile(plist_path + BACKUP_SUFFIX)
    is_signed, sign_details = get_signing_status(target_app)

    return AppStatus(
        name=os.path.basename(target_app),
        path=target_app,
        cloakened=is_cloakened,
        has_backup=has_backup,
        signed=is_signed,
        sign_details=sign_details,
    )


def show_status(app_path: str | None = None, *, include_all: bool = False) -> None:
    """Show status of app(s). Without app_path, list managed cloakened apps."""
    if app_path is not None:
        status = check_cloaking_status(app_path)
        if status.managed:
            cloakened_str = "✓ Cloakened (managed by cloaken)"
        elif status.cloakened:
            cloakened_str = "✓ Cloakened (native agent / no backup)"
        else:
            cloakened_str = "✗ Visible"
        backup_str = "✓ Present" if status.has_backup else "✗ None"
        signed_str = "✓ Signed" if status.signed else "✗ Unsigned"
        print(status.name)
        print(f"  Status:   {cloakened_str}")
        print(f"  Backup:   {backup_str}")
        print(f"  Signing:  {signed_str}")
        if status.sign_details:
            print(f"  Details:  {status.sign_details}")
        return

    discovered = find_cloakened_apps()
    managed = [entry for entry in discovered if entry[2]]
    native = [entry for entry in discovered if not entry[2]]

    if include_all:
        if not discovered:
            print("No cloakened or native agent apps found.")
            return
        print(
            f"Found {len(discovered)} agent app(s) "
            f"({len(managed)} managed, {len(native)} native):\n"
        )
        for app_name, found_path, has_backup in discovered:
            tag = "[managed]" if has_backup else "[native] "
            is_signed, _ = get_signing_status(found_path)
            signed_str = "✓" if is_signed else "✗"
            print(f"  {signed_str} {tag} {app_name:<40} {found_path}")
        return

    if managed:
        print(f"Found {len(managed)} cloakened app(s):\n")
        for app_name, found_path, _ in managed:
            is_signed, _ = get_signing_status(found_path)
            signed_str = "✓" if is_signed else "✗"
            print(f"  {signed_str} {app_name:<40} {found_path}")
    else:
        print("No cloakened apps found.")

    if native:
        print(
            f"\nNote: {len(native)} native agent app(s) detected (no backup). "
            "Run 'cloaken --status --all' to list them."
        )


def toggle_cloaking(
    app_path: str,
    undo: bool = False,
    skip_resign: bool = False,
    dry_run: bool = False,
) -> bool:
    """Toggle LSUIElement in the target app's Info.plist. Returns True if action was taken."""
    target_app, plist_path = normalize_app_path(app_path)
    if is_protected_system_app(target_app):
        raise CloakenError(
            f"Refusing to modify protected system app under /System/ (SIP-protected): {target_app}"
        )

    plist_data = read_plist(plist_path)
    plist_fmt = detect_plist_format(plist_path)
    currently_enabled = is_lsuielement_enabled(plist_data)
    backup_path = plist_path + BACKUP_SUFFIX
    app_name = os.path.basename(target_app)

    xattr_cmd = build_privileged_command(["xattr", "-rd", "com.apple.quarantine", target_app])
    codesign_cmd = build_privileged_command(
        ["codesign", "--force", "--deep", "--sign", "-", target_app]
    )

    if undo:
        if not currently_enabled:
            if LSUI_KEY in plist_data:
                print(f"Application is already visible ({LSUI_KEY} is disabled).")
            else:
                print(f"Application is already visible (no {LSUI_KEY} flag present).")
            return False

        restore_original = False
        original_value: Any = None
        if os.path.isfile(backup_path):
            backup_data: dict[str, Any] | None
            try:
                backup_data = read_plist(backup_path)
            except CloakenError:
                backup_data = None
            if (
                backup_data is not None
                and LSUI_KEY in backup_data
                and not is_lsuielement_enabled(backup_data)
            ):
                restore_original = True
                original_value = backup_data[LSUI_KEY]

        if dry_run:
            print(f"[dry-run] Would uncloak {app_name} (visible mode).")
            if restore_original:
                print(f"[dry-run] Would restore {LSUI_KEY} = {original_value!r} in {plist_path}")
            else:
                print(f"[dry-run] Would remove {LSUI_KEY} from {plist_path}")
            if os.path.isfile(backup_path):
                print(f"[dry-run] Would remove backup: {backup_path}")
            if skip_resign:
                print("[dry-run] Would skip quarantine/signature refresh (--skip-resign enabled).")
            else:
                print(f"[dry-run] Would run: {' '.join(xattr_cmd)}")
                print(f"[dry-run] Would run: {' '.join(codesign_cmd)}")
            return True

        if restore_original:
            plist_data[LSUI_KEY] = original_value
        else:
            del plist_data[LSUI_KEY]

        print(f"Uncloaking {app_name} (visible mode).")
        write_plist(plist_path, plist_data, fmt=plist_fmt)

        if os.path.isfile(backup_path):
            try:
                os.unlink(backup_path)
            except OSError as error:
                print(f"Warning: failed to remove backup {backup_path}: {error}", file=sys.stderr)
    else:
        if currently_enabled:
            print(f"Application is already cloakened ({LSUI_KEY} is enabled).")
            return False

        if dry_run:
            print(f"[dry-run] Would cloak {app_name} (agent/background mode).")
            if not os.path.exists(backup_path):
                print(f"[dry-run] Would create backup: {backup_path}")
            print(f"[dry-run] Would set {LSUI_KEY} = True in {plist_path}")
            if skip_resign:
                print("[dry-run] Would skip quarantine/signature refresh (--skip-resign enabled).")
            else:
                print(f"[dry-run] Would run: {' '.join(xattr_cmd)}")
                print(f"[dry-run] Would run: {' '.join(codesign_cmd)}")
            return True

        if not os.path.exists(backup_path):
            try:
                shutil.copy2(plist_path, backup_path)
            except PermissionError as error:
                raise CloakenError(
                    f"Permission denied creating backup {backup_path}. Try running with sudo."
                ) from error
            except OSError as error:
                raise CloakenError(f"Failed to create backup: {error}") from error
            print(f"Backup created: {backup_path}")

        print(f"Cloaking {app_name} (agent/background mode).")
        plist_data[LSUI_KEY] = True
        write_plist(plist_path, plist_data, fmt=plist_fmt)

    with contextlib.suppress(OSError):
        os.utime(target_app, None)

    if skip_resign:
        print("Skipping quarantine/signature refresh (--skip-resign enabled).")
    else:
        if is_running_as_root():
            print("Refreshing quarantine and code signature...")
        else:
            print("Refreshing quarantine and code signature (sudo may prompt)...")
        run_command(xattr_cmd, "Removing quarantine attribute")
        run_command(codesign_cmd, "Re-signing app bundle")

    print("Done. Restart the target app for changes to take effect.")
    return True


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser."""
    parser = argparse.ArgumentParser(
        prog="cloaken",
        description=(
            "Hide or restore macOS applications in Dock/Cmd+Tab by toggling "
            "the LSUIElement key in the app's Info.plist. "
            "Useful when you want apps to run in background without cramming the Dock."
        ),
        formatter_class=argparse.RawTextHelpFormatter,
        epilog=(
            "Examples:\n"
            "  cloaken /Applications/VLC.app\n"
            "  cloaken /Applications/VLC.app --dry-run\n"
            "  cloaken ~/Applications/MyApp.app --undo\n"
            "  cloaken /Applications/SomeApp.app --skip-resign\n"
            "  cloaken --status\n"
            "  cloaken --status --all\n"
            "  cloaken /Applications/VLC.app --status\n\n"
            "Notes:\n"
            "  - A backup is created at Contents/Info.plist.bak on first cloak.\n"
            "  - Apps under /System/ are SIP-protected and cannot be modified.\n"
            "  - By default, cloaken refreshes quarantine and ad-hoc signature after plist edits.\n"
            "  - Use --skip-resign only if you plan to handle signing/quarantine manually."
        ),
    )

    parser.add_argument(
        "path",
        metavar="APP_PATH",
        nargs="?",
        help="Path to a macOS .app bundle (for example: /Applications/VLC.app)",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show cloaking and signing status. Without APP_PATH, list managed cloakened apps.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="include_all",
        help="With --status (and no APP_PATH), also include native agent apps without a backup.",
    )
    parser.add_argument(
        "--undo",
        action="store_true",
        help="Remove LSUIElement (or restore its original false value) and clean up backup.",
    )
    parser.add_argument(
        "--skip-resign",
        action="store_true",
        help="Skip xattr/codesign refresh after modifying Info.plist.",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Print planned actions without modifying files or running xattr/codesign.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.status and (args.undo or args.skip_resign or args.dry_run):
        parser.error("--status cannot be combined with --undo, --skip-resign, or --dry-run.")
    if args.include_all and not args.status:
        parser.error("--all can only be used together with --status.")
    if args.include_all and args.path is not None:
        parser.error("--all cannot be combined with APP_PATH.")

    try:
        if args.status:
            show_status(args.path, include_all=args.include_all)
        else:
            if not args.path:
                parser.print_help()
                return 1
            toggle_cloaking(
                args.path,
                undo=args.undo,
                skip_resign=args.skip_resign,
                dry_run=args.dry_run,
            )
    except CloakenError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

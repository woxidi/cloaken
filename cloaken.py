#!/usr/bin/env python3
"""Cloaken: hide macOS app bundles from Dock and Cmd+Tab."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

__version__ = "0.3.0"

LSUI_KEY = "LSUIElement"
BACKUP_SUFFIX = ".bak"
STATE_VERSION = 1
DEFAULT_SEARCH_PATHS: tuple[str, ...] = (
    "/Applications",
    "~/Applications",
    "/System/Applications",
)
PROTECTED_SYSTEM_PREFIXES: tuple[str, ...] = ("/System/",)
SAFE_ENTITLEMENT_PREFIXES: tuple[str, ...] = (
    "com.apple.security.cs.",
    "com.apple.security.device.",
    "com.apple.security.automation.",
    "com.apple.security.network.",
    "com.apple.security.files.",
    "com.apple.security.personal-information.",
    "com.apple.security.print",
    "com.apple.security.assets.",
)
LSREGISTER_PATH = (
    "/System/Library/Frameworks/CoreServices.framework/"
    "Frameworks/LaunchServices.framework/Support/lsregister"
)
RISK_DIRS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("Contents", "Library", "LoginItems"), "LoginItems"),
    (("Contents", "XPCServices"), "XPCServices"),
    (("Contents", "PlugIns"), "PlugIns"),
)


class CloakenError(Exception):
    """Raised when a cloaken operation cannot be completed."""


class _AppNotFoundError(CloakenError):
    """Raised internally when a target app bundle cannot be found on disk."""


@dataclass(frozen=True)
class AppStatus:
    """Cloaking and signing state for a macOS app bundle."""

    name: str
    path: str
    cloakened: bool
    has_backup: bool
    signed: bool
    sign_details: str
    bundle_id: str | None = None
    tracked: bool = False
    state: str = "visible"
    running: bool = False
    pid: int | None = None
    app_store: bool = False
    risks: tuple[str, ...] = ()

    @property
    def managed(self) -> bool:
        """Return True when the app is cloakened and has a backup or state entry."""
        return self.cloakened and (self.has_backup or self.tracked)


def _normalize_key_path(path: str) -> str:
    """Return an expanded absolute path without trailing slashes."""
    return os.path.abspath(os.path.expanduser(path.rstrip("/")))


def _extract_bundle_id(plist_data: Mapping[str, Any]) -> str | None:
    """Extract CFBundleIdentifier from parsed Info.plist data when present."""
    raw = plist_data.get("CFBundleIdentifier")
    return raw if isinstance(raw, str) and raw else None


def _compute_app_state(
    *,
    cloakened: bool,
    has_backup: bool,
    tracked: bool,
    exists: bool,
) -> str:
    """Compute the canonical lifecycle state label for an app bundle."""
    if tracked and not exists:
        return "missing"
    if cloakened and (has_backup or tracked):
        return "managed"
    if tracked and exists and not cloakened:
        return "drifted"
    if cloakened:
        return "native"
    return "visible"


def _status_to_dict(status: AppStatus) -> dict[str, Any]:
    """Serialize an AppStatus instance to a JSON-compatible dictionary."""
    return {
        "name": status.name,
        "path": status.path,
        "bundle_id": status.bundle_id,
        "state": status.state,
        "cloakened": status.cloakened,
        "has_backup": status.has_backup,
        "tracked": status.tracked,
        "signed": status.signed,
        "sign_details": status.sign_details,
        "running": status.running,
        "pid": status.pid,
        "app_store": status.app_store,
        "risks": list(status.risks),
    }


def _atomic_write_bytes(path: str, payload: bytes, *, prefix: str, suffix: str) -> None:
    """Atomically write bytes to path while preserving existing file permissions."""
    existing_mode: int | None = None
    try:
        existing_mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        existing_mode = None
    except PermissionError as error:
        raise CloakenError(f"Permission denied accessing {path}. Try running with sudo.") from error
    except OSError as error:
        raise CloakenError(f"Failed to stat {path}: {error}") from error

    parent_dir = os.path.dirname(os.path.abspath(path)) or "."
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=parent_dir)
        with os.fdopen(fd, "wb") as file_handle:
            file_handle.write(payload)
            file_handle.flush()
            os.fsync(file_handle.fileno())
        if existing_mode is not None:
            os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, path)
        tmp_path = None
    except PermissionError as error:
        raise CloakenError(
            f"Permission denied writing to {path}. Try running with sudo."
        ) from error
    except OSError as error:
        raise CloakenError(f"Failed to write {path}: {error}") from error
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def get_state_file_path() -> str:
    """Return the path to the external cloaken state manifest JSON file."""
    override = os.environ.get("CLOAKEN_STATE_FILE")
    if override:
        return override
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(config_home, "cloaken", "state.json")


def _load_state() -> dict[str, Any]:
    """Load the state manifest JSON file, returning empty state when missing."""
    state_path = get_state_file_path()
    try:
        with open(state_path, encoding="utf-8") as file_handle:
            raw_data = json.load(file_handle)
    except FileNotFoundError:
        return {"version": STATE_VERSION, "apps": {}}
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise CloakenError(f"Malformed state file {state_path}: {error}") from error
    except PermissionError as error:
        raise CloakenError(f"Permission denied reading state file {state_path}.") from error
    except OSError as error:
        raise CloakenError(f"Failed to read state file {state_path}: {error}") from error

    if not isinstance(raw_data, dict):
        raise CloakenError(f"Malformed state file {state_path}: root must be a JSON object.")
    apps = raw_data.get("apps")
    if not isinstance(apps, dict):
        raise CloakenError(f"Malformed state file {state_path}: 'apps' must be a JSON object.")

    return {
        "version": STATE_VERSION,
        "apps": dict(apps),
    }


def _save_state(state: Mapping[str, Any]) -> None:
    """Atomically write the state manifest JSON file, creating parent directories."""
    state_path = get_state_file_path()
    parent_dir = os.path.dirname(os.path.abspath(state_path)) or "."
    try:
        os.makedirs(parent_dir, exist_ok=True)
    except PermissionError as error:
        raise CloakenError(f"Permission denied creating state directory {parent_dir}.") from error
    except OSError as error:
        raise CloakenError(f"Failed to create state directory {parent_dir}: {error}") from error

    try:
        payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    except (TypeError, ValueError) as error:
        raise CloakenError(f"Failed to serialize state file {state_path}: {error}") from error

    _atomic_write_bytes(state_path, payload, prefix=".state.", suffix=".tmp")


def _find_state_key_for_target(apps: Mapping[str, Any], target: str) -> str | None:
    """Find a tracked state key matching target by normalized path or app name."""
    raw = target.rstrip("/")
    if not raw:
        return None

    expanded_target = _normalize_key_path(raw)
    for key in apps:
        if _normalize_key_path(key) == expanded_target:
            return key

    if "/" in target or os.sep in target or target.startswith(("~", ".")):
        return None

    query = target[:-4] if target.lower().endswith(".app") else target
    query_lower = query.lower()
    matches: list[str] = []
    for key, entry in apps.items():
        raw_name = entry.get("name") if isinstance(entry, Mapping) else None
        entry_name = (
            raw_name
            if isinstance(raw_name, str) and raw_name
            else os.path.basename(key.rstrip("/"))
        )
        base_name = entry_name[:-4] if entry_name.lower().endswith(".app") else entry_name
        if base_name.lower() == query_lower:
            matches.append(key)

    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        listed = "\n  ".join(sorted(matches))
        raise CloakenError(f"Ambiguous tracked app name '{target}'. Matches:\n  {listed}")
    return None


def _entry_display_name(app_path: str, entry: Any) -> str:
    """Return the display name for a tracked state entry."""
    if isinstance(entry, Mapping) and isinstance(entry.get("name"), str) and entry["name"]:
        return str(entry["name"])
    return os.path.basename(app_path.rstrip("/"))


def _entry_bundle_id(entry: Any) -> str | None:
    """Return the stored bundle_id from a tracked state entry if valid."""
    if isinstance(entry, Mapping):
        raw = entry.get("bundle_id")
        if isinstance(raw, str) and raw:
            return raw
    return None


def _missing_status(app_path: str, entry: Any) -> AppStatus:
    """Construct an AppStatus for a tracked app missing on disk."""
    return AppStatus(
        name=_entry_display_name(app_path, entry),
        path=app_path,
        cloakened=False,
        has_backup=False,
        signed=False,
        sign_details="app bundle missing",
        bundle_id=_entry_bundle_id(entry),
        tracked=True,
        state="missing",
    )


def _utc_timestamp() -> str:
    """Return the current UTC timestamp in ISO-8601 format with Z suffix."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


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


def resolve_app_target(target: str, search_paths: Sequence[str] | None = None) -> str:
    """Resolve an app name or path to a .app bundle path."""
    if not target or not target.strip():
        raise CloakenError("Target app path cannot be empty.")

    if "/" in target or os.sep in target or target.startswith(("~", ".")) or os.path.exists(target):
        return target

    query = target[:-4] if target.lower().endswith(".app") else target
    query_lower = query.lower()
    if not query_lower:
        raise CloakenError(f"Invalid app target: {target!r}")

    paths = DEFAULT_SEARCH_PATHS if search_paths is None else search_paths
    seen_abs: set[str] = set()
    candidates: list[tuple[str, str]] = []

    for search_path in paths:
        expanded = os.path.expanduser(search_path)
        if not os.path.isdir(expanded):
            continue
        try:
            entries = sorted(os.listdir(expanded))
        except OSError:
            continue

        for item in entries:
            if not item.endswith(".app"):
                continue
            app_path = os.path.join(expanded, item)
            if not os.path.isdir(app_path):
                continue
            abs_path = os.path.abspath(app_path)
            if abs_path in seen_abs:
                continue
            seen_abs.add(abs_path)
            candidates.append((app_path, item[:-4].lower()))

    exact = [path for path, base_lower in candidates if base_lower == query_lower]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        non_system = [path for path in exact if not is_protected_system_app(path)]
        if len(non_system) == 1:
            return non_system[0]
        listed = "\n  ".join(exact)
        raise CloakenError(f"Ambiguous app name '{target}'. Matches:\n  {listed}")

    partial = [path for path, base_lower in candidates if query_lower in base_lower]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        listed = "\n  ".join(partial)
        raise CloakenError(f"Ambiguous app name '{target}'. Matches:\n  {listed}")

    raise _AppNotFoundError(f"App matching '{target}' not found in application directories.")


def normalize_app_path(app_path: str | os.PathLike[str]) -> tuple[str, str]:
    """Normalize and validate a target .app bundle path."""
    raw_path = os.fspath(app_path).rstrip("/")
    if not raw_path:
        raise CloakenError("Target app path cannot be empty.")

    normalized = os.path.abspath(os.path.expanduser(raw_path))

    if not normalized.endswith(".app"):
        raise CloakenError("Target must be a valid macOS .app bundle path ending in '.app'.")
    if not os.path.isdir(normalized):
        raise _AppNotFoundError(f"App bundle not found: {normalized}")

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

    _atomic_write_bytes(plist_str, payload, prefix=".Info.plist.", suffix=".tmp")


def resolve_signing_identity(identity: str | None = None) -> str:
    """Resolve signing identity from argument, CLOAKEN_IDENTITY env var, or ad-hoc '-'."""
    if identity is not None:
        stripped = identity.strip()
        if not stripped:
            raise CloakenError("Signing identity cannot be empty or whitespace.")
        return stripped

    env_identity = os.environ.get("CLOAKEN_IDENTITY")
    if env_identity is not None:
        stripped_env = env_identity.strip()
        if not stripped_env:
            raise CloakenError("CLOAKEN_IDENTITY cannot be empty or whitespace.")
        return stripped_env

    return "-"


def extract_entitlements(app_path: str) -> dict[str, Any] | None:
    """Extract XML entitlements plist from a signed app bundle, or None if absent/unreadable."""
    try:
        result = subprocess.run(
            ["codesign", "-d", "--entitlements", "-", "--xml", app_path],
            check=False,
            capture_output=True,
        )
    except OSError:
        return None

    if result.returncode != 0:
        return None

    stdout_val: Any = result.stdout
    if isinstance(stdout_val, bytes):
        raw_output = stdout_val
    elif isinstance(stdout_val, str):
        raw_output = stdout_val.encode("utf-8")
    else:
        return None

    if not raw_output.strip():
        return None

    try:
        parsed = plistlib.loads(raw_output)
    except (plistlib.InvalidFileException, ValueError):
        return None

    return parsed if isinstance(parsed, dict) else None


def filter_safe_entitlements(
    entitlements: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Split entitlements into (safe_dict, dropped_keys) for non-Apple re-signing."""
    safe: dict[str, Any] = {}
    dropped: list[str] = []

    for key, value in entitlements.items():
        if key.startswith(SAFE_ENTITLEMENT_PREFIXES):
            safe[key] = value
        else:
            dropped.append(key)

    return safe, sorted(dropped)


def inspect_app_risks(app_path: str) -> tuple[bool, tuple[str, ...]]:
    """Inspect an app bundle for Mac App Store receipt and embedded helper risks."""
    is_app_store = os.path.isfile(os.path.join(app_path, "Contents", "_MASReceipt", "receipt"))
    warnings: list[str] = []

    if is_app_store:
        warnings.append(
            "Mac App Store app detected (_MASReceipt/receipt); modifying it may break "
            "App Store receipt validation or updates."
        )

    for rel_parts, label in RISK_DIRS:
        subdir = os.path.join(app_path, *rel_parts)
        if not os.path.isdir(subdir):
            continue
        try:
            entries = [item for item in os.listdir(subdir) if not item.startswith(".")]
        except OSError:
            continue
        if entries:
            warnings.append(
                f"Contains {len(entries)} {label} item(s); re-signing may affect "
                "helper functionality."
            )

    return is_app_store, tuple(warnings)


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


def refresh_launch_services(app_path: str) -> None:
    """Touch app bundle mtime and best-effort re-register it with LaunchServices."""
    with contextlib.suppress(OSError):
        os.utime(app_path, None)
    if os.path.isfile(LSREGISTER_PATH) and os.access(LSREGISTER_PATH, os.X_OK):
        with contextlib.suppress(OSError):
            subprocess.run(
                [LSREGISTER_PATH, "-f", app_path],
                check=False,
                capture_output=True,
                text=True,
            )


def get_running_pid(app_path: str, bundle_id: str | None = None) -> int | None:
    """Return the PID of a running app bundle via lsappinfo or pgrep fallback."""
    if bundle_id:
        lsappinfo_available = True
        try:
            result = subprocess.run(
                ["lsappinfo", "info", "-only", "pid", "-app", bundle_id],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            lsappinfo_available = False
            result = None

        if lsappinfo_available and result is not None:
            if result.returncode != 0:
                return None
            match = re.search(r'"pid"\s*=\s*(\d+)', result.stdout)
            return int(match.group(1)) if match else None

    executable_prefix = os.path.join(app_path, "Contents", "MacOS") + os.sep
    try:
        pgrep_result = subprocess.run(
            ["pgrep", "-f", re.escape(executable_prefix)],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None

    if pgrep_result.returncode != 0:
        return None
    for line in pgrep_result.stdout.splitlines():
        token = line.strip()
        if token.isdigit():
            return int(token)
    return None


def restart_app(app_path: str, bundle_id: str | None = None, timeout: float = 5.0) -> bool:
    """Gracefully terminate (SIGTERM only) and relaunch a running app bundle."""
    app_name = os.path.basename(app_path.rstrip("/"))
    pid = get_running_pid(app_path, bundle_id)
    if pid is None:
        print(f"{app_name} is not currently running.")
        return False

    exited = False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        exited = True
    except OSError as error:
        print(f"Warning: failed to stop {app_name} (PID {pid}): {error}", file=sys.stderr)
        return False

    if not exited:
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                exited = True
                break
            except OSError:
                pass

            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)

    if not exited:
        print(
            f"Warning: {app_name} (PID {pid}) did not exit within {timeout:.1f}s "
            "after SIGTERM; please restart it manually.",
            file=sys.stderr,
        )
        return False

    run_command(["open", "-a", app_path], "Relaunching app")
    print(f"Restarted {app_name}.")
    return True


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


def _build_app_status(target_app: str, plist_path: str, state_apps: Mapping[str, Any]) -> AppStatus:
    """Build a full AppStatus for an existing app bundle."""
    plist_data = read_plist(plist_path)
    normalized_target = _normalize_key_path(target_app)
    matched_key = _find_state_key_for_target(state_apps, normalized_target)
    tracked = matched_key is not None
    state_entry = state_apps[matched_key] if matched_key is not None else None

    bundle_id = _extract_bundle_id(plist_data) or _entry_bundle_id(state_entry)
    is_cloakened = is_lsuielement_enabled(plist_data)
    has_backup = os.path.isfile(plist_path + BACKUP_SUFFIX)
    is_signed, sign_details = get_signing_status(target_app)
    pid = get_running_pid(target_app, bundle_id)
    app_store, risks = inspect_app_risks(target_app)
    state = _compute_app_state(
        cloakened=is_cloakened,
        has_backup=has_backup,
        tracked=tracked,
        exists=True,
    )

    return AppStatus(
        name=os.path.basename(target_app),
        path=target_app,
        cloakened=is_cloakened,
        has_backup=has_backup,
        signed=is_signed,
        sign_details=sign_details,
        bundle_id=bundle_id,
        tracked=tracked,
        state=state,
        running=pid is not None,
        pid=pid,
        app_store=app_store,
        risks=risks,
    )


def _check_status_with_state(app_path: str, state_apps: Mapping[str, Any]) -> AppStatus:
    """Check status for a single app target against the provided state mapping."""
    try:
        resolved = resolve_app_target(app_path)
        target_app, plist_path = normalize_app_path(resolved)
    except _AppNotFoundError:
        matched_key = _find_state_key_for_target(state_apps, app_path)
        if matched_key is not None and not os.path.isdir(matched_key):
            return _missing_status(matched_key, state_apps[matched_key])
        raise

    return _build_app_status(target_app, plist_path, state_apps)


def check_cloaking_status(app_path: str) -> AppStatus:
    """Check cloaking, backup, tracking, signing, runtime, and risk status for an app."""
    state_apps = _load_state()["apps"]
    return _check_status_with_state(app_path, state_apps)


def _build_entry_status(
    app_name: str,
    found_path: str,
    *,
    has_backup: bool,
    cloakened: bool,
    state_apps: Mapping[str, Any],
) -> AppStatus:
    """Build an AppStatus for a list-mode entry while tolerating mocked paths."""
    plist_path = os.path.join(found_path, "Contents", "Info.plist")
    norm_path = _normalize_key_path(found_path)
    matched_key = _find_state_key_for_target(state_apps, norm_path)
    tracked = matched_key is not None
    state_entry = state_apps[matched_key] if matched_key is not None else None

    bundle_id = _entry_bundle_id(state_entry)
    app_store = False
    risks: tuple[str, ...] = ()
    if os.path.isfile(plist_path):
        with contextlib.suppress(CloakenError):
            bundle_id = _extract_bundle_id(read_plist(plist_path)) or bundle_id
        app_store, risks = inspect_app_risks(found_path)

    is_signed, sign_details = get_signing_status(found_path)
    pid = get_running_pid(found_path, bundle_id)
    state = _compute_app_state(
        cloakened=cloakened,
        has_backup=has_backup,
        tracked=tracked,
        exists=True,
    )
    return AppStatus(
        name=app_name,
        path=found_path,
        cloakened=cloakened,
        has_backup=has_backup,
        signed=is_signed,
        sign_details=sign_details,
        bundle_id=bundle_id,
        tracked=tracked,
        state=state,
        running=pid is not None,
        pid=pid,
        app_store=app_store,
        risks=risks,
    )


def _load_state_for_status() -> dict[str, Any]:
    """Load state for --status, warning to stderr instead of failing on malformed JSON."""
    try:
        return _load_state()
    except CloakenError as error:
        print(f"Warning: {error}", file=sys.stderr)
        return {"version": STATE_VERSION, "apps": {}}


def _print_single_status(status: AppStatus) -> None:
    """Print human-readable status output for a single app bundle."""
    state_labels = {
        "managed": "✓ Cloakened (managed by cloaken)",
        "native": "✓ Cloakened (native agent / no backup)",
        "drifted": "! Drifted (tracked, LSUIElement disabled)",
        "missing": "✗ Missing (tracked, not found on disk)",
        "visible": "✗ Visible",
    }
    backup_str = "✓ Present" if status.has_backup else "✗ None"
    signed_str = "✓ Signed" if status.signed else "✗ Unsigned"
    running_str = f"Yes (PID {status.pid})" if status.running else "No"

    print(status.name)
    print(f"  Status:   {state_labels.get(status.state, status.state)}")
    print(f"  Path:     {status.path}")
    if status.bundle_id:
        print(f"  Bundle:   {status.bundle_id}")
    print(f"  Backup:   {backup_str}")
    print(f"  Tracked:  {'✓ Yes' if status.tracked else '✗ No'}")
    print(f"  Signing:  {signed_str}")
    if status.sign_details:
        print(f"  Details:  {status.sign_details}")
    print(f"  Running:  {running_str}")
    if status.app_store:
        print("  Store:    Yes (Mac App Store receipt detected)")
    for warning in status.risks:
        print(f"  Warning:  {warning}")


def show_status(
    app_path: str | None = None,
    *,
    include_all: bool = False,
    as_json: bool = False,
) -> None:
    """Show status of app(s). Without app_path, list managed, drifted, and missing apps."""
    state_apps: dict[str, Any] = _load_state_for_status()["apps"]

    if app_path is not None:
        status = _check_status_with_state(app_path, state_apps)
        if as_json:
            print(json.dumps(_status_to_dict(status), indent=2))
            return
        _print_single_status(status)
        return

    discovered = find_cloakened_apps()
    managed_items: list[tuple[str, str, bool]] = []
    native_items: list[tuple[str, str, bool]] = []
    seen_norm: set[str] = set()

    for app_name, found_path, has_backup in discovered:
        norm_path = _normalize_key_path(found_path)
        seen_norm.add(norm_path)
        tracked = _find_state_key_for_target(state_apps, norm_path) is not None
        if has_backup or tracked:
            managed_items.append((app_name, found_path, has_backup))
        else:
            native_items.append((app_name, found_path, has_backup))

    drifted_items: list[tuple[str, str, bool]] = []
    missing_items: list[tuple[str, Any]] = []

    for tracked_path, entry in sorted(state_apps.items()):
        norm_tracked = _normalize_key_path(tracked_path)
        if norm_tracked in seen_norm:
            continue
        display_name = _entry_display_name(tracked_path, entry)
        plist_path = os.path.join(tracked_path, "Contents", "Info.plist")
        if not os.path.isdir(tracked_path) or not os.path.isfile(plist_path):
            missing_items.append((tracked_path, entry))
            continue

        has_backup = os.path.isfile(plist_path + BACKUP_SUFFIX)
        try:
            enabled = is_lsuielement_enabled(read_plist(plist_path))
        except CloakenError:
            enabled = False
        if enabled:
            managed_items.append((display_name, tracked_path, has_backup))
        else:
            drifted_items.append((display_name, tracked_path, has_backup))

    managed_items.sort()
    drifted_items.sort()
    native_items.sort()

    if as_json:
        payload = {
            "state_file": get_state_file_path(),
            "managed": [
                _status_to_dict(
                    _build_entry_status(
                        name,
                        path,
                        has_backup=has_backup,
                        cloakened=True,
                        state_apps=state_apps,
                    )
                )
                for name, path, has_backup in managed_items
            ],
            "drifted": [
                _status_to_dict(
                    _build_entry_status(
                        name,
                        path,
                        has_backup=has_backup,
                        cloakened=False,
                        state_apps=state_apps,
                    )
                )
                for name, path, has_backup in drifted_items
            ],
            "missing": [
                _status_to_dict(_missing_status(path, entry)) for path, entry in missing_items
            ],
            "native": (
                [
                    _status_to_dict(
                        _build_entry_status(
                            name,
                            path,
                            has_backup=False,
                            cloakened=True,
                            state_apps=state_apps,
                        )
                    )
                    for name, path, _ in native_items
                ]
                if include_all
                else []
            ),
            "native_count": len(native_items),
        }
        print(json.dumps(payload, indent=2))
        return

    if include_all:
        rows: list[tuple[str, str, str, bool]] = []
        for app_name, found_path, _ in managed_items:
            is_signed, _ = get_signing_status(found_path)
            rows.append(("managed", app_name, found_path, is_signed))
        for app_name, found_path, _ in drifted_items:
            is_signed, _ = get_signing_status(found_path)
            rows.append(("drifted", app_name, found_path, is_signed))
        for missing_path, entry in missing_items:
            rows.append(("missing", _entry_display_name(missing_path, entry), missing_path, False))
        for app_name, found_path, _ in native_items:
            is_signed, _ = get_signing_status(found_path)
            rows.append(("native", app_name, found_path, is_signed))

        if not rows:
            print("No cloakened or native agent apps found.")
            return

        rows.sort(key=lambda row: (row[1], row[2]))
        if drifted_items or missing_items:
            print(
                f"Found {len(rows)} app(s) "
                f"({len(managed_items)} managed, {len(drifted_items)} drifted, "
                f"{len(missing_items)} missing, {len(native_items)} native):\n"
            )
        else:
            print(
                f"Found {len(rows)} agent app(s) "
                f"({len(managed_items)} managed, {len(native_items)} native):\n"
            )
        for state_tag, app_name, found_path, is_signed in rows:
            tag = f"[{state_tag}]".ljust(9)
            marker = "!" if state_tag == "drifted" else ("✓" if is_signed else "✗")
            print(f"  {marker} {tag} {app_name:<40} {found_path}")
        return

    if managed_items or drifted_items or missing_items:
        if not drifted_items and not missing_items:
            print(f"Found {len(managed_items)} cloakened app(s):\n")
            for app_name, found_path, _ in managed_items:
                is_signed, _ = get_signing_status(found_path)
                signed_str = "✓" if is_signed else "✗"
                print(f"  {signed_str} {app_name:<40} {found_path}")
        else:
            print(
                f"Found {len(managed_items)} managed, {len(drifted_items)} drifted, "
                f"{len(missing_items)} missing app(s):\n"
            )
            for app_name, found_path, _ in managed_items:
                is_signed, _ = get_signing_status(found_path)
                signed_str = "✓" if is_signed else "✗"
                print(f"  {signed_str} [managed] {app_name:<40} {found_path}")
            for app_name, found_path, _ in drifted_items:
                print(f"  ! [drifted] {app_name:<40} {found_path}")
            for missing_path, entry in missing_items:
                print(
                    f"  ✗ [missing] {_entry_display_name(missing_path, entry):<40} {missing_path}"
                )
            if drifted_items:
                print("\nHint: run 'cloaken --reapply' to restore drifted apps.")
            if missing_items:
                print(
                    "Hint: run 'cloaken --reapply --prune' or "
                    "'cloaken <APP_PATH> --undo' to remove missing entries."
                )
    else:
        print("No cloakened apps found.")

    if native_items:
        print(
            f"\nNote: {len(native_items)} native agent app(s) detected (no backup). "
            "Run 'cloaken --status --all' to list them."
        )


def _remove_stale_state_entry(
    state: dict[str, Any],
    matched_key: str,
    *,
    dry_run: bool,
) -> bool:
    """Remove a tracked entry whose app bundle is missing on disk."""
    display_name = _entry_display_name(matched_key, state["apps"][matched_key])
    if dry_run:
        print(f"[dry-run] Would remove stale state entry for {display_name}: {matched_key}")
        return True
    del state["apps"][matched_key]
    _save_state(state)
    print(f"Removed stale state entry for {display_name}: {matched_key}")
    return True


def _resign_app_bundle(
    target_app: str,
    *,
    identity: str,
    preserve_entitlements: bool,
    dry_run: bool,
) -> None:
    """Run xattr quarantine removal and codesign with optional safe entitlements."""
    xattr_cmd = build_privileged_command(["xattr", "-rd", "com.apple.quarantine", target_app])
    safe_entitlements: dict[str, Any] = {}
    dropped_keys: list[str] = []

    if preserve_entitlements:
        extracted = extract_entitlements(target_app)
        if extracted is not None:
            safe_entitlements, dropped_keys = filter_safe_entitlements(extracted)

    if dry_run:
        if preserve_entitlements and (safe_entitlements or dropped_keys):
            print(
                f"[dry-run] Would preserve {len(safe_entitlements)} safe entitlement(s)"
                + (
                    f" and drop {len(dropped_keys)} restricted: {', '.join(dropped_keys)}"
                    if dropped_keys
                    else ""
                )
                + "."
            )
        codesign_args = ["codesign", "--force", "--deep", "--sign", identity]
        if safe_entitlements:
            codesign_args.extend(["--entitlements", "<tmp.plist>"])
        codesign_args.append(target_app)
        codesign_cmd = build_privileged_command(codesign_args)
        print(f"[dry-run] Would run: {' '.join(xattr_cmd)}")
        print(f"[dry-run] Would run: {' '.join(codesign_cmd)}")
        return

    if is_running_as_root():
        print("Refreshing quarantine and code signature...")
    else:
        print("Refreshing quarantine and code signature (sudo may prompt)...")
    run_command(xattr_cmd, "Removing quarantine attribute")

    entitlements_path: str | None = None
    try:
        codesign_args = ["codesign", "--force", "--deep", "--sign", identity]
        if safe_entitlements:
            fd, entitlements_path = tempfile.mkstemp(
                prefix="cloaken-entitlements-",
                suffix=".plist",
            )
            payload = plistlib.dumps(safe_entitlements, fmt=plistlib.FMT_XML)
            with os.fdopen(fd, "wb") as file_handle:
                file_handle.write(payload)
                file_handle.flush()
            with contextlib.suppress(OSError):
                os.chmod(entitlements_path, 0o644)
            codesign_args.extend(["--entitlements", entitlements_path])
            detail = f"Preserving {len(safe_entitlements)} safe entitlement(s)"
            if dropped_keys:
                detail += f" (dropping {len(dropped_keys)} restricted: {', '.join(dropped_keys)})"
            print(f"{detail}.")
        elif dropped_keys:
            print(
                f"Dropping {len(dropped_keys)} restricted entitlement(s): "
                f"{', '.join(dropped_keys)}."
            )

        codesign_args.append(target_app)
        codesign_cmd = build_privileged_command(codesign_args)
        run_command(codesign_cmd, "Re-signing app bundle")
    finally:
        if entitlements_path is not None and os.path.exists(entitlements_path):
            with contextlib.suppress(OSError):
                os.unlink(entitlements_path)


def toggle_cloaking(
    app_path: str,
    undo: bool = False,
    skip_resign: bool = False,
    dry_run: bool = False,
    identity: str | None = None,
    preserve_entitlements: bool = True,
    restart: bool = False,
    force: bool = False,
) -> bool:
    """Toggle LSUIElement in the target app's Info.plist. Returns True if action was taken."""
    state = _load_state()
    state_apps: dict[str, Any] = state["apps"]

    try:
        resolved_target = resolve_app_target(app_path)
        target_app, plist_path = normalize_app_path(resolved_target)
    except _AppNotFoundError:
        if undo:
            matched_key = _find_state_key_for_target(state_apps, app_path)
            if matched_key is not None and not os.path.isdir(matched_key):
                return _remove_stale_state_entry(state, matched_key, dry_run=dry_run)
        raise

    if is_protected_system_app(target_app):
        raise CloakenError(
            f"Refusing to modify protected system app under /System/ (SIP-protected): {target_app}"
        )

    effective_identity = resolve_signing_identity(identity) if not skip_resign else "-"
    plist_data = read_plist(plist_path)
    plist_fmt = detect_plist_format(plist_path)
    currently_enabled = is_lsuielement_enabled(plist_data)
    backup_path = plist_path + BACKUP_SUFFIX
    app_name = os.path.basename(target_app)
    bundle_id = _extract_bundle_id(plist_data)
    state_key = _find_state_key_for_target(state_apps, target_app)
    state_entry = state_apps[state_key] if state_key is not None else None
    effective_bundle_id = bundle_id or _entry_bundle_id(state_entry)

    if undo:
        if not currently_enabled:
            if state_key is not None:
                if dry_run:
                    print(f"[dry-run] Would remove state entry for {app_name}: {state_key}")
                    if os.path.isfile(backup_path):
                        print(f"[dry-run] Would remove backup: {backup_path}")
                    return True
                if os.path.isfile(backup_path):
                    with contextlib.suppress(OSError):
                        os.unlink(backup_path)
                del state_apps[state_key]
                _save_state(state)
                print(f"Application is already visible; removed tracking entry for {app_name}.")
                return True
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

        if (
            not restore_original
            and isinstance(state_entry, Mapping)
            and state_entry.get("original_lsuielement_present") is True
        ):
            saved_original = state_entry.get("original_lsuielement")
            if saved_original is not None and not is_lsuielement_enabled(
                {LSUI_KEY: saved_original}
            ):
                restore_original = True
                original_value = saved_original

        if dry_run:
            print(f"[dry-run] Would uncloak {app_name} (visible mode).")
            if restore_original:
                print(f"[dry-run] Would restore {LSUI_KEY} = {original_value!r} in {plist_path}")
            else:
                print(f"[dry-run] Would remove {LSUI_KEY} from {plist_path}")
            if os.path.isfile(backup_path):
                print(f"[dry-run] Would remove backup: {backup_path}")
            if state_key is not None:
                print(f"[dry-run] Would remove state entry: {state_key}")
            if skip_resign:
                print("[dry-run] Would skip quarantine/signature refresh (--skip-resign enabled).")
            else:
                _resign_app_bundle(
                    target_app,
                    identity=effective_identity,
                    preserve_entitlements=preserve_entitlements,
                    dry_run=True,
                )
            if restart:
                pid = get_running_pid(target_app, effective_bundle_id)
                if pid is not None:
                    print(f"[dry-run] Would restart {app_name} (currently running, PID {pid}).")
                else:
                    print(f"[dry-run] Would skip restart ({app_name} is not currently running).")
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

        if state_key is not None:
            del state_apps[state_key]
            _save_state(state)
    else:
        if currently_enabled:
            print(f"Application is already cloakened ({LSUI_KEY} is enabled).")
            return False

        is_app_store, risks = inspect_app_risks(target_app)
        if is_app_store and not force:
            raise CloakenError(
                f"Refusing to cloak Mac App Store app ({app_name}): modifying it may break "
                "App Store receipt validation or updates. Re-run with --force to override."
            )

        for warning in risks:
            if dry_run:
                print(f"[dry-run] Warning: {warning}")
            else:
                print(f"Warning: {warning}", file=sys.stderr)

        original_present = LSUI_KEY in plist_data
        raw_original = plist_data.get(LSUI_KEY) if original_present else None
        serializable_original = (
            raw_original if isinstance(raw_original, bool | int | str | type(None)) else None
        )

        if dry_run:
            print(f"[dry-run] Would cloak {app_name} (agent/background mode).")
            if not os.path.exists(backup_path):
                print(f"[dry-run] Would create backup: {backup_path}")
            print(f"[dry-run] Would set {LSUI_KEY} = True in {plist_path}")
            print(f"[dry-run] Would update state manifest: {get_state_file_path()}")
            if skip_resign:
                print("[dry-run] Would skip quarantine/signature refresh (--skip-resign enabled).")
            else:
                _resign_app_bundle(
                    target_app,
                    identity=effective_identity,
                    preserve_entitlements=preserve_entitlements,
                    dry_run=True,
                )
            if restart:
                pid = get_running_pid(target_app, effective_bundle_id)
                if pid is not None:
                    print(f"[dry-run] Would restart {app_name} (currently running, PID {pid}).")
                else:
                    print(f"[dry-run] Would skip restart ({app_name} is not currently running).")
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

        if state_key is not None and state_key != target_app:
            del state_apps[state_key]
        state_apps[target_app] = {
            "name": app_name,
            "bundle_id": bundle_id,
            "original_lsuielement_present": original_present,
            "original_lsuielement": serializable_original,
            "identity": effective_identity,
            "cloaked_at": _utc_timestamp(),
        }
        _save_state(state)

    refresh_launch_services(target_app)

    if skip_resign:
        print("Skipping quarantine/signature refresh (--skip-resign enabled).")
    else:
        _resign_app_bundle(
            target_app,
            identity=effective_identity,
            preserve_entitlements=preserve_entitlements,
            dry_run=False,
        )

    if restart:
        restart_app(target_app, effective_bundle_id)
    else:
        print("Done. Restart the target app for changes to take effect.")
    return True


def reapply_cloaking(
    skip_resign: bool = False,
    dry_run: bool = False,
    identity: str | None = None,
    preserve_entitlements: bool = True,
    restart: bool = False,
    force: bool = False,
    prune: bool = False,
) -> dict[str, list[str]]:
    """Reapply cloaking to tracked apps that drifted after updates."""
    override_identity = resolve_signing_identity(identity) if identity is not None else None
    state = _load_state()
    apps: dict[str, Any] = state["apps"]

    results: dict[str, list[str]] = {
        "reapplied": [],
        "already_cloaked": [],
        "missing": [],
        "pruned": [],
        "failed": [],
    }

    if not apps:
        print("No tracked apps found in state manifest.")
        return results

    to_prune: list[str] = []

    for app_path, entry in sorted(apps.items()):
        name = _entry_display_name(app_path, entry)
        plist_path = os.path.join(app_path, "Contents", "Info.plist")

        if not os.path.isdir(app_path) or not os.path.isfile(plist_path):
            results["missing"].append(app_path)
            if prune:
                if dry_run:
                    print(f"[dry-run] Would prune missing entry: {name} ({app_path})")
                else:
                    to_prune.append(app_path)
                    print(f"Pruned missing entry: {name} ({app_path})")
            else:
                quoted_path = shlex.quote(app_path)
                print(
                    f"Warning: {name} is missing ({app_path}). "
                    f"Run 'cloaken --reapply --prune' or 'cloaken {quoted_path} --undo' "
                    "to remove it.",
                    file=sys.stderr,
                )
            continue

        try:
            plist_data = read_plist(plist_path)
        except CloakenError as error:
            print(f"Error reading {name} ({app_path}): {error}", file=sys.stderr)
            results["failed"].append(app_path)
            continue

        if is_lsuielement_enabled(plist_data):
            results["already_cloaked"].append(app_path)
            print(f"Already cloakened: {name} ({app_path})")
            continue

        saved_identity = entry.get("identity") if isinstance(entry, Mapping) else None
        effective_identity = (
            override_identity
            if override_identity is not None
            else (
                saved_identity.strip()
                if isinstance(saved_identity, str) and saved_identity.strip()
                else "-"
            )
        )

        try:
            toggle_cloaking(
                app_path,
                undo=False,
                skip_resign=skip_resign,
                dry_run=dry_run,
                identity=effective_identity,
                preserve_entitlements=preserve_entitlements,
                restart=restart,
                force=force,
            )
        except CloakenError as error:
            print(f"Error reapplying {name} ({app_path}): {error}", file=sys.stderr)
            results["failed"].append(app_path)
        else:
            results["reapplied"].append(app_path)

    if to_prune and not dry_run:
        updated_state = _load_state()
        for app_path in to_prune:
            if app_path in updated_state["apps"]:
                del updated_state["apps"][app_path]
                results["pruned"].append(app_path)
        _save_state(updated_state)

    return results


def generate_completions(shell: str) -> str:
    """Generate a self-contained shell completion script for zsh, bash, or fish."""
    if shell == "zsh":
        return """#compdef cloaken

_cloaken_apps() {
  local -a apps
  local dir app base
  for dir in /Applications "$HOME/Applications"; do
    [[ -d "$dir" ]] || continue
    for app in "$dir"/*.app(N); do
      base="${app:t}"
      apps+=("${base%.app}")
    done
  done
  (( ${#apps} )) && _describe 'application' apps
}

_cloaken() {
  _arguments -s -S \\
    '(-h --help)'{-h,--help}'[Show help message and exit]' \\
    '(-V --version)'{-V,--version}'[Show version and exit]' \\
    '--status[Show cloaking and signing status]' \\
    '--all[With --status, also include native agent apps]' \\
    '--json[With --status, output JSON]' \\
    '--undo[Remove LSUIElement and clean up backup/state]' \\
    '--reapply[Reapply cloaking to tracked drifted apps]' \\
    '--prune[With --reapply, remove missing tracked entries]' \\
    '--skip-resign[Skip xattr/codesign refresh]' \\
    '--identity[Signing identity certificate name or hash]:identity:' \\
    '--no-preserve-entitlements[Do not preserve safe entitlements during re-signing]' \\
    '--restart[Gracefully stop (SIGTERM) and relaunch running app]' \\
    '--force[Allow cloaking Mac App Store apps]' \\
    '(-n --dry-run)'{-n,--dry-run}'[Print planned actions without modifying files]' \\
    '--completions[Output shell completion script]:shell:(zsh bash fish)' \\
    '*:application:_cloaken_apps'
}

(( $+functions[compdef] )) && compdef _cloaken cloaken || true
"""

    if shell == "bash":
        return """_cloaken_complete() {
  local cur prev opts
  COMPREPLY=()
  cur="${COMP_WORDS[COMP_CWORD]}"
  prev="${COMP_WORDS[COMP_CWORD-1]}"
  opts="-h --help -V --version --status --all --json --undo --reapply --prune \
--skip-resign --identity --no-preserve-entitlements --restart --force -n \
--dry-run --completions"

  if [[ "$prev" == "--completions" ]]; then
    COMPREPLY=( $(compgen -W "zsh bash fish" -- "$cur") )
    return 0
  fi

  if [[ "$prev" == "--identity" ]]; then
    return 0
  fi

  if [[ "$cur" == -* ]]; then
    COMPREPLY=( $(compgen -W "$opts" -- "$cur") )
    return 0
  fi

  local dir app base
  local IFS=$'\\n'
  local -a matches=()
  for dir in /Applications "$HOME/Applications"; do
    [[ -d "$dir" ]] || continue
    for app in "$dir"/*.app; do
      [[ -d "$app" ]] || continue
      base="${app##*/}"
      base="${base%.app}"
      if [[ "$base" == "$cur"* ]]; then
        matches+=("$base")
      fi
    done
  done
  COMPREPLY=( "${matches[@]}" )
}

complete -F _cloaken_complete cloaken
"""

    if shell == "fish":
        return """function __cloaken_apps
  for dir in /Applications "$HOME/Applications"
    if test -d "$dir"
      for app in "$dir"/*.app
        if test -d "$app"
          basename -- "$app" .app
        end
      end
    end
  end
end

complete -c cloaken -f -a '(__cloaken_apps)'
complete -c cloaken -s h -l help -d 'Show help message and exit'
complete -c cloaken -s V -l version -d 'Show version and exit'
complete -c cloaken -l status -d 'Show cloaking and signing status'
complete -c cloaken -l all -d 'With --status, also include native agent apps'
complete -c cloaken -l json -d 'With --status, output JSON'
complete -c cloaken -l undo -d 'Remove LSUIElement and clean up backup/state'
complete -c cloaken -l reapply -d 'Reapply cloaking to tracked drifted apps'
complete -c cloaken -l prune -d 'With --reapply, remove missing tracked entries'
complete -c cloaken -l skip-resign -d 'Skip xattr/codesign refresh'
complete -c cloaken -l identity -r -d 'Signing identity certificate name or hash'
complete -c cloaken -l no-preserve-entitlements -d 'Do not preserve safe entitlements'
complete -c cloaken -l restart -d 'Gracefully stop (SIGTERM) and relaunch running app'
complete -c cloaken -l force -d 'Allow cloaking Mac App Store apps'
complete -c cloaken -s n -l dry-run -d 'Print planned actions without modifying files'
complete -c cloaken -l completions -r -a 'zsh bash fish' -d 'Output shell completion script'
"""

    raise CloakenError(f"Unsupported shell for completions: {shell}")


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
            "  cloaken VLC\n"
            "  cloaken /Applications/VLC.app --dry-run\n"
            "  cloaken IINA --restart\n"
            "  cloaken ~/Applications/MyApp.app --undo\n"
            "  cloaken --reapply\n"
            "  cloaken --reapply --prune\n"
            "  cloaken --status\n"
            "  cloaken --status --all\n"
            "  cloaken --status --json\n"
            "  cloaken VLC --status\n"
            "  cloaken --completions zsh\n\n"
            "Notes:\n"
            "  - A backup is created at Contents/Info.plist.bak on first cloak.\n"
            "  - Tracked apps are recorded in ~/.config/cloaken/state.json "
            "(override with CLOAKEN_STATE_FILE).\n"
            "  - Apps under /System/ are SIP-protected and cannot be modified.\n"
            "  - By default, cloaken refreshes quarantine and re-signs while preserving "
            "safe entitlements.\n"
            "  - Set CLOAKEN_IDENTITY or pass --identity to use a stable local certificate."
        ),
    )

    parser.add_argument(
        "path",
        metavar="APP_PATH",
        nargs="?",
        help=(
            "App name or path to a macOS .app bundle (for example: VLC or /Applications/VLC.app)"
        ),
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
        help="Show cloaking and signing status. Without APP_PATH, list tracked apps.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        dest="include_all",
        help="With --status (and no APP_PATH), also include native agent apps without a backup.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="With --status, output machine-readable JSON.",
    )
    parser.add_argument(
        "--undo",
        action="store_true",
        help="Remove LSUIElement (or restore its original false value) and clean up backup/state.",
    )
    parser.add_argument(
        "--reapply",
        action="store_true",
        help="Reapply cloaking to tracked apps that drifted after updates.",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="With --reapply, remove entries for apps that are missing on disk.",
    )
    parser.add_argument(
        "--skip-resign",
        action="store_true",
        help="Skip xattr/codesign refresh after modifying Info.plist.",
    )
    parser.add_argument(
        "--identity",
        metavar="CERT",
        help="Code-signing identity to pass to codesign --sign (default: CLOAKEN_IDENTITY or '-').",
    )
    parser.add_argument(
        "--no-preserve-entitlements",
        action="store_true",
        help="Disable preserving safe entitlements when re-signing.",
    )
    parser.add_argument(
        "--restart",
        action="store_true",
        help="Gracefully terminate (SIGTERM) and relaunch the app after cloaking/uncloaking.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow cloaking Mac App Store apps (may break receipt validation or updates).",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Print planned actions without modifying files or running xattr/codesign.",
    )
    parser.add_argument(
        "--completions",
        choices=("zsh", "bash", "fish"),
        help="Output a shell completion script for zsh, bash, or fish.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.completions and (
        args.path is not None
        or args.status
        or args.include_all
        or args.as_json
        or args.undo
        or args.reapply
        or args.prune
        or args.skip_resign
        or args.identity is not None
        or args.no_preserve_entitlements
        or args.restart
        or args.force
        or args.dry_run
    ):
        parser.error("--completions cannot be combined with other options or APP_PATH.")

    if args.reapply and (
        args.path is not None or args.status or args.undo or args.include_all or args.as_json
    ):
        parser.error(
            "--reapply cannot be combined with APP_PATH, --status, --undo, --all, or --json."
        )
    if args.prune and not args.reapply:
        parser.error("--prune can only be used together with --reapply.")
    if args.as_json and not args.status:
        parser.error("--json can only be used together with --status.")
    if args.include_all and not args.status:
        parser.error("--all can only be used together with --status.")
    if args.include_all and args.path is not None:
        parser.error("--all cannot be combined with APP_PATH.")
    if args.status and (
        args.undo
        or args.skip_resign
        or args.dry_run
        or args.restart
        or args.force
        or args.identity is not None
        or args.no_preserve_entitlements
    ):
        parser.error(
            "--status cannot be combined with --undo, --skip-resign, --dry-run, "
            "--restart, --force, --identity, or --no-preserve-entitlements."
        )

    try:
        if args.completions:
            sys.stdout.write(generate_completions(args.completions))
            return 0
        if args.reapply:
            results = reapply_cloaking(
                skip_resign=args.skip_resign,
                dry_run=args.dry_run,
                identity=args.identity,
                preserve_entitlements=not args.no_preserve_entitlements,
                restart=args.restart,
                force=args.force,
                prune=args.prune,
            )
            return 1 if results["failed"] else 0
        if args.status:
            show_status(args.path, include_all=args.include_all, as_json=args.as_json)
        else:
            if not args.path:
                parser.print_help()
                return 1
            toggle_cloaking(
                args.path,
                undo=args.undo,
                skip_resign=args.skip_resign,
                dry_run=args.dry_run,
                identity=args.identity,
                preserve_entitlements=not args.no_preserve_entitlements,
                restart=args.restart,
                force=args.force,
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

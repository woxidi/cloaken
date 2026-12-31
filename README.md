# Cloaken

Cloaken is a lightweight, zero-dependency macOS CLI utility that toggles an app bundle between:

- **Visible app mode** (normal Dock + Cmd+Tab behavior)
- **Agent mode** (`LSUIElement=true`, hidden from Dock/Cmd+Tab)

It updates the target app's `Contents/Info.plist` atomically (preserving XML or binary format and file permissions), tracks cloaked apps in an external state manifest so you can recover after app updates, refreshes LaunchServices, and preserves safe entitlements by default when re-signing.

## Features

- Resolve targets by app name (`cloaken IINA`, `cloaken VLC`) or full `.app` path
- Cloak apps by enabling `LSUIElement` (idempotent; skips already-cloakened apps)
- Uncloak apps with `--undo` (restores an originally falsy `LSUIElement` from `Contents/Info.plist.bak` or `state.json`, preserves unrelated updated keys, removes backup and manifest entry, and cleanly drops stale entries for deleted apps)
- Track managed apps in `~/.config/cloaken/state.json` (override with `CLOAKEN_STATE_FILE`) and re-apply after app updates with `--reapply` / `--prune`
- Safer re-signing: preserves safe entitlements by default (`--no-preserve-entitlements` to disable) and accepts `--identity <CERT>` or `CLOAKEN_IDENTITY` for a stable local code-signing certificate
- Pre-flight risk checks: blocks Mac App Store apps (`Contents/_MASReceipt/receipt`) unless `--force` is passed, and warns about `LoginItems`, `XPCServices`, and `PlugIns`
- Graceful restart with `--restart` (`SIGTERM` + `open -a` relaunch, never `SIGKILL`) plus automatic LaunchServices refresh
- Status inspection with `--status`, `--all`, and `--json` (distinguishes `managed`, `drifted`, `missing`, `native`, and `visible` states)
- Shell completions for `zsh`, `bash`, and `fish` via `--completions`
- Preview changes safely with `--dry-run` / `-n`
- Optional `--skip-resign` for manual signing workflows
- Refuses to modify SIP-protected apps under `/System/`

## Requirements

- **macOS 12 (Monterey) or later** (Apple Silicon & Intel) for full functionality, including automatic safe entitlement preservation (`codesign -d --entitlements - --xml`, introduced in macOS 12):
  - Supported releases: **macOS 12 (Monterey)**, **13 (Ventura)**, **14 (Sonoma)**, **15 (Sequoia)**, **26 (Tahoe)**, and newer
  - **macOS 11 (Big Sur) and earlier**: core plist toggling, `xattr`, `codesign`, `lsappinfo`, and `lsregister` work with Python 3.12+, while `codesign --xml` entitlement extraction degrades gracefully and is skipped automatically (Homebrew installation requires a Homebrew-supported macOS version)
- **Python 3.12+** (CI-tested on Python 3.12 and 3.13 on `macos-latest`)
- `xattr` and `codesign` (built into macOS)
- `sudo` access (unless already running as root or using `--skip-resign`)

## Installation

### Homebrew

```bash
brew tap woxidi/cloaken
brew install cloaken
```

Or install directly:

```bash
brew install woxidi/cloaken/cloaken

# Install latest main branch
brew install --HEAD woxidi/cloaken/cloaken
```

### pip / uv

```bash
pip install .
# or
uv tool install .
```

### Direct script

```bash
chmod +x cloaken.py
./cloaken.py --help
```

## Usage

```bash
cloaken APP_PATH [--undo] [--identity CERT] [--no-preserve-entitlements] [--skip-resign] [--restart] [--force] [--dry-run]
cloaken --status [APP_PATH] [--all] [--json]
cloaken --reapply [--prune] [--identity CERT] [--no-preserve-entitlements] [--skip-resign] [--restart] [--force] [--dry-run]
cloaken --completions {zsh,bash,fish}
cloaken --version
```

### App Name Resolution

`APP_PATH` accepts either a full `.app` path or an app name. When given a plain name (without `/`, leading `~`, or `.`), Cloaken searches `/Applications`, `~/Applications`, and `/System/Applications` in order:

1. Case-insensitive exact match on the bundle name without `.app` (preferring a unique non-system match if duplicates exist across system and user directories).
2. Case-insensitive prefix or substring match (errors with candidate paths if ambiguous).

```bash
# Preview changes without modifying the app bundle
cloaken VLC --dry-run

# Cloak by app name or full path
cloaken IINA
cloaken /Applications/VLC.app

# Restore normal Dock/Cmd+Tab visibility
cloaken VLC --undo

# Re-sign with a stable local certificate and restart gracefully
cloaken IINA --identity "Local Cloaken Signing" --restart

# Edit Info.plist only (no xattr/codesign refresh)
cloaken VLC --skip-resign
```

### State Manifest & Recovering After App Updates

Cloaken records managed apps in an external JSON manifest so it remembers your cloaked apps even when an app update overwrites `Contents/Info.plist` and removes `Contents/Info.plist.bak`:

- Default path: `~/.config/cloaken/state.json` (respects `XDG_CONFIG_HOME` if set)
- Custom path: set `CLOAKEN_STATE_FILE=/path/to/state.json`

```bash
# Re-cloak any tracked apps that drifted after an update
cloaken --reapply

# Preview re-apply actions and remove stale entries for deleted apps
cloaken --reapply --prune --dry-run
cloaken --reapply --prune

# Override the saved signing identity while re-applying
cloaken --reapply --identity "Local Cloaken Signing" --restart
```

Each entry stores `name`, `bundle_id`, `original_lsuielement_present`, `original_lsuielement`, signing `identity`, and UTC `cloaked_at`. Running `--undo` on a tracked app that has already been deleted from disk cleanly removes its stale entry from `state.json` (unless `--dry-run` is set).

### Safer Re-Signing & Risk Pre-Checks

- **Entitlement preservation (on by default):** Before re-signing, Cloaken reads existing entitlements with `codesign -d --entitlements - --xml` and keeps safe entitlement prefixes (`com.apple.security.cs.*`, `com.apple.security.device.*`, `com.apple.security.automation.*`, `com.apple.security.network.*`, `com.apple.security.files.*`, `com.apple.security.personal-information.*`, `com.apple.security.print`, and `com.apple.security.assets.*`). Restricted, private, and sandbox entitlements (such as `com.apple.developer.*`, `com.apple.private.*`, `com.apple.application-identifier`, `keychain-access-groups`, and `com.apple.security.app-sandbox`) are dropped so ad-hoc or local re-signing can succeed. Pass `--no-preserve-entitlements` to disable this behavior.
- **Stable signing identity:** Pass `--identity <CERT>` or export `CLOAKEN_IDENTITY="<CERT>"` to re-sign with a local code-signing certificate (e.g., created in Keychain Access) instead of ad-hoc `-`. Precedence is `--identity` > `CLOAKEN_IDENTITY` > `-`.
- **Mac App Store & helper checks:** Cloaken checks `Contents/_MASReceipt/receipt` and refuses to cloak Mac App Store apps unless `--force` is specified, because re-signing invalidates the App Store receipt and can break updates. It also warns when non-empty `Contents/Library/LoginItems`, `Contents/XPCServices`, or `Contents/PlugIns` directories are present.

```bash
# Disable entitlement preservation during re-signing
cloaken VLC --no-preserve-entitlements

# Use an environment variable for a persistent signing identity
export CLOAKEN_IDENTITY="Local Cloaken Signing"
cloaken IINA

# Explicitly bypass the Mac App Store receipt guard (not recommended)
cloaken SomeStoreApp --force
```

### Graceful Restart & LaunchServices Refresh

After modifying an app, Cloaken updates the bundle modification time and runs `lsregister -f` (when available) so LaunchServices picks up the change. With `--restart`:

- Looks up the running PID via `lsappinfo` (falling back to `pgrep`).
- Sends `SIGTERM` and polls up to 5 seconds for a graceful exit (never sends `SIGKILL`).
- Relaunches the app with `open -a` once it exits, or prints a warning on stderr if it is still running.

### Status Inspection (`--status`, `--all`, `--json`)

Apps are reported with one of five states:

| State | Meaning |
| --- | --- |
| `managed` | `LSUIElement` is enabled and the app has `Info.plist.bak` or is tracked in `state.json`. |
| `drifted` | Tracked in `state.json` and exists on disk, but `LSUIElement` is no longer enabled (typically after an app update). |
| `missing` | Tracked in `state.json`, but the app bundle no longer exists on disk. |
| `native` | `LSUIElement` is enabled with no backup and not tracked in `state.json`. |
| `visible` | Not cloaked and not tracked in `state.json`. |

```bash
# List managed, drifted, and missing apps
cloaken --status

# Include native agent apps (apps with LSUIElement enabled and no backup/manifest entry)
cloaken --status --all

# Machine-readable JSON output (list mode and single-app mode)
cloaken --status --json
cloaken --status --all --json
cloaken VLC --status --json
```

- List JSON keys: `state_file`, `managed`, `drifted`, `missing`, `native`, `native_count`.
- Single-app JSON keys: `name`, `path`, `bundle_id`, `state`, `cloakened`, `has_backup`, `tracked`, `signed`, `sign_details`, `running`, `pid`, `app_store`, `risks`.

### Shell Completions

Generate self-contained completion scripts covering all flags and dynamic `.app` discovery from `/Applications` and `~/Applications`:

```bash
# zsh (add to ~/.zshrc)
eval "$(cloaken --completions zsh)"

# bash (add to ~/.bashrc)
eval "$(cloaken --completions bash)"

# fish
cloaken --completions fish > ~/.config/fish/completions/cloaken.fish
```

Get full command help:

```bash
cloaken --help
```

## Recommended vs Not Recommended Apps

| Category | Examples | Notes |
| --- | --- | --- |
| **Recommended** | Lightweight local utilities, standalone media players (e.g., `IINA`, `VLC`), simple readers/viewers | Minimal helper bundles and straightforward re-signing; easy to `--reapply` after updates. |
| **Not recommended** | Mac App Store apps (`_MASReceipt`), Electron/Chromium apps with complex helpers or auto-updaters, security/VPN/antivirus tools, helper-heavy apps (`LoginItems`, `XPCServices`, `PlugIns`), apps relying heavily on TCC/Keychain continuity | Re-signing can break receipts, updates, background helpers, sandboxing, or privacy/Keychain permissions. Built-in `/System/` apps are always blocked due to SIP. |

## Safety Notes

- **System Integrity Protection (SIP):** Built-in macOS apps under `/System/` (such as `/System/Applications/Music.app`) are SIP-protected and cannot be modified. Cloaken refuses to touch them.
- **Code signatures & entitlements:** Replacing the vendor signature with an ad-hoc signature (`-`) can still break auto-updaters, hardened helpers, Keychain access, or macOS privacy (TCC) permissions such as Accessibility or Screen Recording. Prefer a stable `--identity` certificate when re-signing regularly.
- **Back up important apps** before modifying them, and use `--restart` (or quit and reopen the app manually) so macOS picks up the updated `Info.plist`.

## Development & Testing

Run the unit test suite (standard library only, no extra packages required):

```bash
python3 -m unittest discover -s tests -v
```

Optional lint and type checks (configured in `pyproject.toml`):

```bash
uvx ruff check cloaken.py tests
uvx ruff format --check cloaken.py tests
uvx mypy cloaken.py
ruby -c Formula/cloaken.rb
```

### Release Automation

Tag pushes matching `v*` trigger `.github/workflows/release.yml`:

1. Runs the `verify` job (`py_compile`, `unittest`, `ruff`, `mypy`, and `ruby -c Formula/cloaken.rb`) on `macos-latest` with Python 3.12.
2. Extracts the matching `## [<version>]` section from `CHANGELOG.md` (falling back to `--generate-notes` when empty or missing) and creates the GitHub Release.
3. Downloads the tag tarball, verifies it contains `cloaken-<version>/cloaken.py`, and computes its SHA-256 checksum.
4. If the optional `HOMEBREW_TAP_TOKEN` repository secret is configured, updates `woxidi/homebrew-cloaken` via the GitHub Contents API with the new tarball `url` and `sha256`; otherwise it emits a notice and completes cleanly.

## License

MIT

# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2026-12-31

### Added
- External state manifest at `~/.config/cloaken/state.json` (respecting `XDG_CONFIG_HOME`, overridable with `CLOAKEN_STATE_FILE`) storing bundle metadata, original `LSUIElement` state, signing identity, and UTC timestamp.
- `--reapply` and `--prune` flags to re-cloak apps that drifted after updates and remove stale manifest entries for deleted apps.
- App name resolution for `APP_PATH` (searches `/Applications`, `~/Applications`, and `/System/Applications` with exact non-system preference and unique prefix/substring matching).
- Safe entitlement preservation by default when re-signing (drops restricted, private, and sandbox entitlements that cannot be ad-hoc signed); added `--no-preserve-entitlements` to opt out.
- `--identity <CERT>` flag and `CLOAKEN_IDENTITY` environment variable for re-signing with a stable local code-signing certificate.
- Pre-flight risk checks: blocks Mac App Store apps (`Contents/_MASReceipt/receipt`) unless `--force` is passed, and warns about non-empty `LoginItems`, `XPCServices`, and `PlugIns` directories.
- `--restart` flag for graceful `SIGTERM` shutdown (up to 5s, never `SIGKILL`) and `open -a` relaunch, plus LaunchServices metadata refresh (`os.utime` and `lsregister -f`).
- `--json` output for `--status` in both list and single-app modes, with expanded status states (`managed`, `drifted`, `missing`, `native`, `visible`).
- `--completions {zsh,bash,fish}` generating self-contained shell completions with dynamic `.app` discovery.
- Release automation workflow (`.github/workflows/release.yml`) triggered on `v*` tag pushes with verification, changelog extraction, tarball SHA-256 verification, and optional `woxidi/homebrew-cloaken` tap updates via `HOMEBREW_TAP_TOKEN`.

### Changed
- Bumped package version to `0.3.0` in `pyproject.toml` and `cloaken.py`.
- `--undo` now falls back to `state.json` for restoring originally falsy `LSUIElement` values when `Info.plist.bak` is absent, removes manifest entries, and cleans up stale entries when a tracked app has been deleted.
- Updated `README.md` for all v0.3.0 flags, environment variables, JSON status schemas, shell completion setup, a "Recommended vs Not Recommended Apps" table, supported macOS versions (`macOS 12 Monterey` through `macOS 26 Tahoe` and newer, with graceful degradation on macOS 11 and earlier), and release automation notes.

## [0.2.0] - 2026-12-31

### Added
- `--dry-run` / `-n` flag to preview planned edits and signing commands without modifying files.
- `--all` flag for `--status` to include native agent apps that have no `Info.plist.bak`.
- `--version` / `-V` CLI flag (`0.2.0`).
- Zero-dependency `unittest` suite under `tests/` covering plist I/O, toggling, status, and CLI flags.
- `pyproject.toml` packaging metadata plus `ruff` and `mypy` strict configuration.
- GitHub Actions CI workflow (`.github/workflows/ci.yml`) testing Python 3.12 and 3.13 on macOS.

### Changed
- Raised minimum supported Python version to Python 3.12+ (matching `Formula/cloaken.rb`).
- `write_plist` now writes atomically via temporary file + `fsync` + `os.replace`, preserving original plist format (XML or binary) and file permissions.
- `toggle_cloaking` is now idempotent, skips `sudo` when already running as root, refuses SIP-protected `/System/` apps, preserves unrelated keys on `--undo`, restores an originally falsy `LSUIElement` from backup, and removes `Info.plist.bak` after uncloaking.
- `--status` distinguishes Cloaken-managed apps (with backup) from native agent apps (without backup) and recognizes string/integer `LSUIElement` values such as `"1"`, `"true"`, `"yes"`, and `1`.
- CLI validates incompatible flag combinations (`--status` with `--undo`/`--skip-resign`/`--dry-run`, `--all` without `--status` or with `APP_PATH`).
- Updated `Formula/cloaken.rb` with `head` branch and `depends_on :macos`, and removed redundant `version`.
- Updated `README.md` with full flag reference, installation options, safety guidance, and testing instructions.

### Fixed
- Avoid creating stray `Info.plist.bak` files when running `--undo` on an already visible app.
- Guard `find_cloakened_apps`, `run_command`, and `get_signing_status` against missing binaries and unreadable directories.
- Replaced SIP-protected `/Applications/Music.app` examples with `/Applications/VLC.app`.

## [0.1.0] - 2026-05-18

### Added
- Initial release of `cloaken` single-file macOS CLI utility.
- Cloak and `--undo` support via `LSUIElement` in `Contents/Info.plist` with first-run backup (`Contents/Info.plist.bak`).
- Optional `--skip-resign` flag and Homebrew formula (`Formula/cloaken.rb`).

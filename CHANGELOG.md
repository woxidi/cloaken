# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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

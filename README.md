# Cloaken

Cloaken is a lightweight, zero-dependency macOS CLI utility that toggles an app bundle between:

- **Visible app mode** (normal Dock + Cmd+Tab behavior)
- **Agent mode** (`LSUIElement=true`, hidden from Dock/Cmd+Tab)

It updates the target app's `Contents/Info.plist` atomically (preserving XML or binary format and file permissions) and, by default, refreshes quarantine and ad-hoc code-signature metadata to reduce launch issues.

## Features

- Cloak apps by enabling `LSUIElement` (idempotent; skips already-cloakened apps)
- Uncloak apps with `--undo` (removes `LSUIElement` or restores an originally falsy value from backup, preserves unrelated updated keys, and cleans up `Contents/Info.plist.bak`)
- First-run backup at `Contents/Info.plist.bak` (never created unnecessarily on `--undo`)
- Inspect status with `--status` (distinguishes Cloaken-managed apps from native agent apps; add `--all` to list both)
- Preview changes safely with `--dry-run` / `-n`
- Optional `--skip-resign` for manual signing workflows
- Refuses to modify SIP-protected apps under `/System/`

## Requirements

- macOS
- Python 3.12+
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
cloaken APP_PATH [--undo] [--skip-resign] [--dry-run]
cloaken --status [--all]
cloaken APP_PATH --status
cloaken --version
```

Examples:

```bash
# Preview changes without modifying the app bundle
cloaken /Applications/VLC.app --dry-run

# Hide an app from Dock/Cmd+Tab
cloaken /Applications/VLC.app

# Restore normal app visibility
cloaken /Applications/VLC.app --undo

# Only edit Info.plist (no xattr/codesign refresh)
cloaken /Applications/VLC.app --skip-resign

# List apps cloakened by cloaken
cloaken --status

# Include native agent apps (apps with LSUIElement enabled and no backup)
cloaken --status --all

# Check cloaking, backup, and signing status for a single app
cloaken /Applications/VLC.app --status
```

Get full command help:

```bash
cloaken --help
```

## Safety Notes

- **System Integrity Protection (SIP):** Built-in macOS apps under `/System/` (such as `/System/Applications/Music.app`) are SIP-protected and cannot be modified. Cloaken refuses to touch them.
- **Code signatures & entitlements:** By default, Cloaken runs `codesign --force --deep --sign -` (ad-hoc re-signing). This replaces the vendor signature, can break auto-updaters, and may affect entitlements, Keychain access, or macOS privacy (TCC) permissions such as Accessibility or Screen Recording.
- **Back up important apps** before modifying them, and restart the app after toggling so macOS picks up the updated `Info.plist`.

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

## License

MIT

# DJCU2-Win (DJ Conversion Utility 2 for Windows)

A native Windows, Linux, and macOS (Apple Silicon) PySide6 desktop application and CLI for converting DJ libraries, playlists, hot cues, memory cues, loops, track/cue colors, and static/dynamic beatgrids across major DJ ecosystems — plus **Single-Copy Dual Rekordbox + Engine DJ USB Sync**, **EBU R128 Volume Normalization**, **Harmonic DJ Set Designer**, **Music Discovery**, **3-Band RGB DJ Waveforms**, **Mashup & Transition Finder**, and **Automatic Update Checking**.

## Screenshots

| Library Converter & 3-Band RGB Waveforms | Set Designer & Flow Timeline |
| --- | --- |
| ![Library Converter Waveforms](docs/screenshots/library-converter-waveforms.png) | ![Set Designer Waveforms](docs/screenshots/set-designer-waveforms.png) |

| Music Discovery & Crate Wishlist | Mashup & Transitions Finder |
| --- | --- |
| ![Music Discovery](docs/screenshots/music-discovery.png) | ![Mashup & Transitions Finder](docs/screenshots/mashup-transitions-finder.png) |

| Dual Rekordbox + Engine DJ USB Sync | |
| --- | --- |
| ![Dual USB Sync](docs/screenshots/dual-usb-sync.png) | |

## Key Features

- **9 DJ Ecosystems (Read & Write)** with hierarchy-preserved playlist parity and automated backups.
- **Mashup & Transition Finder** with Circle of Fifths `±1`/`±2` semitone transpose, **Natural Vinyl Pitch-Lock** detection, Acapella/Instrumental role pairing, 8 Mixed In Key transition techniques, live simultaneous dual-deck Mashup Audition with equal-power crossfader, Deck A/B RGB waveforms, and `djcu2 mashup` / `djcu2 transitions` CLI commands.
- **3-Band RGB DJ Waveforms** in the Cue & Grid Inspector and Audio Preview Bar (`RGB`, `Blue`, `Neon` modes; interactive scrubbing; cues, loops, beatgrids, and Mix-In/Mix-Out markers).
- **DJ Set Designer** with Camelot harmonic + BPM scoring, 5 energy curve presets, playlist-anchored design (`Load As-Is` / `Design Around`), dual-deck audio/transition preview, and direct **Write New Playlist to DJ Apps** export.
- **Music Discovery** for local crate digging, untracked audio folder scanning, zero-key Deezer/iTunes online search with 30-second previews, buy links, and persistent Crate Wishlist.
- **Dual Rekordbox + Engine DJ USB Sync** with shared single-copy audio pool and two-pass EBU R128 volume normalization via bundled FFmpeg.
- **Automatic Update Checking** with non-blocking startup & manual checks against GitHub Releases (or a custom manifest), dismissible update banner, configurable frequency & pre-release channel, SHA-256 verified in-app downloads, and `djcu2 update` CLI support.

## Supported Formats

| Format ID | Ecosystem | Read | Write | Dynamic Beatgrids |
| --- | --- | --- | --- | --- |
| `rekordbox_xml` | Pioneer Rekordbox XML | Yes | Yes | Yes |
| `rekordbox_usb` | Pioneer Rekordbox USB (`PIONEER/rekordbox/export.pdb` + `USBANLZ`) | Yes | Yes | Yes |
| `traktor_nml` | Native Instruments Traktor NML | Yes | Yes | Static + Grid Cue |
| `serato` | Serato DJ (`_Serato_` + Markers2/BeatGrid) | Yes | Yes | Yes |
| `virtualdj` | VirtualDJ (`database.xml` + Folders) | Yes | Yes | Yes |
| `engine_dj` | Denon Engine DJ (`Database2/m.db`) | Yes | Yes | Yes |
| `djay_pro` | Algoriddim djay Pro | Yes | Yes | Yes |
| `itunes_xml` | Apple Music / iTunes Library XML | Yes | Yes | No |
| `djcu_archive` | Open `.djcu` ZIP Archive | Yes | Yes | Yes |

## Dual Rekordbox + Engine DJ USB Sync

DJCU2-Win can build and update a **single-copy** USB drive that works natively on both Pioneer CDJ/XDJ standalone players (`PIONEER/`) and Denon Engine DJ hardware (`Engine Library/`), storing audio files once under `<USB_ROOT>/Contents/<Artist>/<Album>/<Filename>` (saving 50% audio storage):

- `dual_from_source`: Convert any supported DJ library into both Rekordbox USB and Engine DJ on one USB drive with a shared audio pool.
- `add_engine_to_rekordbox_usb`: Inspect an existing Rekordbox USB (`PIONEER/` kept strictly read-only) and generate `Engine Library/Database2/m.db` pointing to the existing USB audio.
- `add_rekordbox_to_engine_usb`: Inspect an existing Engine DJ USB (`Engine Library/` kept strictly read-only) and generate `PIONEER/rekordbox/export.pdb` + `USBANLZ` pointing to the existing USB audio.

> **Filesystem Note:** Pioneer CDJ/XDJ standalone players require **FAT32**, **exFAT**, or **HFS+**. DJCU2-Win automatically warns if a target USB drive is formatted as **NTFS**.

```powershell
.\.venv\Scripts\python.exe -m djcu2 usb drives
.\.venv\Scripts\python.exe -m djcu2 usb inspect E:\
.\.venv\Scripts\python.exe -m djcu2 usb sync E:\ --from rekordbox_xml --source C:\path\rekordbox.xml --dry-run
.\.venv\Scripts\python.exe -m djcu2 usb sync E:\ --mode add_engine_to_rekordbox_usb
.\.venv\Scripts\python.exe -m djcu2 usb sync E:\ --mode add_rekordbox_to_engine_usb
```

## Quick Start (Windows)

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\pip.exe install -e . --no-build-isolation --no-deps
```

Launch the desktop GUI:

```powershell
.\djcu2.bat gui
```

Or use the CLI:

```powershell
.\.venv\Scripts\python.exe -m djcu2 detect
.\.venv\Scripts\python.exe -m djcu2 demo
.\.venv\Scripts\python.exe -m djcu2 convert --from rekordbox_xml --source C:\path\rekordbox.xml --to traktor_nml=C:\out\collection.nml --dry-run
.\.venv\Scripts\python.exe -m djcu2 backups
.\.venv\Scripts\python.exe -m djcu2 mashup --demo
.\.venv\Scripts\python.exe -m djcu2 transitions --demo
.\.venv\Scripts\python.exe -m djcu2 update
```

## Quick Start (Linux)

On Ubuntu/Debian-based distributions, install the Qt6 runtime dependencies if not already present:

```bash
sudo apt-get update
sudo apt-get install -y libegl1 libgl1 libfontconfig1 libdbus-1-3 libxkbcommon0 libxcb-cursor0 libpulse0 libgstreamer1.0-0 libgstreamer-plugins-base1.0-0
```

Create a virtual environment and install DJCU2-Win:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e . --no-build-isolation --no-deps
chmod +x ./djcu2.sh
```

Launch the desktop GUI:

```bash
./djcu2.sh gui
```

Or use the CLI:

```bash
./djcu2.sh detect
./djcu2.sh demo
./djcu2.sh usb drives
./djcu2.sh convert --from rekordbox_xml --source ~/rekordbox.xml --to traktor_nml=~/out/collection.nml --dry-run
./djcu2.sh mashup --demo
./djcu2.sh update
```

## Quick Start (macOS Apple Silicon)

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e . --no-build-isolation --no-deps
chmod +x ./djcu2.sh
./djcu2.sh gui
```

## Safety & Backups

- Source libraries are always opened **strictly read-only**.
- Before overwriting any existing target file or directory (unless `--dry-run` is active), `BackupManager` creates a timestamped snapshot under `%LOCALAPPDATA%\DJCU2-Win\backups` (Windows), `${XDG_DATA_HOME:-~/.local/share}/djcu2-win/backups` (Linux), or `~/Library/Application Support/DJCU2-Win/backups` (macOS).
- Run tests cleanly in isolation:

```powershell
.\.venv\Scripts\pytest.exe
```

## Volume Normalization

DJCU2-Win supports both **non-destructive loudness/autogain metadata** and **two-pass EBU R128 (`loudnorm`) audio normalization** via bundled FFmpeg (`imageio-ffmpeg`), targeting `-9.0 LUFS` / `-1.0 dBTP` by default (configurable in both the GUI and CLI). Original source audio files are never overwritten in audio mode.

```powershell
.\.venv\Scripts\python.exe -m djcu2 convert --from rekordbox_xml --source C:\path\rekordbox.xml --to traktor_nml=C:\out\collection.nml --normalize metadata --target-lufs -9.0
.\.venv\Scripts\python.exe -m djcu2 usb sync E:\ --from rekordbox_xml --source C:\path\rekordbox.xml --normalize both --target-lufs -9.0 --true-peak -1.0 --write-replaygain-tags
```

## Standalone Windows Release Packaging

Build a self-contained portable Windows x64 bundle (no Python installation required on the target PC) containing `DJCU2-Win.exe` (GUI), `djcu2-cli.exe` (CLI), and all PySide6/Qt6, `mutagen`, bundled FFmpeg (`imageio-ffmpeg`), SQLite, and VC++ runtime dependencies inside `_internal\`:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\build_exe.ps1
```

Outputs are written to `dist\`:
- `dist\DJCU2-Win-v2.4.0-win-x64\` (portable extracted app folder)
- `dist\DJCU2-Win-v2.4.0-win-x64.zip` (distributable portable archive)
- `dist\DJCU2-Win-v2.4.0-win-x64.zip.sha256` (SHA-256 checksum)

## Standalone Linux Release Packaging

Build a self-contained portable Linux x64 bundle (no Python installation required on the target machine) containing `DJCU2-Win` (GUI), `djcu2-cli` (CLI), and all PySide6/Qt6, `mutagen`, bundled FFmpeg (`imageio-ffmpeg`), and SQLite dependencies inside `_internal/`:

```bash
chmod +x ./scripts/build_linux.sh
./scripts/build_linux.sh
```

Outputs are written to `dist/`:
- `dist/DJCU2-Win-v2.4.0-linux-x64/` (portable extracted app folder)
- `dist/DJCU2-Win-v2.4.0-linux-x64.tar.gz` (distributable portable archive)
- `dist/DJCU2-Win-v2.4.0-linux-x64.tar.gz.sha256` (SHA-256 checksum)

To install a user-local Freedesktop desktop entry, application icon (`~/.local/share/icons/hicolor/256x256/apps/djcu2-win.png`), and `~/.local/bin/djcu2-cli` symlink from the extracted bundle (no `sudo` required):

```bash
cd dist/DJCU2-Win-v2.4.0-linux-x64
./install_linux_desktop.sh
```

## Standalone macOS Apple Silicon Release Packaging

Build a self-contained, ad-hoc signed `DJCU2-Win.app` bundle (with embedded `djcu2-cli`, PySide6/Qt6, `mutagen`, and bundled arm64 FFmpeg), DMG, ZIP, and SHA-256 checksums on an Apple Silicon Mac:

```bash
chmod +x ./scripts/build_macos_arm64.sh
./scripts/build_macos_arm64.sh
```

Outputs are written to `dist/`:
- `dist/DJCU2-Win.app` (ad-hoc signed Apple Silicon app bundle)
- `dist/DJCU2-Win-v2.4.0-macos-arm64.dmg` + `.sha256`
- `dist/DJCU2-Win-v2.4.0-macos-arm64.zip` + `.sha256`

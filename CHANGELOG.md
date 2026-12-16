# Changelog

All notable changes to **DJCU2-Win** are documented in this file.

## [2.0.0] - 2026-12-15

### Added
- **9 DJ Ecosystems Supported (Read & Write):**
  - `rekordbox_xml` (Pioneer Rekordbox XML)
  - `rekordbox_usb` (Pioneer Rekordbox USB `PIONEER/rekordbox/export.pdb` + `USBANLZ`)
  - `traktor_nml` (Native Instruments Traktor NML)
  - `serato` (Serato DJ `_Serato_` `database V2`, `Subcrates`, Markers2/BeatGrid audio tags)
  - `virtualdj` (VirtualDJ `database.xml`, `.vdjfolder`, `.m3u`)
  - `engine_dj` (Denon Engine DJ `Database2/m.db`)
  - `djay_pro` (Algoriddim djay Pro SQLite & JSON)
  - `itunes_xml` (Apple Music / iTunes Library XML)
  - `djcu_archive` (Portable `.djcu` ZIP Archive)
- **Single-Copy Dual Rekordbox + Engine DJ USB Sync:**
  - Modes: `dual_from_source`, `add_engine_to_rekordbox_usb`, and `add_rekordbox_to_engine_usb`.
  - Shares one copy of each track under `<USB_ROOT>/Contents/<Artist>/<Album>/<Filename>`, cutting audio footprint in half.
  - Strictly enforces read-only access on source USB databases (`PIONEER/` or `Engine Library/`) and filters Engine DJ stem tracks during conversion.
  - Pioneer `export.pdb` DeviceSQL pagination and `USBANLZ` waveform generation (`PWAV`, `PWV2`, `PWV3`, `PWV4`, `PWV5`).
- **Cross-Format Playlist Order Parity:** Preserves hierarchical folder trees, sibling playlist order, and track order across every ecosystem.
- **EBU R128 Volume Normalization:**
  - Supports non-destructive loudness/autogain metadata parity (`--normalize metadata`), two-pass linear EBU R128 `loudnorm` audio normalization on copied/USB audio (`--normalize audio`), or both (`--normalize both`).
  - Defaults to `-9.0 LUFS` integrated loudness and `-1.0 dBTP` true peak ceiling (configurable in both GUI and CLI), plus optional ReplayGain 2.0 / `DJCU2_*` audio tags (`--write-replaygain-tags`).
  - Uses bundled `imageio-ffmpeg` binary so no external FFmpeg installation is required; strictly prevents overwriting source audio files.
- **Safety, Backups & Standalone Distribution:**
  - Timestamped automatic backups saved under `%LOCALAPPDATA%\DJCU2-Win\backups` before modifying target libraries.
  - Standalone Windows x64 portable bundle (`DJCU2-Win.exe` + `djcu2-cli.exe` + `_internal\`) with shortcut helper (`Create-Shortcuts.ps1`) and Inno Setup script (`packaging\djcu2.iss`).

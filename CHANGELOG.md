# Changelog

All notable changes to **DJCU2-Win** are documented in this file.

## [2.4.0] - 2026-12-19

### Added
- **Unified Windows, Linux & macOS Apple Silicon (arm64) Support:**
  - Merged `djcu2-mac` into the unified `djcu2-win` repository so all three desktop platforms share one codebase, test suite, auto-updater feed, and release pipeline.
  - Extended [platform_paths.py](djcu2/core/platform_paths.py) with `is_macos()`, `~/Library/Application Support/DJCU2-Win` data/config paths, `iter_macos_volumes()`, and `DJCU2_BACKUP_DIR` override support in [backup.py](djcu2/core/backup.py).
  - Added native macOS `/Volumes` + `diskutil info -plist` removable USB drive detection and inspection ([usb.py](djcu2/core/usb.py)), with APFS/NTFS compatibility warnings and HFS+ support.
  - Added `select_preferred_macos_asset()` in [updater.py](djcu2/core/updater.py) (prefers `macos-arm64.dmg` → `macos-arm64.zip` on macOS, while keeping Linux `.tar.gz` and Windows `.zip` selection intact).
  - Added cross-platform `path_to_file_uri()` / `file_uri_to_path()` in [translate.py](djcu2/core/translate.py), Homebrew/MacPorts FFmpeg lookup in [loudness.py](djcu2/core/loudness.py), and platform-safe `creationflags` handling in [waveform.py](djcu2/core/waveform.py).
  - Updated all 9 DJ format adapters with macOS `/Volumes` discovery, Serato POSIX/`/Volumes` path encoding, Traktor `Macintosh HD` / external volume round-tripping (preserving Linux empty-volume behavior), Engine DJ POSIX-on-Windows relpath safety, and macOS library auto-detection for Rekordbox XML, VirtualDJ, djay Pro, and Apple Music.
  - Added macOS `.icns` icon bundle (`djcu2/assets/djcu2.icns`), `scripts/generate_mac_icon.py`, native top menu bar (`File`, `View`, `Tools`) with standard shortcuts, `apply_macos_appearance()`, APFS/HFS+ USB badges, `Reveal in Finder` update dialog button, `packaging/djcu2_mac.spec`, and `scripts/build_macos_arm64.sh` (DMG + ZIP + ad-hoc signing + SHA-256).
  - Expanded [.github/workflows/build.yml](.github/workflows/build.yml) to a unified 3-OS CI & release workflow (`windows-latest`, `ubuntu-latest`, and `macos-15` arm64) attaching all 8 release assets in a single GitHub Release.

## [2.3.0] - 2026-12-18

### Added
- **Native Windows & Linux Cross-Platform Support:**
  - New platform layer ([platform_paths.py](djcu2/core/platform_paths.py)) resolving XDG directories (`$XDG_DATA_HOME/djcu2-win`, `$XDG_CONFIG_HOME/djcu2-win`) on Linux and `%LOCALAPPDATA%\DJCU2-Win` on Windows, with `/proc/mounts` octal-escape parsing and deduplicated `iter_mounted_volumes()`.
  - Native Linux removable USB drive detection and inspection ([usb.py](djcu2/core/usb.py)) via `/proc/mounts`, `/sys/block`, USB bus symlinks, and `/dev/disk/by-label/`, normalizing `vfat`/`exfat`/`ntfs3`/`hfsplus`/`ext4` and warning on non-CDJ-compatible filesystems (`NTFS`, `EXT4`, `BTRFS`, `XFS`).
  - Platform-aware release asset selection (`select_preferred_asset` in [updater.py](djcu2/core/updater.py)) choosing Linux `.tar.gz`/`.AppImage`/`.zip` on Linux and Windows `.zip`/`Setup.exe` on Windows.
  - All 9 DJ format adapters updated with cross-platform mounted USB discovery (`iter_mounted_volumes()`), Linux XDG + Wine/Proton desktop library auto-detection, and POSIX `/home/dj/Music/...` audio path round-trip accuracy.
  - 256×256 PNG application icon (`djcu2/assets/djcu2.png`), Linux sans-serif font fallbacks, pure-LF launcher (`djcu2.sh`), standalone Linux PyInstaller spec (`packaging/djcu2_linux.spec`) + `scripts/build_linux.sh` (`.tar.gz` + `.sha256`), Freedesktop `.desktop` entry + user-local installer (`packaging/install_linux_desktop.sh`), `.gitattributes` enforcing LF endings, and dual-OS GitHub Actions CI ([.github/workflows/build.yml](.github/workflows/build.yml)) building & testing both `ubuntu-latest` and `windows-latest`.

### Fixed
- Fixed `DualUSBSyncEngine._sync_audio_pool()` to decode POSIX `file://localhost/home/...` URIs cleanly without Windows backslash corruption, and forwarded explicit `platform` in `inspect_usb_target()`.
- Guarded `subprocess.CREATE_NO_WINDOW` and Windows-only `find_ffmpeg()` checks on Linux, and preserved leading `/` in `canonicalize_path()` for POSIX paths.
- Guarded Win32 USB mocks in `tests/test_usb_sync.py` so the full pytest suite passes on both Linux and Windows CI.

### Changed
- Expanded automated test suite to **219 passing tests** across Windows & Linux platform, adapter, USB, GUI, packaging, waveform, Set Designer, Music Discovery, Mashup & Transition Finder, and auto-updater suites.

---

## [2.2.1] - 2026-12-18

### Fixed
- **GitHub API 403 Rate-Limit Bypass in Auto-Updater ([updater.py](djcu2/core/updater.py)):**
  - Switched unauthenticated public update checks to GitHub's un-rate-limited `releases.atom` feed + `/releases/expanded_assets/<tag>` resolver (`source = "github_releases_feed"`), avoiding the 60 req/hr unauthenticated `api.github.com` HTTP 403 quota on shared/VPN IPs while preserving release notes, pre-release filtering, and `.zip`/`.sha256` asset downloads.
  - Added automatic fallback to the Atom feed if REST API checks return HTTP `403` or `429`.

### Changed
- Expanded automated test suite to **177 passing tests** (adding Atom feed & HTTP 403 fallback tests in [test_updater.py](tests/test_updater.py)).

---

## [2.2.0] - 2026-12-18

### Added
- **Mixed In Key-Style Mashup & Transition Finder:**
  - Core harmonic engine ([mashup_finder.py](djcu2/core/mashup_finder.py)) featuring exact Circle of Fifths semitone transpose (`±1` / `±2` semitones), **Natural Vinyl Pitch-Lock** detection (Key Lock OFF BPM pitch shifts landing within `0.35` semitones of an exact or relative Camelot lock), Half/Double-Time BPM matching, Acapella/Vocal + Instrumental/Club Mix role detection, all 8 Mixed In Key transition techniques (*Perfect Match*, *Smooth Flow ±1*, *Mood Switch*, *Energy Boost +2*, *Semitone Lift +7*, *Diagonal Pivot*, *Half/Double Bridge*, *Creative Cut*), cue-aware Mix-Out / Mix-In phrase blueprints, and Markdown/CSV exporters.
  - Simultaneous dual-deck **Mashup Audition** (`SetAudioPreviewController.preview_mashup`) and real-time equal-power crossfader (`set_mashup_balance`) in [audio_preview.py](djcu2/gui/audio_preview.py).
  - Dedicated **Tab 4: `Mashup & Transitions`** ([mashup_panel.py](djcu2/gui/mashup_panel.py)) with Mashup & Transition modes, Seed Track & Playlist scoping, smart harmonic/BPM/role/technique/energy filters, side-by-side Deck A & Deck B **3-Band RGB `WaveformWidget`** cards, live Mix Blueprint inspector, live Mashup & Transition audition transport, right-click **"Find Mashups / Transitions"** from Library Converter, and **Send Pair to Set Designer** (`append_transition_pair`).
  - CLI `djcu2 mashup` and `djcu2 transitions` subcommands (`--demo`, `--from`, `--source`, `--playlist`, `--seed`, `--min-score`, `--max-bpm-pct`, `--max-transpose`, `--role`, `--technique`, `--energy`, `--export-md`, `--export-csv`, `--json`).

### Fixed
- **Large-Library OOM Crash & Memory Optimization:**
  - Replaced `O(N²)` `seen_pairs`/`seen_directed` sets and unbounded candidate lists in `find_mashups()` and `find_transitions()` with Camelot-bucketed Top-K min-heap search (`_TopKPairHeap`), disjoint BPM interval merging, and allocation-free numeric pre-scoring — cutting dense 5,000-track scans from ~4.7 GB OOM to **1.40 MB / 0.62s** for mashups and **1.01 MB / 0.34s** for transitions.
  - Added `AUTO_SEARCH_MAX_TRACKS = 500` guard in `MashupTransitionPanel.set_library()` so loading large libraries skips automatic all-pairs scanning until requested.
  - Added a 50 MB raw-PCM size guard in [waveform.py](djcu2/core/waveform.py) so oversized `.wav` files safely fall back to downsampled `11025 Hz` mono FFmpeg decoding.

### Changed
- Expanded automated test suite to **175 passing tests** (adding 20 unit, 5,000-track memory/speed, CLI, and GUI Mashup & Transition tests).

### Screenshots

#### Mashup & Transitions Finder with Dual-Deck RGB Waveforms
![Mashup & Transitions Finder with Dual-Deck RGB Waveforms](docs/screenshots/mashup-transitions-finder.png)

---

## [2.1.0] - 2026-12-18

### Added
- **3-Band RGB DJ Waveforms:**
  - New core waveform engine ([waveform.py](djcu2/core/waveform.py)) supporting instant decoding of stored Rekordbox/Engine DJ RGB overview waveforms (`waveform_overview_rgb_b64`, `waveform_overview_rgb`, `engine_overview_waveform`), fast stdlib 16-bit PCM `.wav` analysis, and universal audio decoding (`.mp3`, `.flac`, `.m4a`, `.aiff`, `.ogg`, `.aac`) via bundled FFmpeg (`imageio-ffmpeg`).
  - Splits audio into normalized Low (<250 Hz), Mid (250–2200 Hz), and High (>2200 Hz) bands with a thread-safe 256-entry LRU cache and asynchronous `WaveformWorker(QThread)` loading.
  - Interactive `WaveformWidget` ([waveform_widget.py](djcu2/gui/waveform_widget.py)) with **3-Band RGB**, **Classic Blue**, and **Neon Spectrum** color modes, click/drag scrubbing, playhead cursor, beatgrid lines, loop spans, Hot Cue / Memory Cue flags, and Mix-In (`IN`) / Mix-Out (`OUT`) markers.
  - Integrated into the **Library Converter** `CueTimelineWidget` inspector and the shared `AudioPreviewBar` across **Set Designer** and **Music Discovery**.
- **DJ Set Designer:**
  - Camelot harmonic compatibility scoring (same key, ±1 adjacent, relative major/minor, diagonal, energy boost/drop, clash detection), BPM stretch/half-time/double-time checks, and 5 target energy curve presets (*Warmup -> Peak -> Cooldown*, *Rising Warmup*, *Peak-Time Club*, *Rollercoaster*, *Chill Lounge*).
  - **Auto-Design Set** & **Smart Reorder**, **Compatible Next Tracks** live pool filtering, interactive **Set Flow Timeline**, and **Mix-In / Mix-Out** cue assignment with transition overlap & style controls.
  - **Playlist-Anchored Set Design:** **Load As-Is** or **Design Around** an existing playlist (preserve order, harmonic reorder, or expand with smooth bridge tracks from your full library).
  - **Write New Playlist to DJ Apps:** Safely merge designed sets into existing Rekordbox XML/USB, Engine DJ, Traktor, Serato, VirtualDJ, djay Pro, iTunes XML, or DJCU Archive targets with automatic backups, optional embedded Mix-In/Mix-Out cues, and a live **Export Status Bar** with `View Report`.
  - Dual-deck `QtMultimedia` audio & crossfade transition preview, JSON set save/load, M3U8 & HTML/Markdown set sheet exports, and `djcu2 set` CLI subcommands (`design`, `analyze`, `write`, `export`).
- **Music Discovery:**
  - **Local Crate Digging** (*Similar in My Library*, *Hidden Gems* with low play counts) and **Untracked Folder Scanner** (reading ID3/FLAC/MP4/Ogg tags via `mutagen` while excluding tracks already in your library).
  - **Zero-Key Online Discovery:** Queries Deezer & Apple/iTunes Search APIs with harmonic/BPM matching, 30-second streaming previews inside the `AudioPreviewBar`, and store search links (Beatport, Bandcamp, Traxsource, Juno Download, Discogs).
  - Persistent **Crate Wishlist** (`%LOCALAPPDATA%\DJCU2-Win\wishlist.json`) with JSON save/load and Markdown/CSV exports, plus one-click **Discover Similar** and **Add to Set Designer** handoffs.
- **Automatic Update Checker & Verified Downloads:**
  - Core update engine ([updater.py](djcu2/core/updater.py)) with SemVer comparison, GitHub Releases API checks (with `/tags` 404 fallback, custom manifest URL override via `DJCU2_UPDATE_URL`, and optional `DJCU2_GITHUB_TOKEN` auth), and persistent preferences under `%LOCALAPPDATA%\DJCU2-Win\update_settings.json`.
  - Non-blocking background startup check (`UpdateCheckWorker`), dismissible top `UpdateBannerWidget`, tab-bar `Check Updates` button & version badge, and `UpdateDialog` ([update_dialog.py](djcu2/gui/update_dialog.py)) with release notes, check-frequency & pre-release settings, skip-version support, and SHA-256 verified in-app asset downloads (`UpdateDownloadWorker`).
  - CLI `djcu2 update` subcommand (`--prerelease`, `--download`, `--auto-check on|off`, `--json`).

### Changed
- Updated `AudioPreviewBar` cue layout to flush cleared placeholder labels immediately and prevent cue pill horizontal overlap.
- Updated `packaging/djcu2.spec` to include `PySide6.QtMultimedia` for audio preview playback in frozen builds.
- Expanded automated test suite to **155 passing tests** across core adapters, USB sync, loudness, Set Designer, Music Discovery, waveforms, auto-updater, and offscreen PySide6 GUI workflows.

### Screenshots

#### Library Converter & 3-Band RGB Waveform Inspector
![Library Converter with 3-Band RGB Waveform Inspector](docs/screenshots/library-converter-waveforms.png)

#### Set Designer, Energy Timeline & Audio Preview Waveform
![Set Designer with Energy Curve and Waveform Preview](docs/screenshots/set-designer-waveforms.png)

#### Music Discovery & Crate Wishlist
![Music Discovery Tab with Crate Wishlist and Waveform Preview](docs/screenshots/music-discovery.png)

#### Dual Rekordbox + Engine DJ USB Sync
![Dual Rekordbox + Engine DJ Single-Copy USB Sync](docs/screenshots/dual-usb-sync.png)

---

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

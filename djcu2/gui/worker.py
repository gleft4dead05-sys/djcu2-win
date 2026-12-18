"""Asynchronous QThread workers for non-blocking library scanning and conversion."""

from __future__ import annotations

from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QThread, Signal

from djcu2.adapters import get_adapter
from djcu2.core.discovery import discover_online_tracks, scan_untracked_local_folder
from djcu2.core.engine import ConversionEngine
from djcu2.core.model import ConversionOptions, FormatId, Library, Track
from djcu2.core.set_designer import DJSet, write_set_to_dj_apps
from djcu2.core.updater import (
    DEFAULT_TIMEOUT_SECONDS,
    UpdateAsset,
    UpdateCheckResult,
    check_for_updates,
    download_update_asset,
)
from djcu2.core.waveform import DEFAULT_WAVEFORM_COLUMNS, get_or_compute_waveform


class ScanWorker(QThread):
    """Background worker that reads a DJ library via its format adapter."""

    progress_message = Signal(str)
    finished_library = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        source_format: FormatId,
        source_path: str,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.source_format = source_format
        self.source_path = source_path

    def run(self) -> None:
        try:
            self.progress_message.emit(
                f"Scanning {self.source_format.value} library at {self.source_path}..."
            )
            adapter = get_adapter(self.source_format)
            library = adapter.read(self.source_path)
            self.finished_library.emit(library)
        except Exception as exc:
            self.failed.emit(str(exc))


class ConvertWorker(QThread):
    """Background worker running ConversionEngine across all selected targets."""

    progress_updated = Signal(int, int, str)
    finished_report = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        source_format: Optional[FormatId],
        source_path: str,
        targets: list[tuple[FormatId, str]],
        options: ConversionOptions,
        source_library: Optional[Library] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.source_format = source_format
        self.source_path = source_path
        self.targets = list(targets)
        self.options = options
        self.source_library = source_library

    def run(self) -> None:
        try:
            engine = ConversionEngine()

            def _cb(current: int, total: int, message: str) -> None:
                self.progress_updated.emit(current, total, message)

            if self.source_library is not None:
                report = engine.convert_library(
                    source_library=self.source_library,
                    targets=self.targets,
                    options=self.options,
                    progress_cb=_cb,
                )
            else:
                if self.source_format is None:
                    raise ValueError("Source format is required when no library is loaded.")
                report = engine.convert(
                    source_format=self.source_format,
                    source_path=self.source_path,
                    targets=self.targets,
                    options=self.options,
                    progress_cb=_cb,
                )
            self.finished_report.emit(report)
        except Exception as exc:
            self.failed.emit(str(exc))


class SetExportWorker(QThread):
    """Background worker that writes a DJ set as a new playlist into target DJ apps."""

    progress_updated = Signal(int, int, str)
    finished_report = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        dj_set: DJSet,
        source_library: Library,
        targets: list[tuple[FormatId, str]],
        *,
        playlist_name: Optional[str] = None,
        folder_path: Optional[str] = None,
        embed_mix_cues: bool = True,
        incremental_merge: bool = True,
        ensure_unique_playlist: bool = True,
        create_backup: bool = True,
        backup_dir: Optional[str] = None,
        dry_run: bool = False,
        key_format: str = "camelot",
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.dj_set = dj_set
        self.source_library = source_library
        self.targets = list(targets)
        self.playlist_name = playlist_name
        self.folder_path = folder_path
        self.embed_mix_cues = embed_mix_cues
        self.incremental_merge = incremental_merge
        self.ensure_unique_playlist = ensure_unique_playlist
        self.create_backup = create_backup
        self.backup_dir = backup_dir
        self.dry_run = dry_run
        self.key_format = key_format

    def run(self) -> None:
        try:
            report = write_set_to_dj_apps(
                self.dj_set,
                self.source_library,
                self.targets,
                playlist_name=self.playlist_name,
                folder_path=self.folder_path,
                embed_mix_cues=self.embed_mix_cues,
                incremental_merge=self.incremental_merge,
                ensure_unique_playlist=self.ensure_unique_playlist,
                create_backup=self.create_backup,
                backup_dir=self.backup_dir,
                dry_run=self.dry_run,
                key_format=self.key_format,
                progress_cb=lambda c, t, m: self.progress_updated.emit(c, t, m),
            )
            self.finished_report.emit(report)
        except Exception as exc:
            self.failed.emit(str(exc))


class DiscoveryWorker(QThread):
    """Background worker for online music catalog queries and local folder scanning."""

    progress_message = Signal(str)
    finished_results = Signal(list, list)
    failed = Signal(str)

    def __init__(
        self,
        mode: str,
        *,
        library: Optional[Library] = None,
        seed_track: Optional[Track] = None,
        query: str = "",
        genre: str = "",
        target_bpm: Optional[float] = None,
        exclude_owned: bool = True,
        folder_path: str = "",
        limit: int = 30,
        http_get_json: Optional[Callable[[str, float], dict[str, Any]]] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.mode = mode
        self.library = library
        self.seed_track = seed_track
        self.query = query
        self.genre = genre
        self.target_bpm = target_bpm
        self.exclude_owned = exclude_owned
        self.folder_path = folder_path
        self.limit = limit
        self.http_get_json = http_get_json

    def run(self) -> None:
        try:
            if self.mode == "online":
                self.progress_message.emit("Querying Deezer & iTunes catalogs for new tracks...")
                tracks, warnings = discover_online_tracks(
                    query=self.query,
                    seed_track=self.seed_track,
                    genre=self.genre,
                    target_bpm=self.target_bpm,
                    existing_library=self.library,
                    exclude_owned=self.exclude_owned,
                    limit=self.limit,
                    http_get_json=self.http_get_json,
                )
                self.finished_results.emit(tracks, warnings)
            elif self.mode == "untracked_folder":
                self.progress_message.emit(f"Scanning folder: {self.folder_path}...")
                tracks = scan_untracked_local_folder(
                    self.folder_path,
                    existing_library=self.library,
                    seed_track=self.seed_track,
                )
                self.finished_results.emit(tracks, [])
            else:
                raise ValueError(f"Unsupported async discovery mode: {self.mode!r}")
        except Exception as exc:
            self.failed.emit(str(exc))


class WaveformWorker(QThread):
    """Background worker extracting 3-band RGB overview waveforms off the UI thread."""

    waveform_ready = Signal(str, object)
    failed = Signal(str, str)

    def __init__(
        self,
        track: Track,
        track_key: str,
        target_columns: int = DEFAULT_WAVEFORM_COLUMNS,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.track = track
        self.track_key = track_key
        self.target_columns = target_columns

    def run(self) -> None:
        try:
            if self.isInterruptionRequested():
                return
            wf = get_or_compute_waveform(self.track, target_columns=self.target_columns)
            if not self.isInterruptionRequested():
                self.waveform_ready.emit(self.track_key, wf)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(self.track_key, str(exc))


class UpdateCheckWorker(QThread):
    """Background worker checking GitHub Releases or a custom manifest for updates."""

    finished_result = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        *,
        current_version: str,
        repo: Optional[str] = None,
        manifest_url: Optional[str] = None,
        include_prereleases: bool = False,
        skipped_version: Optional[str] = None,
        is_manual: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        http_get_json: Optional[Callable[[str, float], Any]] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.current_version = current_version
        self.repo = repo
        self.manifest_url = manifest_url
        self.include_prereleases = include_prereleases
        self.skipped_version = skipped_version
        self.is_manual = is_manual
        self.timeout = timeout
        self.http_get_json = http_get_json

    def run(self) -> None:
        try:
            if self.isInterruptionRequested():
                return
            result: UpdateCheckResult = check_for_updates(
                current_version=self.current_version,
                repo=self.repo,
                manifest_url=self.manifest_url,
                include_prereleases=self.include_prereleases,
                skipped_version=self.skipped_version,
                timeout=self.timeout,
                http_get_json=self.http_get_json,
            )
            if not self.isInterruptionRequested():
                self.finished_result.emit(result)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))


class UpdateDownloadWorker(QThread):
    """Background worker downloading and verifying a release update asset."""

    progress_updated = Signal(int, int)
    finished_download = Signal(str, object)
    failed = Signal(str)

    def __init__(
        self,
        asset: UpdateAsset,
        dest_dir: str,
        *,
        verify_sha256: bool = True,
        timeout: float = 30.0,
        url_opener: Optional[Callable[..., Any]] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.asset = asset
        self.dest_dir = dest_dir
        self.verify_sha256 = verify_sha256
        self.timeout = timeout
        self.url_opener = url_opener

    def run(self) -> None:
        try:
            path, verified = download_update_asset(
                self.asset,
                self.dest_dir,
                verify_sha256=self.verify_sha256,
                progress_cb=lambda done, total: self.progress_updated.emit(done, total),
                cancel_check=self.isInterruptionRequested,
                timeout=self.timeout,
                url_opener=self.url_opener,
            )
            if not self.isInterruptionRequested():
                self.finished_download.emit(str(path), verified)
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))

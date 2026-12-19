"""In-app update notification banner and update preferences/download dialog."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys
from typing import Any, Callable, Optional

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from djcu2 import __app_name__, __version__
from djcu2.core.updater import (
    UpdateCheckResult,
    UpdateSettings,
    UpdateStatus,
    is_safe_http_url,
    save_update_settings,
)
from djcu2.gui.theme import COLORS, apply_dark_title_bar
from djcu2.gui.widgets import make_badge
from djcu2.gui.worker import UpdateDownloadWorker

_INTERVAL_OPTIONS: list[tuple[str, float]] = [
    ("Every launch", 0.0),
    ("Every 12 hours", 12.0),
    ("Daily (recommended)", 24.0),
    ("Weekly", 168.0),
]


def _format_size(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "size unknown"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f} KB"
    return f"{size_bytes} B"


def _format_timestamp(iso_str: Optional[str]) -> str:
    if not iso_str:
        return "Never"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_str


def _set_badge_tone(label: QLabel, text: str, tone: str) -> None:
    label.setText(text)
    if tone == "neutral":
        label.setProperty("tone", None)
    else:
        label.setProperty("tone", tone)
    label.style().unpolish(label)
    label.style().polish(label)


class UpdateBannerWidget(QFrame):
    """Non-intrusive top banner shown when a newer DJCU2-Win version is available."""

    view_details_requested = Signal()
    open_release_requested = Signal(str)
    skip_version_requested = Signal(str)
    dismissed = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("UpdateBanner")
        self._release_url: str = ""
        self._latest_version: str = ""

        self.setStyleSheet(
            f"""
            QFrame#UpdateBanner {{
                background-color: {COLORS["bg_card"]};
                border: 1px solid {COLORS["accent"]};
                border-radius: 6px;
            }}
            """
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(8)

        self.badge_label = QLabel("UPDATE")
        self.badge_label.setStyleSheet(
            f"""
            background-color: {COLORS["accent"]};
            color: #081018;
            font-weight: 700;
            font-size: 10px;
            padding: 2px 7px;
            border-radius: 4px;
            """
        )
        layout.addWidget(self.badge_label)

        self.message_label = QLabel("")
        self.message_label.setStyleSheet("font-weight: 600; color: #F1F5F9;")
        layout.addWidget(self.message_label, 1)

        self.view_btn = QPushButton("View Update...")
        self.view_btn.setProperty("variant", "primary")
        self.view_btn.setStyleSheet("padding: 4px 10px;")
        self.view_btn.clicked.connect(self.view_details_requested.emit)
        layout.addWidget(self.view_btn)

        self.open_btn = QPushButton("Open Release")
        self.open_btn.setProperty("variant", "secondary")
        self.open_btn.setStyleSheet("padding: 4px 10px;")
        self.open_btn.clicked.connect(self._on_open_clicked)
        layout.addWidget(self.open_btn)

        self.skip_btn = QPushButton("Skip Version")
        self.skip_btn.setStyleSheet("padding: 4px 10px;")
        self.skip_btn.clicked.connect(self._on_skip_clicked)
        layout.addWidget(self.skip_btn)

        self.dismiss_btn = QPushButton("✕")
        self.dismiss_btn.setToolTip("Dismiss for this session")
        self.dismiss_btn.setFixedWidth(26)
        self.dismiss_btn.setStyleSheet("padding: 3px 0px;")
        self.dismiss_btn.clicked.connect(self._on_dismiss_clicked)
        layout.addWidget(self.dismiss_btn)

        self.setVisible(False)

    def show_update(self, result: UpdateCheckResult) -> None:
        self._latest_version = result.latest_version or ""
        self._release_url = result.release_url if is_safe_http_url(result.release_url) else ""
        ver_display = f"v{self._latest_version}" if self._latest_version else "New release"
        cur_display = f"v{result.current_version}"
        pre_tag = " [pre-release]" if result.is_prerelease else ""
        self.message_label.setText(
            f"{__app_name__} {ver_display}{pre_tag} is available (installed: {cur_display})"
        )
        self.open_btn.setEnabled(bool(self._release_url))
        self.skip_btn.setEnabled(bool(self._latest_version))
        self.setVisible(True)

    def _on_open_clicked(self) -> None:
        if self._release_url:
            self.open_release_requested.emit(self._release_url)

    def _on_skip_clicked(self) -> None:
        if self._latest_version:
            self.skip_version_requested.emit(self._latest_version)

    def _on_dismiss_clicked(self) -> None:
        self.setVisible(False)
        self.dismissed.emit()


class UpdateDialog(QDialog):
    """Dialog showing release notes, verified in-app asset download, and auto-check prefs."""

    settings_changed = Signal(object)
    check_requested = Signal()

    def __init__(
        self,
        settings: UpdateSettings,
        settings_path: Optional[str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._settings_path = settings_path
        self._result: Optional[UpdateCheckResult] = None
        self._download_worker: Optional[UpdateDownloadWorker] = None
        self._downloaded_dir: Optional[str] = None
        self._syncing_prefs = False

        self.setWindowTitle(f"{__app_name__} — Software Updates")
        self.setMinimumWidth(560)
        self.resize(600, 500)

        self._build_ui()
        self._sync_prefs_from_settings()
        apply_dark_title_bar(self)

    def showEvent(self, event: object) -> None:
        super().showEvent(event)  # type: ignore[arg-type]
        apply_dark_title_bar(self)

    def closeEvent(self, event: object) -> None:
        if self._download_worker is not None and self._download_worker.isRunning():
            self._download_worker.requestInterruption()
            self._download_worker.wait(3000)
        super().closeEvent(event)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        # Header Row
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        title = QLabel(f"{__app_name__} Updates")
        title.setObjectName("TitleLabel")
        hdr.addWidget(title)

        self.current_version_label = QLabel(f"Installed: v{__version__}")
        self.current_version_label.setObjectName("MutedLabel")
        hdr.addWidget(self.current_version_label)
        hdr.addStretch()

        self.status_badge = make_badge("Idle")
        hdr.addWidget(self.status_badge)
        layout.addLayout(hdr)

        # Details Card
        details_frame = QFrame()
        details_frame.setObjectName("InspectorPanel")
        d_layout = QVBoxLayout(details_frame)
        d_layout.setContentsMargins(10, 10, 10, 10)
        d_layout.setSpacing(6)

        self.summary_label = QLabel("Click 'Check Now' to check GitHub Releases for updates.")
        self.summary_label.setStyleSheet("font-weight: 600; font-size: 13px; color: #F1F5F9;")
        self.summary_label.setWordWrap(True)
        d_layout.addWidget(self.summary_label)

        self.meta_label = QLabel("")
        self.meta_label.setObjectName("MutedLabel")
        self.meta_label.setWordWrap(True)
        d_layout.addWidget(self.meta_label)

        notes_lbl = QLabel("Release Notes")
        notes_lbl.setObjectName("SectionHeader")
        d_layout.addWidget(notes_lbl)

        self.release_notes_edit = QPlainTextEdit()
        self.release_notes_edit.setReadOnly(True)
        self.release_notes_edit.setMinimumHeight(140)
        self.release_notes_edit.setPlaceholderText("No release notes loaded yet.")
        d_layout.addWidget(self.release_notes_edit, 1)

        layout.addWidget(details_frame, 1)

        # Download Progress Row (hidden unless downloading or completed)
        self.download_row = QFrame()
        self.download_row.setObjectName("InspectorPanel")
        dl_layout = QVBoxLayout(self.download_row)
        dl_layout.setContentsMargins(10, 8, 10, 8)
        dl_layout.setSpacing(6)

        dl_top = QHBoxLayout()
        self.download_status_label = QLabel("")
        self.download_status_label.setStyleSheet("color: #CBD5E1;")
        dl_top.addWidget(self.download_status_label, 1)

        self.open_folder_btn = QPushButton(
            "Reveal in Finder" if sys.platform == "darwin" else "Open Folder"
        )
        self.open_folder_btn.setProperty("variant", "secondary")
        self.open_folder_btn.setVisible(False)
        self.open_folder_btn.clicked.connect(self._open_downloaded_folder)
        dl_top.addWidget(self.open_folder_btn)
        dl_layout.addLayout(dl_top)

        self.download_progress = QProgressBar()
        self.download_progress.setRange(0, 100)
        self.download_progress.setValue(0)
        dl_layout.addWidget(self.download_progress)
        self.download_row.setVisible(False)
        layout.addWidget(self.download_row)

        # Automatic Update Preferences
        prefs_group = QGroupBox("Automatic Update Preferences")
        p_layout = QVBoxLayout(prefs_group)
        p_layout.setContentsMargins(10, 10, 10, 10)
        p_layout.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(10)
        self.auto_check_chk = QCheckBox("Automatically check for updates on startup")
        self.auto_check_chk.toggled.connect(self._on_pref_changed)
        row1.addWidget(self.auto_check_chk, 1)

        row1.addWidget(QLabel("Frequency:"))
        self.interval_combo = QComboBox()
        for label, hours in _INTERVAL_OPTIONS:
            self.interval_combo.addItem(label, hours)
        self.interval_combo.currentIndexChanged.connect(self._on_pref_changed)
        row1.addWidget(self.interval_combo)
        p_layout.addLayout(row1)

        self.prerelease_chk = QCheckBox("Include pre-release versions (alpha / beta / rc)")
        self.prerelease_chk.toggled.connect(self._on_pref_changed)
        p_layout.addWidget(self.prerelease_chk)

        row3 = QHBoxLayout()
        self.last_checked_label = QLabel("Last checked: Never")
        self.last_checked_label.setObjectName("MutedLabel")
        row3.addWidget(self.last_checked_label, 1)

        self.clear_skip_btn = QPushButton("Clear Skipped Version")
        self.clear_skip_btn.setStyleSheet("padding: 3px 8px;")
        self.clear_skip_btn.clicked.connect(self._on_clear_skip)
        self.clear_skip_btn.setVisible(False)
        row3.addWidget(self.clear_skip_btn)
        p_layout.addLayout(row3)

        layout.addWidget(prefs_group)

        # Action Buttons
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.check_now_btn = QPushButton("Check Now")
        self.check_now_btn.setProperty("variant", "secondary")
        self.check_now_btn.clicked.connect(self.check_requested.emit)
        btn_row.addWidget(self.check_now_btn)

        self.download_btn = QPushButton("Download Update...")
        self.download_btn.setProperty("variant", "primary")
        self.download_btn.setEnabled(False)
        self.download_btn.clicked.connect(lambda: self.start_download())
        btn_row.addWidget(self.download_btn)

        self.open_release_btn = QPushButton("Open Release Page")
        self.open_release_btn.setEnabled(False)
        self.open_release_btn.clicked.connect(self._open_release_page)
        btn_row.addWidget(self.open_release_btn)

        self.skip_version_btn = QPushButton("Skip This Version")
        self.skip_version_btn.setEnabled(False)
        self.skip_version_btn.clicked.connect(self._on_skip_current_result)
        btn_row.addWidget(self.skip_version_btn)

        btn_row.addStretch()

        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.close_btn)

        layout.addLayout(btn_row)

    # ------------------------------------------------------------------
    # State Sync & Preferences
    # ------------------------------------------------------------------
    def _sync_prefs_from_settings(self) -> None:
        self._syncing_prefs = True
        try:
            self.auto_check_chk.setChecked(bool(self._settings.auto_check))
            self.prerelease_chk.setChecked(bool(self._settings.include_prereleases))
            self.interval_combo.setEnabled(bool(self._settings.auto_check))

            target_hours = float(self._settings.check_interval_hours)
            best_idx = 2  # Daily default
            for idx, (_, hrs) in enumerate(_INTERVAL_OPTIONS):
                if abs(hrs - target_hours) < 0.01:
                    best_idx = idx
                    break
            self.interval_combo.setCurrentIndex(best_idx)

            last_txt = _format_timestamp(self._settings.last_checked_at)
            skip_txt = (
                f"  •  Skipped: v{self._settings.skipped_version}"
                if self._settings.skipped_version
                else ""
            )
            self.last_checked_label.setText(f"Last checked: {last_txt}{skip_txt}")
            self.clear_skip_btn.setVisible(bool(self._settings.skipped_version))
        finally:
            self._syncing_prefs = False

    def _persist_settings(self) -> None:
        save_update_settings(self._settings, self._settings_path)
        self._sync_prefs_from_settings()
        self.settings_changed.emit(self._settings)

    def _on_pref_changed(self) -> None:
        if self._syncing_prefs:
            return
        self._settings.auto_check = self.auto_check_chk.isChecked()
        self._settings.include_prereleases = self.prerelease_chk.isChecked()
        interval_val = self.interval_combo.currentData()
        if interval_val is not None:
            self._settings.check_interval_hours = float(interval_val)
        self.interval_combo.setEnabled(self._settings.auto_check)
        self._persist_settings()

    def _on_clear_skip(self) -> None:
        self._settings.skipped_version = None
        if self._result is not None:
            self._result.is_skipped = False
        self._persist_settings()
        if self._result is not None:
            self.set_result(self._result, self._settings)

    def _on_skip_current_result(self) -> None:
        if self._result is None or not self._result.latest_version:
            return
        self._settings.skipped_version = self._result.latest_version
        self._result.is_skipped = True
        self._persist_settings()
        self.set_result(self._result, self._settings)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def set_checking(self) -> None:
        _set_badge_tone(self.status_badge, "Checking...", "accent")
        self.summary_label.setText("Checking GitHub Releases for a newer version...")
        self.meta_label.setText(f"Repository: {self._settings.repo}")
        self.check_now_btn.setEnabled(False)
        self.download_btn.setEnabled(False)

    def set_result(self, result: UpdateCheckResult, settings: Optional[UpdateSettings] = None) -> None:
        if settings is not None:
            self._settings = settings
        self._result = result
        self._sync_prefs_from_settings()
        self.check_now_btn.setEnabled(True)

        self.current_version_label.setText(f"Installed: v{result.current_version}")
        safe_url = result.release_url if is_safe_http_url(result.release_url) else ""
        self.open_release_btn.setEnabled(bool(safe_url))

        if result.status == UpdateStatus.UPDATE_AVAILABLE:
            badge_text = (
                f"v{result.latest_version} (Skipped)"
                if result.is_skipped
                else f"Update v{result.latest_version}"
            )
            _set_badge_tone(
                self.status_badge,
                badge_text,
                "warning" if result.is_skipped else "accent",
            )
            title_ver = result.release_name or f"v{result.latest_version}"
            self.summary_label.setText(
                f"Version {result.latest_version} is available! ({title_ver})"
            )
            meta_parts = [f"Source: {result.source}"]
            if result.published_at:
                meta_parts.append(f"Published: {_format_timestamp(result.published_at)}")
            if result.preferred_asset is not None:
                asset = result.preferred_asset
                sha_tag = " • SHA-256 verified" if asset.sha256_url else ""
                meta_parts.append(f"Package: {asset.name} ({_format_size(asset.size_bytes)}{sha_tag})")
            else:
                plat_label = (
                    "macOS Apple Silicon"
                    if sys.platform == "darwin"
                    else ("Linux" if sys.platform.startswith("linux") else "Windows")
                )
                meta_parts.append(f"No {plat_label} package asset attached; open release page.")
            self.meta_label.setText("  •  ".join(meta_parts))
            self.release_notes_edit.setPlainText(
                result.release_notes.strip() or "(No release notes provided for this release.)"
            )
            self.download_btn.setEnabled(result.preferred_asset is not None)
            self.skip_version_btn.setEnabled(bool(result.latest_version) and not result.is_skipped)
        elif result.status == UpdateStatus.UP_TO_DATE:
            _set_badge_tone(self.status_badge, "Up to Date", "success")
            latest_str = result.latest_version or result.current_version
            self.summary_label.setText(
                f"You are running the latest version of {__app_name__} (v{result.current_version})."
            )
            meta_parts = [f"Latest release: v{latest_str}", f"Source: {result.source}"]
            if result.published_at:
                meta_parts.append(f"Published: {_format_timestamp(result.published_at)}")
            self.meta_label.setText("  •  ".join(meta_parts))
            self.release_notes_edit.setPlainText(
                result.release_notes.strip() or "Your installation is up to date."
            )
            self.download_btn.setEnabled(False)
            self.skip_version_btn.setEnabled(False)
        else:
            _set_badge_tone(self.status_badge, "Check Failed", "danger")
            self.summary_label.setText("Unable to check for updates.")
            self.meta_label.setText(result.error_message or "Network or API error occurred.")
            self.release_notes_edit.setPlainText(
                result.error_message
                or "Check your internet connection or repository permissions and try again."
            )
            self.download_btn.setEnabled(False)
            self.skip_version_btn.setEnabled(False)

    # ------------------------------------------------------------------
    # Actions & Download
    # ------------------------------------------------------------------
    def _open_release_page(self) -> None:
        if self._result and is_safe_http_url(self._result.release_url):
            QDesktopServices.openUrl(QUrl(self._result.release_url))

    def _open_downloaded_folder(self) -> None:
        if self._downloaded_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._downloaded_dir))

    def start_download(
        self,
        dest_dir: Optional[str] = None,
        url_opener: Optional[Callable[..., Any]] = None,
    ) -> Optional[UpdateDownloadWorker]:
        """Download the preferred Windows update asset via ``UpdateDownloadWorker``."""
        if self._result is None or self._result.preferred_asset is None:
            return None
        if self._download_worker is not None and self._download_worker.isRunning():
            return self._download_worker

        chosen_dir = dest_dir
        if not chosen_dir:
            default_dir = Path.home() / "Downloads"
            start_dir = str(default_dir if default_dir.is_dir() else Path.home())
            chosen_dir = QFileDialog.getExistingDirectory(
                self,
                "Choose Download Folder for DJCU2-Win Update",
                start_dir,
            )
        if not chosen_dir:
            return None

        asset = self._result.preferred_asset
        self._downloaded_dir = str(chosen_dir)
        self.download_row.setVisible(True)
        self.open_folder_btn.setVisible(False)
        self.download_status_label.setText(f"Downloading {asset.name}...")
        self.download_progress.setRange(0, 100)
        self.download_progress.setValue(0)
        self.download_btn.setEnabled(False)
        self.check_now_btn.setEnabled(False)

        worker = UpdateDownloadWorker(
            asset,
            str(chosen_dir),
            verify_sha256=True,
            url_opener=url_opener,
            parent=self,
        )
        worker.progress_updated.connect(self._on_download_progress)
        worker.finished_download.connect(self._on_download_finished)
        worker.failed.connect(self._on_download_failed)
        self._download_worker = worker
        worker.start()
        return worker

    def _on_download_progress(self, done: int, total: int) -> None:
        if total > 0:
            pct = max(0, min(100, int((done / total) * 100)))
            self.download_progress.setRange(0, 100)
            self.download_progress.setValue(pct)
            self.download_status_label.setText(
                f"Downloading... {_format_size(done)} / {_format_size(total)} ({pct}%)"
            )
        else:
            self.download_progress.setRange(0, 0)
            self.download_status_label.setText(f"Downloading... {_format_size(done)}")

    def _on_download_finished(self, file_path: str, sha_verified: object) -> None:
        self.download_btn.setEnabled(
            bool(self._result and self._result.preferred_asset is not None)
        )
        self.check_now_btn.setEnabled(True)
        self.download_progress.setRange(0, 100)
        self.download_progress.setValue(100)
        if sha_verified is True:
            verify_txt = " (SHA-256 verified)"
        else:
            verify_txt = ""
        self.download_status_label.setText(f"Downloaded: {Path(file_path).name}{verify_txt}")
        self._downloaded_dir = str(Path(file_path).parent)
        self.open_folder_btn.setVisible(True)
        _set_badge_tone(self.status_badge, "Downloaded", "success")

    def _on_download_failed(self, error_msg: str) -> None:
        self.download_btn.setEnabled(
            bool(self._result and self._result.preferred_asset is not None)
        )
        self.check_now_btn.setEnabled(True)
        self.download_progress.setRange(0, 100)
        self.download_progress.setValue(0)
        self.download_status_label.setText(f"Download failed: {error_msg}")
        _set_badge_tone(self.status_badge, "Download Failed", "danger")
        if self.isVisible():
            QMessageBox.warning(self, "Update Download Failed", error_msg)

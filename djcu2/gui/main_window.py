"""Main studio window and GUI entry points for DJCU2-Win."""

from __future__ import annotations

from datetime import datetime
import ctypes
from pathlib import Path
import sys
from typing import Any, Callable, Optional

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from djcu2 import __version__
from djcu2.adapters import detect_all_sources, get_adapter
from djcu2.adapters.base import AdapterCapabilities, BaseAdapter
from djcu2.core.backup import BackupManager
from djcu2.core.demo import create_demo_library
from djcu2.core.updater import (
    UpdateCheckResult,
    UpdateSettings,
    UpdateStatus,
    is_safe_http_url,
    load_update_settings,
    save_update_settings,
    should_auto_check,
)
from djcu2.core.waveform import extract_waveform_from_track_extra, get_cached_waveform
from djcu2.core.model import (
    ConversionOptions,
    ConversionReport,
    CueType,
    FormatId,
    Library,
    NormalizationMode,
    PathRemapRule,
    PlaylistNode,
    TargetResult,
    Track,
)
from djcu2.gui.discovery_panel import MusicDiscoveryPanel
from djcu2.gui.mashup_panel import MashupTransitionPanel
from djcu2.gui.set_designer_panel import SetDesignerPanel
from djcu2.gui.theme import COLORS, apply_dark_title_bar, apply_theme, get_stylesheet
from djcu2.gui.update_dialog import UpdateBannerWidget, UpdateDialog
from djcu2.gui.usb_panel import DualUSBPanel
from djcu2.gui.widgets import (
    BackupManagerDialog,
    ConversionReportDialog,
    CuePadStrip,
    CueTimelineWidget,
    PathRemapDialog,
    TargetCardWidget,
    make_badge,
)
from djcu2.gui.worker import ConvertWorker, ScanWorker, UpdateCheckWorker, WaveformWorker


class _PlaceholderAdapter(BaseAdapter):
    """Fallback adapter descriptor used only if a sibling adapter module is unavailable."""

    def __init__(self, fmt: FormatId) -> None:
        self.format_id = fmt
        self.display_name = fmt.value.replace("_", " ").title()
        self.description = "Adapter module unavailable"
        self.capabilities = AdapterCapabilities(can_read=False, can_write=False)

    def read(self, source_path: str) -> Library:
        raise NotImplementedError(f"Adapter for {self.format_id.value} is not available.")

    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        raise NotImplementedError(f"Adapter for {self.format_id.value} is not available.")


def _safe_get_adapter(fmt: FormatId) -> BaseAdapter:
    try:
        return get_adapter(fmt)
    except ModuleNotFoundError:
        return _PlaceholderAdapter(fmt)


def _resolve_app_icon_path() -> Optional[Path]:
    """Return path to app icon (.ico on Windows, .icns on macOS, .png on Linux) in bundle or source."""
    if sys.platform == "win32":
        filenames = ("djcu2.ico", "djcu2.png")
    elif sys.platform == "darwin":
        filenames = ("djcu2.icns", "djcu2.png")
    else:
        filenames = ("djcu2.png", "djcu2.ico")

    search_dirs: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            search_dirs.append(Path(meipass) / "djcu2" / "assets")
            search_dirs.append(Path(meipass))
        # macOS .app bundle layout: <App>.app/Contents/MacOS/<exe> -> ../Resources/
        resources_dir = Path(sys.executable).resolve().parent.parent / "Resources"
        search_dirs.append(resources_dir / "djcu2" / "assets")
        search_dirs.append(resources_dir)
    search_dirs.append(Path(__file__).resolve().parent.parent / "assets")

    for base in search_dirs:
        for fname in filenames:
            candidate = base / fname
            if candidate.is_file():
                return candidate
    return None


class MainWindow(QMainWindow):
    """Dark-studio PySide6 main window for DJCU2-Win."""

    scan_finished = Signal(object)
    conversion_finished = Signal(object)
    update_check_finished = Signal(object)

    def __init__(
        self,
        backup_dir: Optional[str] = None,
        auto_detect: bool = True,
        auto_check_updates: Optional[bool] = None,
        update_settings_path: Optional[str] = None,
        update_http_get_json: Optional[Callable[[str, float], Any]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._backup_dir = backup_dir
        self._update_settings_path = update_settings_path
        self._update_http_get_json = update_http_get_json
        self._update_settings: UpdateSettings = load_update_settings(update_settings_path)
        self._update_worker: Optional[UpdateCheckWorker] = None
        self._retired_update_workers: list[UpdateCheckWorker] = []
        self._last_update_result: Optional[UpdateCheckResult] = None
        self._update_dialog: Optional[UpdateDialog] = None
        self._auto_update_timer: Optional[QTimer] = None

        self._library: Optional[Library] = None
        self._filtered_tracks: list[Track] = []
        self._playlist_track_counts: dict[str, int] = {}
        self._path_remaps: list[PathRemapRule] = []
        self._scan_worker: Optional[ScanWorker] = None
        self._convert_worker: Optional[ConvertWorker] = None
        self._waveform_worker: Optional[WaveformWorker] = None
        self._retired_waveform_workers: list[WaveformWorker] = []
        self._waveform_req_key: str = ""
        self._updating_tree = False

        self.last_report: Optional[ConversionReport] = None
        self.last_report_dialog: Optional[ConversionReportDialog] = None
        self.show_report_dialog_on_complete: bool = True
        self.target_cards: dict[FormatId, TargetCardWidget] = {}
        self._detected_sources: dict[FormatId, list[str]] = {}

        self.setWindowTitle("DJCU2-Win — DJ Conversion Utility 2")
        icon_path = _resolve_app_icon_path()
        if icon_path is not None:
            self.setWindowIcon(QIcon(str(icon_path)))
        self.resize(1280, 820)
        self.setMinimumSize(1060, 680)
        self.setAcceptDrops(True)

        self._build_ui(auto_detect=auto_detect)
        self._build_menu_bar()
        app_inst = QApplication.instance()
        if isinstance(app_inst, QApplication) and app_inst.styleSheet() == get_stylesheet():
            self.setStyleSheet(get_stylesheet())
            apply_dark_title_bar(self)
        else:
            apply_theme(widget=self)

        if auto_detect:
            self.refresh_detected_sources()
        self._update_summary()

        effective_auto_check = (
            auto_detect if auto_check_updates is None else bool(auto_check_updates)
        )
        if effective_auto_check and should_auto_check(self._update_settings):
            self._auto_update_timer = QTimer(self)
            self._auto_update_timer.setSingleShot(True)
            self._auto_update_timer.timeout.connect(lambda: self.check_for_updates(manual=False))
            self._auto_update_timer.start(1500)

    def showEvent(self, event: object) -> None:
        super().showEvent(event)  # type: ignore[arg-type]
        apply_dark_title_bar(self)

    def closeEvent(self, event: object) -> None:
        if self._auto_update_timer is not None:
            self._auto_update_timer.stop()
        if self._update_worker is not None and self._update_worker.isRunning():
            self._update_worker.requestInterruption()
            self._update_worker.wait(3000)
        for worker in list(self._retired_update_workers):
            if worker.isRunning():
                worker.requestInterruption()
                worker.wait(3000)
        self._retired_update_workers.clear()
        if self._update_dialog is not None:
            self._update_dialog.close()
        for worker in (self._scan_worker, self._convert_worker):
            if worker is not None and worker.isRunning():
                worker.wait(5000)
        if self._waveform_worker is not None and self._waveform_worker.isRunning():
            self._waveform_worker.requestInterruption()
            self._waveform_worker.wait(3000)
        for worker in list(self._retired_waveform_workers):
            if worker.isRunning():
                worker.requestInterruption()
                worker.wait(3000)
        self._retired_waveform_workers.clear()
        if hasattr(self, "dual_usb_panel") and self.dual_usb_panel is not None:
            self.dual_usb_panel.wait_for_worker(5000)
        if hasattr(self, "set_designer_panel") and self.set_designer_panel is not None:
            self.set_designer_panel.wait_for_export_worker(5000)
            self.set_designer_panel.shutdown_audio()
        if hasattr(self, "discovery_panel") and self.discovery_panel is not None:
            self.discovery_panel.wait_for_worker(5000)
            self.discovery_panel.shutdown_audio()
        if hasattr(self, "mashup_panel") and self.mashup_panel is not None:
            self.mashup_panel.shutdown_audio()
        super().closeEvent(event)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Drag and Drop
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if not urls:
            return
        local_path = urls[0].toLocalFile()
        if not local_path:
            return
        self.source_path_edit.setText(local_path)
        inferred = self._infer_format_from_path(local_path)
        if inferred is not None:
            self._set_source_format(inferred)
        self.log_status(f"Dropped source path: {local_path}")
        event.acceptProposedAction()

    @staticmethod
    def _infer_format_from_path(path: str) -> Optional[FormatId]:
        cleaned = path.rstrip("/\\")
        lower = cleaned.lower()
        p = Path(cleaned or path)
        if lower.endswith(".djaymedialibrary") or p.name.lower() == "medialibrary.db":
            return FormatId.DJAY_PRO
        if p.is_dir():
            if (p / "MediaLibrary.db").exists():
                return FormatId.DJAY_PRO
            if (
                (p / "PIONEER" / "rekordbox" / "export.pdb").exists()
                or (p / "PIONEER" / "rekordbox").exists()
                or (p / "rekordbox" / "export.pdb").exists()
                or (p / "export.pdb").exists()
                or p.name.lower() == "pioneer"
            ):
                return FormatId.REKORDBOX_USB
            if (p / "_Serato_").exists() or p.name.lower() == "_serato_":
                return FormatId.SERATO
            if (
                (p / "Engine Library" / "Database2").exists()
                or (p / "Engine Library" / "m.db").exists()
                or (p / "Database2").exists()
                or (p / "m.db").exists()
                or p.name.lower() == "engine library"
            ):
                return FormatId.ENGINE_DJ
            return None
        if p.name.lower() == "export.pdb" or lower.endswith(".pdb"):
            return FormatId.REKORDBOX_USB
        if lower.endswith(".nml"):
            return FormatId.TRAKTOR_NML
        if lower.endswith(".djcu"):
            return FormatId.DJCU_ARCHIVE
        if lower.endswith(".db"):
            return FormatId.ENGINE_DJ
        if lower.endswith(".xml"):
            try:
                head = Path(path).read_text(encoding="utf-8", errors="ignore")[:512]
                if "DJ_PLAYLISTS" in head:
                    return FormatId.REKORDBOX_XML
                if "<VirtualDJ_Database" in head:
                    return FormatId.VIRTUALDJ
                if "<plist" in head:
                    return FormatId.ITUNES_XML
            except OSError:
                pass
            return FormatId.REKORDBOX_XML
        return None

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self, auto_detect: bool = True) -> None:
        central = QWidget()
        central.setObjectName("CentralRoot")
        central.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCentralWidget(central)
        outer_layout = QVBoxLayout(central)
        outer_layout.setContentsMargins(8, 8, 8, 8)
        outer_layout.setSpacing(6)

        self.update_banner = UpdateBannerWidget(self)
        self.update_banner.view_details_requested.connect(
            lambda: self.open_update_dialog(auto_trigger_check=False)
        )
        self.update_banner.open_release_requested.connect(self._open_release_url)
        self.update_banner.skip_version_requested.connect(self._on_skip_update_version)
        outer_layout.addWidget(self.update_banner)

        self.mode_tabs = QTabWidget()
        self.mode_tabs.setDocumentMode(False)
        self.mode_tabs.setStyleSheet(
            f"""
            QTabWidget {{
                background-color: {COLORS["bg_root"]};
            }}
            QTabBar {{
                background-color: {COLORS["bg_root"]};
            }}
            QTabWidget::pane {{
                border: none;
                background-color: {COLORS["bg_root"]};
                padding-top: 4px;
            }}
            QTabBar::tab {{
                background-color: {COLORS["bg_panel"]};
                color: {COLORS["text_secondary"]};
                border: 1px solid {COLORS["border"]};
                border-bottom: none;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                padding: 7px 16px;
                margin-right: 4px;
                font-weight: 600;
            }}
            QTabBar::tab:selected {{
                background-color: {COLORS["bg_card"]};
                color: {COLORS["accent"]};
                border-color: {COLORS["accent"]};
            }}
            QTabBar::tab:hover:!selected {{
                background-color: {COLORS["bg_hover"]};
                color: {COLORS["text_primary"]};
            }}
            """
        )

        # Tab 0: Library Converter (existing full converter studio UI)
        converter_tab = QWidget()
        main_layout = QVBoxLayout(converter_tab)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(8)

        main_layout.addWidget(self._build_top_source_bar())

        # Body Splitter: Left (Playlists) | Center (Tracks + Inspector) | Right (Targets + Options)
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)

        self.main_splitter.addWidget(self._build_playlist_panel())
        self.main_splitter.addWidget(self._build_center_browser())
        self.main_splitter.addWidget(self._build_right_panel())
        self.main_splitter.setStretchFactor(0, 1)
        self.main_splitter.setStretchFactor(1, 3)
        self.main_splitter.setStretchFactor(2, 2)
        self.main_splitter.setSizes([225, 650, 385])

        main_layout.addWidget(self.main_splitter, 1)
        main_layout.addWidget(self._build_footer_bar())

        # Tab 1: Dual USB (Rekordbox + Engine)
        self.dual_usb_panel = DualUSBPanel(
            backup_dir=self._backup_dir,
            auto_detect=auto_detect,
            parent=self,
        )

        # Tab 2: Set Designer
        self.set_designer_panel = SetDesignerPanel(
            backup_dir=self._backup_dir,
            parent=self,
        )
        self.set_designer_panel.send_to_dual_usb_requested.connect(
            self._on_send_set_to_dual_usb
        )
        self.set_designer_panel.export_status_changed.connect(self.log_status)
        self.set_designer_panel.discover_similar_requested.connect(
            self.discover_similar_for_track
        )

        # Tab 3: Music Discovery
        self.discovery_panel = MusicDiscoveryPanel(parent=self)
        self.discovery_panel.add_track_to_set_requested.connect(
            self._on_add_discovered_track_to_set
        )
        self.discovery_panel.status_message.connect(self.log_status)

        # Tab 4: Mashup & Transitions
        self.mashup_panel = MashupTransitionPanel(parent=self)
        self.mashup_panel.send_pair_to_set_requested.connect(self._on_send_pair_to_set)
        self.mashup_panel.status_message.connect(self.log_status)

        self.mode_tabs.addTab(converter_tab, "Library Converter")
        self.mode_tabs.addTab(self.dual_usb_panel, "Dual USB (Rekordbox + Engine)")
        self.mode_tabs.addTab(self.set_designer_panel, "Set Designer")
        self.mode_tabs.addTab(self.discovery_panel, "Music Discovery")
        self.mode_tabs.addTab(self.mashup_panel, "Mashup && Transitions")

        corner_widget = QWidget()
        corner_layout = QHBoxLayout(corner_widget)
        corner_layout.setContentsMargins(0, 0, 2, 2)
        corner_layout.setSpacing(6)
        self.version_badge = make_badge(f"v{__version__}")
        corner_layout.addWidget(self.version_badge)
        self.check_updates_btn = QPushButton("Check Updates")
        self.check_updates_btn.setProperty("variant", "secondary")
        self.check_updates_btn.setStyleSheet("padding: 3px 10px;")
        self.check_updates_btn.setToolTip(
            "Check for DJCU2-Win updates and configure automatic update checking"
        )
        self.check_updates_btn.clicked.connect(
            lambda: self.open_update_dialog(auto_trigger_check=True)
        )
        corner_layout.addWidget(self.check_updates_btn)
        self.mode_tabs.setCornerWidget(corner_widget, Qt.Corner.TopRightCorner)

        outer_layout.addWidget(self.mode_tabs, 1)

    def _build_menu_bar(self) -> None:
        """Build cross-platform (Windows, Linux, native macOS) top menu bar with shortcuts."""
        menu_bar = self.menuBar()

        self.file_menu = menu_bar.addMenu("File")

        self.act_open_source = QAction("Open Source Library...", self)
        self.act_open_source.setShortcut(QKeySequence.StandardKey.Open)
        self.act_open_source.triggered.connect(self._on_browse_source)
        self.file_menu.addAction(self.act_open_source)

        self.act_load_demo = QAction("Load Demo Library", self)
        self.act_load_demo.setShortcut(QKeySequence("Ctrl+D"))
        self.act_load_demo.triggered.connect(self.load_demo_library)
        self.file_menu.addAction(self.act_load_demo)

        self.act_redetect = QAction("Re-Detect DJ Libraries", self)
        self.act_redetect.setShortcut(QKeySequence("Ctrl+R"))
        self.act_redetect.triggered.connect(self.refresh_detected_sources)
        self.file_menu.addAction(self.act_redetect)

        self.file_menu.addSeparator()

        self.act_quit = QAction("Quit", self)
        self.act_quit.setShortcut(QKeySequence.StandardKey.Quit)
        self.act_quit.setMenuRole(QAction.MenuRole.QuitRole)
        self.act_quit.triggered.connect(self.close)
        self.file_menu.addAction(self.act_quit)

        self.view_menu = menu_bar.addMenu("View")
        self.view_tab_actions: list[QAction] = []
        tab_labels = [
            "Library Converter",
            "Dual USB",
            "Set Designer",
            "Music Discovery",
            "Mashup && Transitions",
        ]
        for idx, label in enumerate(tab_labels):
            act = QAction(label, self)
            act.setShortcut(QKeySequence(f"Ctrl+{idx + 1}"))
            act.triggered.connect(lambda _checked=False, i=idx: self.mode_tabs.setCurrentIndex(i))
            self.view_menu.addAction(act)
            self.view_tab_actions.append(act)

        self.tools_menu = menu_bar.addMenu("Tools")

        self.act_path_remap = QAction("Path Remap Rules...", self)
        self.act_path_remap.triggered.connect(self._open_path_remap_dialog)
        self.tools_menu.addAction(self.act_path_remap)

        self.act_backup_manager = QAction("Backup Manager...", self)
        self.act_backup_manager.triggered.connect(self._open_backup_manager)
        self.tools_menu.addAction(self.act_backup_manager)

        self.tools_menu.addSeparator()

        self.act_check_updates = QAction("Check for Updates...", self)
        self.act_check_updates.setShortcut(QKeySequence("Ctrl+Shift+U"))
        self.act_check_updates.triggered.connect(
            lambda: self.open_update_dialog(auto_trigger_check=True)
        )
        self.tools_menu.addAction(self.act_check_updates)

    def _build_top_source_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("TopSourceBar")
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)

        # Row 1: App title + detected Windows ecosystems chips + Load Demo Library
        top_row = QHBoxLayout()
        top_row.setSpacing(8)

        title = QLabel("DJCU2-Win")
        title.setObjectName("TitleLabel")
        top_row.addWidget(title)

        sub = QLabel("Windows, Linux & macOS DJ Library Converter")
        sub.setObjectName("MutedLabel")
        top_row.addWidget(sub)

        top_row.addSpacing(8)
        self.detected_strip_layout = QHBoxLayout()
        self.detected_strip_layout.setSpacing(5)
        top_row.addLayout(self.detected_strip_layout)
        top_row.addStretch()

        self.detect_btn = QPushButton("Re-Detect")
        self.detect_btn.setToolTip("Scan default DJ library locations (read-only)")
        self.detect_btn.clicked.connect(self.refresh_detected_sources)
        top_row.addWidget(self.detect_btn)

        self.load_demo_btn = QPushButton("Load Demo Library")
        self.load_demo_btn.setProperty("variant", "secondary")
        self.load_demo_btn.clicked.connect(self.load_demo_library)
        top_row.addWidget(self.load_demo_btn)
        layout.addLayout(top_row)

        # Row 2: Format dropdown + Source Path + Browse + Scan
        src_row = QHBoxLayout()
        src_row.setSpacing(8)

        src_row.addWidget(QLabel("Source Format:"))
        self.source_format_combo = QComboBox()
        self.source_format_combo.setMinimumWidth(185)
        for fmt in FormatId:
            adapter = _safe_get_adapter(fmt)
            self.source_format_combo.addItem(adapter.display_name, fmt.value)
        src_row.addWidget(self.source_format_combo)

        src_row.addWidget(QLabel("Source Path:"))
        self.source_path_edit = QLineEdit()
        self.source_path_edit.setPlaceholderText(
            "Select, paste, or drag-and-drop a DJ library file or folder..."
        )
        src_row.addWidget(self.source_path_edit, 1)

        self.browse_source_btn = QPushButton("Browse...")
        self.browse_source_btn.clicked.connect(self._on_browse_source)
        src_row.addWidget(self.browse_source_btn)

        self.scan_btn = QPushButton("Scan Library")
        self.scan_btn.setProperty("variant", "primary")
        self.scan_btn.clicked.connect(self.start_scan)
        src_row.addWidget(self.scan_btn)

        layout.addLayout(src_row)
        return bar

    def _build_playlist_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("InspectorPanel")
        panel.setMinimumWidth(200)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr = QLabel("Playlists & Crates")
        hdr.setObjectName("SectionHeader")
        layout.addWidget(hdr)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(4)
        self.select_all_playlists_btn = QPushButton("All")
        self.select_all_playlists_btn.clicked.connect(self.select_all_playlists)
        self.select_none_playlists_btn = QPushButton("None")
        self.select_none_playlists_btn.clicked.connect(self.select_no_playlists)
        self.invert_playlists_btn = QPushButton("Invert")
        self.invert_playlists_btn.clicked.connect(self.invert_playlist_selection)
        btn_row.addWidget(self.select_all_playlists_btn)
        btn_row.addWidget(self.select_none_playlists_btn)
        btn_row.addWidget(self.invert_playlists_btn)
        layout.addLayout(btn_row)

        self.playlist_tree = QTreeWidget()
        self.playlist_tree.setHeaderLabels(["Playlist", "#"])
        self.playlist_tree.setIndentation(14)
        self.playlist_tree.header().setStretchLastSection(False)
        self.playlist_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.playlist_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.playlist_tree.setColumnWidth(1, 34)
        self.playlist_tree.itemChanged.connect(self._on_playlist_item_changed)
        self.playlist_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.playlist_tree.customContextMenuRequested.connect(self._on_playlist_context_menu)
        layout.addWidget(self.playlist_tree, 1)

        self.design_playlist_set_btn = QPushButton("Design Set from Playlist")
        self.design_playlist_set_btn.setProperty("variant", "secondary")
        self.design_playlist_set_btn.setToolTip(
            "Open the highlighted or checked playlist in the Set Designer tab and design around it"
        )
        self.design_playlist_set_btn.clicked.connect(
            lambda: self.design_set_from_selected_playlist(auto_design=True, mode="expand")
        )
        layout.addWidget(self.design_playlist_set_btn)

        return panel

    def _build_center_browser(self) -> QWidget:
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)

        # Top: Search + Track Table
        table_container = QFrame()
        table_container.setObjectName("InspectorPanel")
        t_layout = QVBoxLayout(table_container)
        t_layout.setContentsMargins(8, 8, 8, 8)
        t_layout.setSpacing(6)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.track_search_edit = QLineEdit()
        self.track_search_edit.setPlaceholderText("Filter tracks by title, artist, genre, key, or BPM...")
        self.track_search_edit.setClearButtonEnabled(True)
        self.track_search_edit.textChanged.connect(self._refresh_track_table)
        search_row.addWidget(self.track_search_edit, 1)

        self.track_count_label = QLabel("0 tracks")
        self.track_count_label.setObjectName("BadgeLabel")
        search_row.addWidget(self.track_count_label)

        self.discover_track_btn = QPushButton("Discover Similar")
        self.discover_track_btn.setProperty("variant", "secondary")
        self.discover_track_btn.setStyleSheet("padding: 4px 10px;")
        self.discover_track_btn.setToolTip("Open Music Discovery seeded with the selected track")
        self.discover_track_btn.clicked.connect(
            lambda: self._discover_similar_from_track_table(mode="similar_local")
        )
        search_row.addWidget(self.discover_track_btn)
        t_layout.addLayout(search_row)

        self.track_table = QTableWidget(0, 8)
        self.track_table.setHorizontalHeaderLabels([
            "Title",
            "Artist",
            "BPM",
            "Key",
            "Cues",
            "Beatgrid",
            "Rating",
            "Lists",
        ])
        hdr = self.track_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in (2, 3, 4, 5, 6, 7):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.track_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.track_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.track_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.track_table.setAlternatingRowColors(True)
        self.track_table.itemSelectionChanged.connect(self._on_track_selection_changed)
        self.track_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.track_table.customContextMenuRequested.connect(self._on_track_context_menu)
        t_layout.addWidget(self.track_table, 1)

        splitter.addWidget(table_container)

        # Bottom: Track Cue & Beatgrid Inspector
        inspector = QFrame()
        inspector.setObjectName("InspectorPanel")
        i_layout = QVBoxLayout(inspector)
        i_layout.setContentsMargins(10, 8, 10, 8)
        i_layout.setSpacing(6)

        insp_hdr = QHBoxLayout()
        title_lbl = QLabel("Cue & Grid Inspector")
        title_lbl.setObjectName("SectionHeader")
        insp_hdr.addWidget(title_lbl)

        self.inspector_track_label = QLabel("No track selected")
        self.inspector_track_label.setStyleSheet("font-weight: 600; color: #E2E8F0;")
        insp_hdr.addWidget(self.inspector_track_label, 1)

        self.inspector_meta_badge = make_badge("— BPM  •  —")
        insp_hdr.addWidget(self.inspector_meta_badge)

        self.inspector_grid_badge = make_badge("No Grid")
        insp_hdr.addWidget(self.inspector_grid_badge)

        self.inspector_waveform_mode_combo = QComboBox()
        self.inspector_waveform_mode_combo.setToolTip("Waveform color mode")
        self.inspector_waveform_mode_combo.addItem("RGB", "rgb")
        self.inspector_waveform_mode_combo.addItem("Blue", "blue")
        self.inspector_waveform_mode_combo.addItem("Neon", "neon")
        self.inspector_waveform_mode_combo.setFixedWidth(72)
        insp_hdr.addWidget(self.inspector_waveform_mode_combo)
        i_layout.addLayout(insp_hdr)

        self.cue_pad_strip = CuePadStrip(self)
        self.cue_timeline = CueTimelineWidget(self)
        self.cue_pad_strip.cue_clicked.connect(self.cue_timeline.set_selected_cue)
        self.inspector_waveform_mode_combo.currentIndexChanged.connect(
            lambda _idx: self.cue_timeline.set_color_mode(
                str(self.inspector_waveform_mode_combo.currentData() or "rgb")
            )
        )

        i_layout.addWidget(self.cue_pad_strip)
        i_layout.addWidget(self.cue_timeline)

        splitter.addWidget(inspector)
        splitter.setSizes([380, 210])
        return splitter

    def _build_right_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("OptionsPanel")
        panel.setMinimumWidth(365)
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(6, 8, 6, 8)
        outer.setSpacing(6)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(4, 2, 6, 4)
        layout.setSpacing(8)

        # Target Ecosystem Cards
        targets_hdr = QLabel(f"Target DJ Ecosystems ({len(FormatId)} Formats)")
        targets_hdr.setObjectName("SectionHeader")
        layout.addWidget(targets_hdr)

        for fmt in FormatId:
            adapter = _safe_get_adapter(fmt)
            card = TargetCardWidget(adapter, adapter.default_export_path(), self)
            card.toggled.connect(lambda _checked: self._update_summary())
            card.path_changed.connect(lambda _txt: self._update_summary())
            self.target_cards[fmt] = card
            layout.addWidget(card)

        # Conversion Options
        opts_box = QGroupBox("Conversion Options")
        opts_layout = QVBoxLayout(opts_box)
        opts_layout.setSpacing(6)

        self.incremental_merge_chk = QCheckBox("Incremental Merge (preserve existing targets)")
        self.incremental_merge_chk.setChecked(True)
        opts_layout.addWidget(self.incremental_merge_chk)

        toggles_grid = QGridLayout()
        toggles_grid.setSpacing(4)
        self.include_hot_cues_chk = QCheckBox("Hot Cues")
        self.include_hot_cues_chk.setChecked(True)
        self.include_memory_cues_chk = QCheckBox("Memory Cues")
        self.include_memory_cues_chk.setChecked(True)
        self.include_loops_chk = QCheckBox("Loops")
        self.include_loops_chk.setChecked(True)
        self.include_beatgrids_chk = QCheckBox("Beatgrids")
        self.include_beatgrids_chk.setChecked(True)
        self.include_colors_chk = QCheckBox("Colors")
        self.include_colors_chk.setChecked(True)
        self.include_ratings_chk = QCheckBox("Ratings / Plays")
        self.include_ratings_chk.setChecked(True)
        self.include_playlists_chk = QCheckBox("Playlists")
        self.include_playlists_chk.setChecked(True)

        toggles_grid.addWidget(self.include_hot_cues_chk, 0, 0)
        toggles_grid.addWidget(self.include_memory_cues_chk, 0, 1)
        toggles_grid.addWidget(self.include_loops_chk, 1, 0)
        toggles_grid.addWidget(self.include_beatgrids_chk, 1, 1)
        toggles_grid.addWidget(self.include_colors_chk, 2, 0)
        toggles_grid.addWidget(self.include_ratings_chk, 2, 1)
        toggles_grid.addWidget(self.include_playlists_chk, 3, 0)
        opts_layout.addLayout(toggles_grid)

        key_row = QHBoxLayout()
        key_row.addWidget(QLabel("Key Format:"))
        self.key_format_combo = QComboBox()
        self.key_format_combo.addItem("Camelot (8A)", "camelot")
        self.key_format_combo.addItem("Open Key (1m)", "open_key")
        self.key_format_combo.addItem("Musical (Am)", "musical")
        key_row.addWidget(self.key_format_combo, 1)
        opts_layout.addLayout(key_row)

        self.enrich_mik_chk = QCheckBox("Enrich with Mixed In Key tags")
        self.enrich_mik_chk.setChecked(False)
        opts_layout.addWidget(self.enrich_mik_chk)

        offset_row = QHBoxLayout()
        offset_row.addWidget(QLabel("MP3 Cue Offset:"))
        self.cue_offset_spin = QDoubleSpinBox()
        self.cue_offset_spin.setRange(-250.0, 250.0)
        self.cue_offset_spin.setSingleStep(1.0)
        self.cue_offset_spin.setDecimals(1)
        self.cue_offset_spin.setSuffix(" ms")
        self.cue_offset_spin.setValue(0.0)
        offset_row.addWidget(self.cue_offset_spin, 1)
        opts_layout.addLayout(offset_row)

        norm_row = QHBoxLayout()
        norm_row.addWidget(QLabel("Normalize:"))
        self.norm_mode_combo = QComboBox()
        self.norm_mode_combo.addItem("Off", NormalizationMode.OFF.value)
        self.norm_mode_combo.addItem("Metadata Only (Non-Destructive)", NormalizationMode.METADATA.value)
        self.norm_mode_combo.addItem("Audio Copies (Two-Pass LUFS)", NormalizationMode.AUDIO.value)
        self.norm_mode_combo.addItem("Both (Metadata + Audio)", NormalizationMode.BOTH.value)
        self.norm_mode_combo.currentIndexChanged.connect(self._on_norm_mode_changed)
        norm_row.addWidget(self.norm_mode_combo, 1)
        opts_layout.addLayout(norm_row)

        lufs_row = QHBoxLayout()
        lufs_row.addWidget(QLabel("Target LUFS:"))
        self.target_lufs_spin = QDoubleSpinBox()
        self.target_lufs_spin.setRange(-24.0, -5.0)
        self.target_lufs_spin.setSingleStep(0.5)
        self.target_lufs_spin.setDecimals(1)
        self.target_lufs_spin.setSuffix(" LUFS")
        self.target_lufs_spin.setValue(-9.0)
        lufs_row.addWidget(self.target_lufs_spin, 1)
        lufs_row.addWidget(QLabel("Peak:"))
        self.true_peak_spin = QDoubleSpinBox()
        self.true_peak_spin.setRange(-6.0, 0.0)
        self.true_peak_spin.setSingleStep(0.1)
        self.true_peak_spin.setDecimals(1)
        self.true_peak_spin.setSuffix(" dBTP")
        self.true_peak_spin.setValue(-1.0)
        lufs_row.addWidget(self.true_peak_spin, 1)
        opts_layout.addLayout(lufs_row)

        self.write_replaygain_chk = QCheckBox("Write ReplayGain tags (non-destructive copies)")
        self.write_replaygain_chk.setChecked(False)
        opts_layout.addWidget(self.write_replaygain_chk)

        norm_dir_row = QHBoxLayout()
        self.norm_audio_dir_edit = QLineEdit()
        self.norm_audio_dir_edit.setPlaceholderText("Normalized audio folder (optional; keeps originals safe)")
        self.norm_audio_dir_btn = QPushButton("Browse...")
        self.norm_audio_dir_btn.clicked.connect(self._browse_norm_audio_dir)
        norm_dir_row.addWidget(self.norm_audio_dir_edit, 1)
        norm_dir_row.addWidget(self.norm_audio_dir_btn)
        opts_layout.addLayout(norm_dir_row)
        self._on_norm_mode_changed()

        remap_row = QHBoxLayout()
        self.path_remap_btn = QPushButton("Path Remap Rules (0)...")
        self.path_remap_btn.clicked.connect(self._open_path_remap_dialog)
        remap_row.addWidget(self.path_remap_btn)
        opts_layout.addLayout(remap_row)

        backup_row = QHBoxLayout()
        self.auto_backup_chk = QCheckBox("Auto-Backup")
        self.auto_backup_chk.setChecked(True)
        self.backup_manager_btn = QPushButton("Backup Manager...")
        self.backup_manager_btn.clicked.connect(self._open_backup_manager)
        backup_row.addWidget(self.auto_backup_chk)
        backup_row.addWidget(self.backup_manager_btn)
        opts_layout.addLayout(backup_row)

        layout.addWidget(opts_box)
        layout.addStretch()

        scroll.setWidget(inner)
        outer.addWidget(scroll)
        return panel

    def _build_footer_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("FooterBar")
        layout = QVBoxLayout(bar)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)

        self.selection_summary_label = QLabel("No library loaded")
        self.selection_summary_label.setStyleSheet("font-weight: 600; color: #CBD5E1;")
        top_row.addWidget(self.selection_summary_label, 1)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(210)
        top_row.addWidget(self.progress_bar)

        self.dry_run_btn = QPushButton("Dry-Run Preview")
        self.dry_run_btn.setProperty("variant", "secondary")
        self.dry_run_btn.clicked.connect(lambda: self.start_conversion(dry_run=True))
        top_row.addWidget(self.dry_run_btn)

        self.convert_btn = QPushButton("Convert Selected Targets")
        self.convert_btn.setProperty("variant", "primary")
        self.convert_btn.clicked.connect(lambda: self.start_conversion(dry_run=False))
        top_row.addWidget(self.convert_btn)

        layout.addLayout(top_row)

        self.status_log = QPlainTextEdit()
        self.status_log.setReadOnly(True)
        self.status_log.setMaximumHeight(64)
        self.status_log.setPlaceholderText("Status log...")
        layout.addWidget(self.status_log)

        return bar

    # ------------------------------------------------------------------
    # Source Detection, Loading, and Scanning
    # ------------------------------------------------------------------
    def log_status(self, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.status_log.appendPlainText(f"[{stamp}] {message}")

    def refresh_detected_sources(self) -> None:
        while self.detected_strip_layout.count():
            item = self.detected_strip_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        try:
            self._detected_sources = detect_all_sources()
        except Exception:
            self._detected_sources = {}

        found_any = False
        for fmt, paths in self._detected_sources.items():
            if not paths:
                continue
            found_any = True
            adapter = _safe_get_adapter(fmt)
            chip = QPushButton(f"{adapter.display_name} ({len(paths)})")
            chip.setProperty("variant", "chip")
            chip.setProperty("detected", "true")
            chip.setToolTip(f"Click to select detected {adapter.display_name}:\n{paths[0]}")
            chip.clicked.connect(
                lambda _checked=False, f=fmt, p=paths[0]: self._select_detected_source(f, p)
            )
            self.detected_strip_layout.addWidget(chip)

        if not found_any:
            lbl = make_badge("No local DJ libraries auto-detected")
            self.detected_strip_layout.addWidget(lbl)

    def _current_source_format(self) -> FormatId:
        raw = self.source_format_combo.currentData()
        if isinstance(raw, FormatId):
            return raw
        return FormatId(str(raw))

    def _set_source_format(self, fmt: FormatId) -> None:
        idx = self.source_format_combo.findData(fmt.value)
        if idx >= 0:
            self.source_format_combo.setCurrentIndex(idx)

    def _select_detected_source(self, fmt: FormatId, path: str) -> None:
        self._set_source_format(fmt)
        self.source_path_edit.setText(path)
        self.log_status(f"Selected detected {fmt.value}: {path}")

    def _on_browse_source(self) -> None:
        fmt = self._current_source_format()
        adapter = _safe_get_adapter(fmt)
        start_dir = str(Path.home())
        if adapter.capabilities.is_directory_target:
            chosen = QFileDialog.getExistingDirectory(
                self, f"Select {adapter.display_name} Source Directory", start_dir
            )
        else:
            ext = adapter.capabilities.default_extension or ""
            flt = f"{adapter.display_name} (*{ext});;All Files (*.*)" if ext else "All Files (*.*)"
            chosen, _ = QFileDialog.getOpenFileName(
                self, f"Select {adapter.display_name} Source File", start_dir, flt
            )
        if chosen:
            self.source_path_edit.setText(chosen)

    def load_demo_library(self) -> Library:
        """Load the built-in 12-track demo library into the source browser."""
        lib = create_demo_library()
        self.set_library(lib)
        self._set_source_format(lib.source_format)
        self.source_path_edit.setText(lib.source_path)
        self.log_status(
            f"Loaded built-in Demo Library ({len(lib.tracks)} tracks, "
            f"{sum(1 for _ in lib.root_playlist.iter_playlists())} playlists)."
        )
        return lib

    def start_scan(self) -> None:
        """Scan the selected source path asynchronously via ScanWorker."""
        fmt = self._current_source_format()
        path = self.source_path_edit.text().strip()
        if not path:
            QMessageBox.warning(self, "Source Required", "Specify a source path or load the Demo Library.")
            return
        if self._scan_worker is not None and self._scan_worker.isRunning():
            return

        self.scan_btn.setEnabled(False)
        self.progress_bar.setRange(0, 0)
        self.log_status(f"Scanning {fmt.value}: {path}")

        worker = ScanWorker(fmt, path, self)
        worker.progress_message.connect(self.log_status)
        worker.finished_library.connect(self._on_scan_finished)
        worker.failed.connect(self._on_scan_failed)
        self._scan_worker = worker
        worker.start()

    def _on_scan_finished(self, library: Library) -> None:
        self.scan_btn.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.set_library(library)
        self.log_status(f"Scan complete: {len(library.tracks)} tracks loaded.")
        self.scan_finished.emit(library)

    def _on_scan_failed(self, error_msg: str) -> None:
        self.scan_btn.setEnabled(True)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.log_status(f"Scan failed: {error_msg}")
        QMessageBox.critical(self, "Scan Failed", error_msg)

    # ------------------------------------------------------------------
    # Library Display, Playlist Filtering & Track Inspector
    # ------------------------------------------------------------------
    def set_library(self, library: Library) -> None:
        """Bind a canonical Library to the Playlist Tree, Track Table, and Inspector."""
        self._library = library
        self._playlist_track_counts = self._compute_track_playlist_counts(library)
        self._populate_playlist_tree(library)
        self._refresh_track_table()
        if self.track_table.rowCount() > 0:
            self.track_table.selectRow(0)
        else:
            self._update_inspector(None)
        self._update_summary()
        self._sync_usb_panel_library()
        if hasattr(self, "set_designer_panel") and self.set_designer_panel is not None:
            self.set_designer_panel.set_library(self._library)
        if hasattr(self, "discovery_panel") and self.discovery_panel is not None:
            self.discovery_panel.set_library(self._library)
        if hasattr(self, "mashup_panel") and self.mashup_panel is not None:
            self.mashup_panel.set_library(self._library)

    def _on_send_set_to_dual_usb(self, set_library: Library) -> None:
        if not hasattr(self, "dual_usb_panel") or self.dual_usb_panel is None:
            return
        total_pl = sum(1 for _ in set_library.root_playlist.iter_playlists())
        selected_pl = [p for p, _ in set_library.root_playlist.iter_playlists()]
        self.dual_usb_panel.set_source_library(
            set_library,
            selected_playlists=selected_pl,
            total_playlists=total_pl,
        )
        self.mode_tabs.setCurrentWidget(self.dual_usb_panel)
        self.log_status(
            f"Loaded designed set ({len(set_library.tracks)} track(s)) into Dual USB tab."
        )

    def _sync_usb_panel_library(self) -> None:
        if not hasattr(self, "dual_usb_panel") or self.dual_usb_panel is None:
            return
        total_pl = (
            sum(1 for _ in self._library.root_playlist.iter_playlists())
            if self._library is not None
            else 0
        )
        self.dual_usb_panel.set_source_library(
            self._library,
            selected_playlists=self.get_selected_playlist_paths(),
            total_playlists=total_pl,
        )

    def _sync_usb_panel_playlists(self) -> None:
        if not hasattr(self, "dual_usb_panel") or self.dual_usb_panel is None:
            return
        total_pl = (
            sum(1 for _ in self._library.root_playlist.iter_playlists())
            if self._library is not None
            else 0
        )
        self.dual_usb_panel.set_selected_playlists(
            self.get_selected_playlist_paths(),
            total_playlists=total_pl,
        )

    @staticmethod
    def _compute_track_playlist_counts(library: Library) -> dict[str, int]:
        counts: dict[str, int] = {}
        for _path, node in library.root_playlist.iter_playlists():
            for tid in node.track_ids:
                counts[tid] = counts.get(tid, 0) + 1
        return counts

    def _populate_playlist_tree(self, library: Library) -> None:
        self._updating_tree = True
        self.playlist_tree.clear()

        def _add_node(node: PlaylistNode, parent_item: Optional[QTreeWidgetItem], prefix: str) -> None:
            cur_path = f"{prefix}/{node.name}" if prefix else node.name
            count_str = "" if node.is_folder else str(len(node.track_ids))
            item = QTreeWidgetItem([node.name, count_str])
            item.setData(0, Qt.ItemDataRole.UserRole, cur_path)
            item.setData(0, Qt.ItemDataRole.UserRole + 1, node.is_folder)
            if not node.is_folder:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(0, Qt.CheckState.Checked)
            else:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate)
                item.setCheckState(0, Qt.CheckState.Checked)

            if parent_item is None:
                self.playlist_tree.addTopLevelItem(item)
            else:
                parent_item.addChild(item)

            for child in node.children:
                _add_node(child, item, cur_path)

        for child in library.root_playlist.children:
            _add_node(child, None, "")

        self.playlist_tree.expandAll()
        self._updating_tree = False

    def _iter_playlist_items(self) -> list[QTreeWidgetItem]:
        items: list[QTreeWidgetItem] = []

        def _walk(item: QTreeWidgetItem) -> None:
            items.append(item)
            for i in range(item.childCount()):
                _walk(item.child(i))

        for i in range(self.playlist_tree.topLevelItemCount()):
            _walk(self.playlist_tree.topLevelItem(i))
        return items

    def select_all_playlists(self) -> None:
        self._set_all_playlists_check_state(Qt.CheckState.Checked)

    def select_no_playlists(self) -> None:
        self._set_all_playlists_check_state(Qt.CheckState.Unchecked)

    def invert_playlist_selection(self) -> None:
        self._updating_tree = True
        for item in self._iter_playlist_items():
            is_folder = bool(item.data(0, Qt.ItemDataRole.UserRole + 1))
            if not is_folder:
                new_state = (
                    Qt.CheckState.Unchecked
                    if item.checkState(0) == Qt.CheckState.Checked
                    else Qt.CheckState.Checked
                )
                item.setCheckState(0, new_state)
        self._updating_tree = False
        self._refresh_track_table()
        self._update_summary()
        self._sync_usb_panel_playlists()

    def _set_all_playlists_check_state(self, state: Qt.CheckState) -> None:
        self._updating_tree = True
        for item in self._iter_playlist_items():
            is_folder = bool(item.data(0, Qt.ItemDataRole.UserRole + 1))
            if not is_folder:
                item.setCheckState(0, state)
        self._updating_tree = False
        self._refresh_track_table()
        self._update_summary()
        self._sync_usb_panel_playlists()

    def _on_playlist_item_changed(self, _item: QTreeWidgetItem, _column: int) -> None:
        if self._updating_tree:
            return
        self._refresh_track_table()
        self._update_summary()
        self._sync_usb_panel_playlists()

    def _target_playlist_path_for_set_designer(self) -> Optional[str]:
        cur = self.playlist_tree.currentItem()
        if cur is not None:
            is_folder = bool(cur.data(0, Qt.ItemDataRole.UserRole + 1))
            path = cur.data(0, Qt.ItemDataRole.UserRole)
            if not is_folder and path:
                return str(path)
        checked = self.get_selected_playlist_paths()
        if checked:
            return checked[0]
        if self._library is not None:
            all_pls = [p for p, _ in self._library.root_playlist.iter_playlists()]
            if all_pls:
                return all_pls[0]
        return None

    def _on_playlist_context_menu(self, pos) -> None:
        item = self.playlist_tree.itemAt(pos)
        if item is None:
            return
        is_folder = bool(item.data(0, Qt.ItemDataRole.UserRole + 1))
        path = item.data(0, Qt.ItemDataRole.UserRole)
        if is_folder or not path:
            return
        self.playlist_tree.setCurrentItem(item)

        menu = QMenu(self)
        act_expand = QAction("Design Set Around Playlist (Expand && Bridge)", self)
        act_expand.triggered.connect(
            lambda: self.design_set_from_selected_playlist(auto_design=True, mode="expand")
        )
        act_reorder = QAction("Optimize Playlist Order Only", self)
        act_reorder.triggered.connect(
            lambda: self.design_set_from_selected_playlist(auto_design=True, mode="reorder_only")
        )
        act_asis = QAction("Load Playlist As-Is in Set Designer", self)
        act_asis.triggered.connect(
            lambda: self.design_set_from_selected_playlist(auto_design=False)
        )
        menu.addAction(act_expand)
        menu.addAction(act_reorder)
        menu.addAction(act_asis)
        menu.exec(self.playlist_tree.viewport().mapToGlobal(pos))

    def design_set_from_selected_playlist(
        self,
        *,
        auto_design: bool = True,
        mode: str = "expand",
    ) -> Optional[str]:
        """Load the highlighted/checked playlist into the Set Designer tab and switch to it."""
        if self._library is None:
            QMessageBox.information(
                self, "No Library Loaded", "Load the Demo Library or scan a library first."
            )
            return None
        pl_path = self._target_playlist_path_for_set_designer()
        if not pl_path:
            QMessageBox.information(
                self, "No Playlist Available", "Select a non-folder playlist first."
            )
            return None
        self.set_designer_panel.open_playlist_in_designer(
            pl_path,
            auto_design=auto_design,
            mode=mode,
        )
        self.mode_tabs.setCurrentWidget(self.set_designer_panel)
        self.log_status(f"Opened playlist '{pl_path}' in Set Designer ({mode}).")
        return pl_path

    def _selected_browser_track(self) -> Optional[Track]:
        rows = self.track_table.selectionModel().selectedRows()
        if not rows:
            return self._filtered_tracks[0] if self._filtered_tracks else None
        r = rows[0].row()
        if 0 <= r < len(self._filtered_tracks):
            return self._filtered_tracks[r]
        return None

    def _discover_similar_from_track_table(self, *, mode: str = "similar_local") -> None:
        tr = self._selected_browser_track()
        if tr is None:
            QMessageBox.information(self, "Select a Track", "Load a library and select a track first.")
            return
        self.discover_similar_for_track(tr, mode=mode)

    def _on_track_context_menu(self, pos) -> None:
        item = self.track_table.itemAt(pos)
        if item is not None:
            self.track_table.selectRow(item.row())
        tr = self._selected_browser_track()
        if tr is None:
            return
        menu = QMenu(self)
        act_local = QAction("Discover Similar (In Library)", self)
        act_local.triggered.connect(lambda: self.discover_similar_for_track(tr, mode="similar_local"))
        act_online = QAction("Discover Similar Online (New Tracks)", self)
        act_online.triggered.connect(lambda: self.discover_similar_for_track(tr, mode="online"))
        menu.addAction(act_local)
        menu.addAction(act_online)
        menu.addSeparator()
        act_mashup = QAction("Find Mashups for Track", self)
        act_mashup.triggered.connect(lambda: self.find_mashups_for_track(tr, mode="mashup"))
        act_trans = QAction("Find Transitions for Track", self)
        act_trans.triggered.connect(lambda: self.find_mashups_for_track(tr, mode="transition"))
        menu.addAction(act_mashup)
        menu.addAction(act_trans)
        menu.exec(self.track_table.viewport().mapToGlobal(pos))

    def discover_similar_for_track(self, track: Track, *, mode: str = "similar_local") -> None:
        """Open the Music Discovery tab seeded with ``track``."""
        if not hasattr(self, "discovery_panel") or self.discovery_panel is None:
            return
        self.mode_tabs.setCurrentWidget(self.discovery_panel)
        self.discovery_panel.discover_from_seed(track, mode=mode)
        self.log_status(f"Discovering tracks similar to '{track.title}' ({mode}).")

    def find_mashups_for_track(self, track: Track, *, mode: str = "mashup") -> None:
        """Open the Mashup & Transitions tab seeded with ``track`` in mashup or transition mode."""
        if not hasattr(self, "mashup_panel") or self.mashup_panel is None:
            return
        self.mode_tabs.setCurrentWidget(self.mashup_panel)
        self.mashup_panel.find_for_seed(track, mode=mode)
        verb = "mashups" if mode == "mashup" else "transitions"
        self.log_status(f"Finding {verb} for '{track.title}'.")

    def _on_send_pair_to_set(
        self,
        track_a: Track,
        track_b: Track,
        meta: Optional[dict[str, Any]] = None,
    ) -> None:
        if not hasattr(self, "set_designer_panel") or self.set_designer_panel is None:
            return
        self.set_designer_panel.append_transition_pair(track_a, track_b, meta)
        self.mode_tabs.setCurrentWidget(self.set_designer_panel)
        self.log_status(
            f"Sent matched pair '{track_a.title}' + '{track_b.title}' to Set Designer."
        )

    def _on_add_discovered_track_to_set(self, track: Track) -> None:
        self.set_designer_panel.append_track_to_set(track)
        self.log_status(f"Added discovered track '{track.title}' to Set Designer.")

    def get_selected_playlist_paths(self) -> list[str]:
        """Return slash-paths of all checked leaf playlists."""
        selected: list[str] = []
        for item in self._iter_playlist_items():
            is_folder = bool(item.data(0, Qt.ItemDataRole.UserRole + 1))
            if not is_folder and item.checkState(0) == Qt.CheckState.Checked:
                path = item.data(0, Qt.ItemDataRole.UserRole)
                if path:
                    selected.append(str(path))
        return selected

    def _visible_library(self) -> Optional[Library]:
        if self._library is None:
            return None
        all_playlists = [p for p, _ in self._library.root_playlist.iter_playlists()]
        if not all_playlists:
            return self._library
        selected = set(self.get_selected_playlist_paths())
        if len(selected) == len(all_playlists):
            return self._library
        return self._library.filter_by_playlists(selected)

    def _refresh_track_table(self) -> None:
        self.track_table.setRowCount(0)
        self._filtered_tracks = []
        vis_lib = self._visible_library()
        if vis_lib is None:
            self.track_count_label.setText("0 tracks")
            self._update_inspector(None)
            return

        query = self.track_search_edit.text().strip().lower()
        for track in vis_lib.tracks.values():
            if query:
                haystack = " ".join([
                    track.title,
                    track.artist,
                    track.album,
                    track.genre,
                    track.musical_key,
                    f"{track.bpm:.1f}" if track.bpm else "",
                ]).lower()
                if query not in haystack:
                    continue
            self._filtered_tracks.append(track)

        for track in self._filtered_tracks:
            row = self.track_table.rowCount()
            self.track_table.insertRow(row)

            hot_n = sum(1 for c in track.cues if c.cue_type == CueType.HOT_CUE)
            mem_n = sum(1 for c in track.cues if c.cue_type == CueType.MEMORY_CUE)
            loop_n = sum(1 for c in track.cues if c.cue_type == CueType.LOOP or c.is_loop)
            cue_summary = f"{hot_n}H · {mem_n}M · {loop_n}L"

            if not track.beatgrid.markers:
                grid_text = "None"
                grid_color = QColor(COLORS["text_muted"])
            elif track.beatgrid.is_dynamic:
                grid_text = f"Dynamic ({len(track.beatgrid.markers)})"
                grid_color = QColor(COLORS["dynamic_grid"])
            else:
                grid_text = "Static"
                grid_color = QColor(COLORS["static_grid"])

            rating_text = ("★" * max(0, min(5, track.rating))) if track.rating > 0 else "—"
            pl_count = self._playlist_track_counts.get(track.track_id, 0)

            title_item = QTableWidgetItem(track.title or Path(track.file_path).stem)
            title_item.setData(Qt.ItemDataRole.UserRole, track.track_id)
            self.track_table.setItem(row, 0, title_item)
            self.track_table.setItem(row, 1, QTableWidgetItem(track.artist))
            self.track_table.setItem(
                row, 2, QTableWidgetItem(f"{track.bpm:.1f}" if track.bpm else "—")
            )
            self.track_table.setItem(row, 3, QTableWidgetItem(track.musical_key or "—"))
            self.track_table.setItem(row, 4, QTableWidgetItem(cue_summary))

            grid_item = QTableWidgetItem(grid_text)
            grid_item.setForeground(grid_color)
            self.track_table.setItem(row, 5, grid_item)

            rating_item = QTableWidgetItem(rating_text)
            if track.rating > 0:
                rating_item.setForeground(QColor(COLORS["warning"]))
            self.track_table.setItem(row, 6, rating_item)
            self.track_table.setItem(row, 7, QTableWidgetItem(str(pl_count)))

        self.track_count_label.setText(
            f"{len(self._filtered_tracks)} / {len(self._library.tracks)} tracks"
        )
        if self._filtered_tracks:
            self.track_table.selectRow(0)
        else:
            self._update_inspector(None)

    def _on_track_selection_changed(self) -> None:
        rows = self.track_table.selectionModel().selectedRows()
        if not rows:
            self._update_inspector(None)
            return
        row = rows[0].row()
        if 0 <= row < len(self._filtered_tracks):
            self._update_inspector(self._filtered_tracks[row])

    def _update_inspector(self, track: Optional[Track]) -> None:
        self.cue_pad_strip.set_track(track)
        self.cue_timeline.set_track(track)
        if track is None:
            self.inspector_track_label.setText("No track selected")
            self.inspector_track_label.setToolTip("")
            self.inspector_meta_badge.setText("— BPM  •  —")
            self.inspector_grid_badge.setText("No Grid")
            self.inspector_grid_badge.setProperty("tone", "")
        else:
            bpm_txt = f"{track.bpm:.1f} BPM" if track.bpm else "No BPM"
            key_txt = track.musical_key or "No Key"
            full_title = f"{track.artist} — {track.title}" if track.artist else track.title
            display_title = full_title if len(full_title) <= 32 else full_title[:31] + "…"
            self.inspector_track_label.setText(display_title)
            self.inspector_track_label.setToolTip(full_title)
            self.inspector_meta_badge.setText(f"{bpm_txt}  •  {key_txt}")
            if track.beatgrid.is_dynamic:
                self.inspector_grid_badge.setText(f"Dynamic Grid ({len(track.beatgrid.markers)} anchors)")
                self.inspector_grid_badge.setProperty("tone", "dynamic")
            elif track.beatgrid.markers:
                self.inspector_grid_badge.setText("Static Grid")
                self.inspector_grid_badge.setProperty("tone", "accent")
            else:
                self.inspector_grid_badge.setText("No Grid")
                self.inspector_grid_badge.setProperty("tone", "")
        self.inspector_grid_badge.style().unpolish(self.inspector_grid_badge)
        self.inspector_grid_badge.style().polish(self.inspector_grid_badge)
        self._request_inspector_waveform(track)

    def _retire_inspector_waveform_worker(self) -> None:
        if self._waveform_worker is None:
            return
        w = self._waveform_worker
        self._waveform_worker = None
        if w.isRunning():
            w.requestInterruption()
            self._retired_waveform_workers.append(w)
            w.finished.connect(lambda wk=w: self._cleanup_retired_waveform_worker(wk))
        else:
            w.deleteLater()

    def _cleanup_retired_waveform_worker(self, worker: WaveformWorker) -> None:
        if worker in self._retired_waveform_workers:
            self._retired_waveform_workers.remove(worker)
        worker.deleteLater()

    def _request_inspector_waveform(self, track: Optional[Track]) -> None:
        self._retire_inspector_waveform_worker()
        if track is None:
            self._waveform_req_key = ""
            return

        req_key = f"{track.track_id}|{track.file_path}"
        self._waveform_req_key = req_key

        stored = extract_waveform_from_track_extra(track)
        if stored is not None:
            self.cue_timeline.set_waveform(stored)
            return

        raw_path = (track.file_path or "").strip()
        if not raw_path or raw_path.lower().startswith(("http://", "https://")):
            return

        cached = get_cached_waveform(raw_path)
        if cached is not None:
            self.cue_timeline.set_waveform(cached)
            return

        try:
            exists = Path(raw_path).is_file()
        except OSError:
            exists = False
        if not exists:
            return

        self.cue_timeline.set_waveform_loading(True)
        worker = WaveformWorker(track, req_key, parent=self)
        worker.waveform_ready.connect(self._on_inspector_waveform_ready)
        worker.failed.connect(self._on_inspector_waveform_failed)
        self._waveform_worker = worker
        worker.start()

    def _on_inspector_waveform_ready(self, req_key: str, wf: object) -> None:
        if req_key != self._waveform_req_key:
            return
        self.cue_timeline.set_waveform(wf)  # type: ignore[arg-type]

    def _on_inspector_waveform_failed(self, req_key: str, _err: str) -> None:
        if req_key != self._waveform_req_key:
            return
        self.cue_timeline.set_waveform_loading(False)

    # ------------------------------------------------------------------
    # Options & Dialogs
    # ------------------------------------------------------------------
    def _open_path_remap_dialog(self) -> None:
        dlg = PathRemapDialog(self._path_remaps, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._path_remaps = dlg.get_rules()
            self.path_remap_btn.setText(f"Path Remap Rules ({len(self._path_remaps)})...")

    def _open_backup_manager(self) -> BackupManagerDialog:
        mgr = BackupManager(self._backup_dir)
        dlg = BackupManagerDialog(mgr, self)
        dlg.exec()
        return dlg

    def get_selected_targets(self) -> list[tuple[FormatId, str]]:
        """Return (FormatId, output_path) pairs for all checked target cards."""
        targets: list[tuple[FormatId, str]] = []
        for fmt, card in self.target_cards.items():
            if card.is_selected():
                path = card.target_path()
                if path:
                    targets.append((fmt, path))
        return targets

    def build_conversion_options(self, dry_run: bool = False) -> ConversionOptions:
        """Assemble ConversionOptions from current UI controls."""
        selected_playlists: Optional[list[str]] = None
        if self._library is not None:
            all_pl = [p for p, _ in self._library.root_playlist.iter_playlists()]
            if all_pl:
                checked = self.get_selected_playlist_paths()
                if len(checked) < len(all_pl):
                    selected_playlists = checked

        return ConversionOptions(
            selected_playlists=selected_playlists,
            incremental_merge=self.incremental_merge_chk.isChecked(),
            include_hot_cues=self.include_hot_cues_chk.isChecked(),
            include_memory_cues=self.include_memory_cues_chk.isChecked(),
            include_loops=self.include_loops_chk.isChecked(),
            include_beatgrids=self.include_beatgrids_chk.isChecked(),
            include_colors=self.include_colors_chk.isChecked(),
            include_ratings_plays=self.include_ratings_chk.isChecked(),
            include_playlists=self.include_playlists_chk.isChecked(),
            key_format=str(self.key_format_combo.currentData() or "camelot"),
            enrich_mixed_in_key=self.enrich_mik_chk.isChecked(),
            cue_offset_ms=float(self.cue_offset_spin.value()),
            path_remaps=list(self._path_remaps),
            create_backup=self.auto_backup_chk.isChecked(),
            backup_dir=self._backup_dir,
            dry_run=dry_run,
            normalization_mode=NormalizationMode(
                str(self.norm_mode_combo.currentData() or NormalizationMode.OFF.value)
            ),
            target_lufs=float(self.target_lufs_spin.value()),
            true_peak_dbtp=float(self.true_peak_spin.value()),
            write_replaygain_tags=self.write_replaygain_chk.isChecked(),
            normalized_audio_dir=self.norm_audio_dir_edit.text().strip() or None,
        )

    def _on_norm_mode_changed(self) -> None:
        mode = NormalizationMode(
            str(self.norm_mode_combo.currentData() or NormalizationMode.OFF.value)
        )
        active = mode != NormalizationMode.OFF
        audio_active = mode in (NormalizationMode.AUDIO, NormalizationMode.BOTH)
        self.target_lufs_spin.setEnabled(active)
        self.true_peak_spin.setEnabled(active)
        self.write_replaygain_chk.setEnabled(active)
        self.norm_audio_dir_edit.setEnabled(audio_active)
        self.norm_audio_dir_btn.setEnabled(audio_active)

    def _browse_norm_audio_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Output Folder for Normalized Audio Copies"
        )
        if chosen:
            self.norm_audio_dir_edit.setText(chosen)

    def _update_summary(self) -> None:
        targets = self.get_selected_targets()
        if self._library is None:
            self.selection_summary_label.setText(
                f"No library loaded  •  {len(targets)} target(s) selected"
            )
            return
        vis = self._visible_library()
        track_n = len(vis.tracks) if vis else 0
        pl_n = len(self.get_selected_playlist_paths())
        self.selection_summary_label.setText(
            f"{track_n} track(s)  •  {pl_n} playlist(s)  •  {len(targets)} target(s) selected"
        )

    # ------------------------------------------------------------------
    # Conversion Execution
    # ------------------------------------------------------------------
    def start_conversion(self, dry_run: bool = False) -> Optional[ConvertWorker]:
        """Run multi-target conversion (or dry-run preview) in ConvertWorker."""
        targets = self.get_selected_targets()
        if not targets:
            QMessageBox.warning(
                self, "No Targets Selected", "Check at least one target DJ format before converting."
            )
            return None

        source_fmt = self._current_source_format()
        source_path = self.source_path_edit.text().strip()
        if self._library is None and not source_path:
            QMessageBox.warning(
                self, "No Source Library", "Load the Demo Library or scan a source library first."
            )
            return None

        if self._convert_worker is not None and self._convert_worker.isRunning():
            return None

        for card in self.target_cards.values():
            card.reset_status()

        options = self.build_conversion_options(dry_run=dry_run)
        self.convert_btn.setEnabled(False)
        self.dry_run_btn.setEnabled(False)
        self.progress_bar.setRange(0, max(1, len(targets)))
        self.progress_bar.setValue(0)
        mode_str = "Dry-Run Preview" if dry_run else "Conversion"
        self.log_status(f"Starting {mode_str} across {len(targets)} target(s)...")

        worker = ConvertWorker(
            source_format=source_fmt,
            source_path=source_path,
            targets=targets,
            options=options,
            source_library=self._library,
            parent=self,
        )
        worker.progress_updated.connect(self._on_convert_progress)
        worker.finished_report.connect(self._on_convert_finished)
        worker.failed.connect(self._on_convert_failed)
        self._convert_worker = worker
        worker.start()
        return worker

    def _on_convert_progress(self, current: int, total: int, message: str) -> None:
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(current)
        self.log_status(message)

    def _on_convert_finished(self, report: ConversionReport) -> None:
        self.convert_btn.setEnabled(True)
        self.dry_run_btn.setEnabled(True)
        self.progress_bar.setValue(self.progress_bar.maximum())
        self.last_report = report

        for res in report.results:
            card = self.target_cards.get(res.target_format)
            if card is not None:
                card.set_result(res)

        ok_n = sum(1 for r in report.results if r.success)
        self.log_status(
            f"Finished: {ok_n}/{len(report.results)} target(s) succeeded "
            f"({report.selected_tracks} tracks processed)."
        )
        self.conversion_finished.emit(report)

        if self.show_report_dialog_on_complete:
            dlg = ConversionReportDialog(report, self)
            self.last_report_dialog = dlg
            dlg.show()

    def _on_convert_failed(self, error_msg: str) -> None:
        self.convert_btn.setEnabled(True)
        self.dry_run_btn.setEnabled(True)
        self.log_status(f"Conversion error: {error_msg}")
        QMessageBox.critical(self, "Conversion Failed", error_msg)

    # ------------------------------------------------------------------
    # Automatic & Manual Software Update Checking
    # ------------------------------------------------------------------
    def _retire_update_worker(self, worker: Optional[UpdateCheckWorker]) -> None:
        if worker is None:
            return
        if worker.isRunning():
            worker.requestInterruption()
            self._retired_update_workers.append(worker)
            worker.finished.connect(lambda w=worker: self._cleanup_retired_update_worker(w))

    def _cleanup_retired_update_worker(self, worker: UpdateCheckWorker) -> None:
        try:
            self._retired_update_workers.remove(worker)
        except ValueError:
            pass

    def check_for_updates(self, manual: bool = False) -> Optional[UpdateCheckWorker]:
        """Run an asynchronous check for a newer DJCU2-Win release."""
        if self._update_worker is not None and self._update_worker.isRunning():
            if manual and not self._update_worker.is_manual:
                self._retire_update_worker(self._update_worker)
                self._update_worker = None
            else:
                return self._update_worker

        self._update_settings = load_update_settings(self._update_settings_path)
        if manual and self._update_dialog is not None:
            self._update_dialog.set_checking()
        if manual:
            self.log_status("Checking for DJCU2-Win updates...")

        worker = UpdateCheckWorker(
            current_version=__version__,
            repo=self._update_settings.repo,
            manifest_url=self._update_settings.manifest_url,
            include_prereleases=self._update_settings.include_prereleases,
            skipped_version=self._update_settings.skipped_version,
            is_manual=manual,
            http_get_json=self._update_http_get_json,
            parent=self,
        )
        worker.finished_result.connect(
            lambda res, w=worker, is_man=manual: self._on_update_check_finished(w, res, is_man)
        )
        worker.failed.connect(
            lambda err, w=worker, is_man=manual: self._on_update_check_failed(w, err, is_man)
        )
        self._update_worker = worker
        worker.start()
        return worker

    def _on_update_check_finished(
        self,
        worker: UpdateCheckWorker,
        result: UpdateCheckResult,
        manual: bool,
    ) -> None:
        if worker is not self._update_worker:
            return
        self._last_update_result = result

        if result.status != UpdateStatus.ERROR:
            self._update_settings.last_checked_at = result.checked_at
            if result.latest_version:
                self._update_settings.last_seen_version = result.latest_version
            save_update_settings(self._update_settings, self._update_settings_path)

        if result.update_available:
            self.check_updates_btn.setText(f"Update v{result.latest_version}")
            self.check_updates_btn.setProperty("variant", "primary")
            self.check_updates_btn.style().unpolish(self.check_updates_btn)
            self.check_updates_btn.style().polish(self.check_updates_btn)
            if manual or not result.is_skipped:
                self.update_banner.show_update(result)
            else:
                self.update_banner.setVisible(False)
            self.log_status(
                f"Update available: DJCU2-Win v{result.latest_version} "
                f"(current v{result.current_version})"
            )
        elif result.status == UpdateStatus.UP_TO_DATE:
            self.check_updates_btn.setText("Check Updates")
            self.check_updates_btn.setProperty("variant", "secondary")
            self.check_updates_btn.style().unpolish(self.check_updates_btn)
            self.check_updates_btn.style().polish(self.check_updates_btn)
            self.update_banner.setVisible(False)
            if manual:
                self.log_status(f"DJCU2-Win is up to date (v{result.current_version}).")
        else:
            self.update_banner.setVisible(False)
            self.log_status(f"Update check failed: {result.error_message}")

        if self._update_dialog is not None and (manual or self._update_dialog.isVisible()):
            self._update_dialog.set_result(result, self._update_settings)

        self.update_check_finished.emit(result)

    def _on_update_check_failed(
        self,
        worker: UpdateCheckWorker,
        error_msg: str,
        manual: bool,
    ) -> None:
        res = UpdateCheckResult(
            status=UpdateStatus.ERROR,
            current_version=__version__,
            error_message=error_msg,
        )
        self._on_update_check_finished(worker, res, manual)

    def open_update_dialog(self, auto_trigger_check: bool = False) -> UpdateDialog:
        """Open the Software Updates & Auto-Check Preferences dialog."""
        if self._update_dialog is None:
            dlg = UpdateDialog(
                self._update_settings,
                settings_path=self._update_settings_path,
                parent=self,
            )
            dlg.settings_changed.connect(self._on_update_settings_changed)
            dlg.check_requested.connect(lambda: self.check_for_updates(manual=True))
            self._update_dialog = dlg

        if self._last_update_result is not None:
            self._update_dialog.set_result(self._last_update_result, self._update_settings)
        self._update_dialog.show()
        self._update_dialog.raise_()
        self._update_dialog.activateWindow()

        if auto_trigger_check or self._last_update_result is None:
            self.check_for_updates(manual=True)
        return self._update_dialog

    def _on_update_settings_changed(self, settings: UpdateSettings) -> None:
        self._update_settings = settings
        if (
            self._last_update_result is not None
            and self._last_update_result.update_available
            and self._last_update_result.latest_version
        ):
            self._last_update_result.is_skipped = bool(
                settings.skipped_version
                and settings.skipped_version.lstrip("vV").lower()
                == self._last_update_result.latest_version.lstrip("vV").lower()
            )
            if self._last_update_result.is_skipped:
                self.update_banner.setVisible(False)

    def _on_skip_update_version(self, version: str) -> None:
        self._update_settings.skipped_version = version
        save_update_settings(self._update_settings, self._update_settings_path)
        if self._last_update_result is not None:
            self._last_update_result.is_skipped = True
        self.update_banner.setVisible(False)
        if self._update_dialog is not None and self._update_dialog.isVisible() and self._last_update_result is not None:
            self._update_dialog.set_result(self._last_update_result, self._update_settings)
        self.log_status(f"Skipped update reminder for DJCU2-Win v{version}.")

    def _open_release_url(self, url: str) -> None:
        if is_safe_http_url(url):
            QDesktopServices.openUrl(QUrl(url))


def launch_gui(
    source_path: Optional[str] = None,
    source_format: Optional[str] = None,
    load_demo: bool = False,
) -> int:
    """Launch the DJCU2-Win PySide6 application."""
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DJCU2Win.App.2.0")
        except Exception:
            pass
    app = QApplication.instance()
    owns_app = app is None
    if app is None:
        app = QApplication(sys.argv)
    apply_theme(app)
    icon_path = _resolve_app_icon_path()
    if icon_path is not None:
        app.setWindowIcon(QIcon(str(icon_path)))

    window = MainWindow()
    if load_demo:
        window.load_demo_library()
    elif source_path:
        window.source_path_edit.setText(source_path)
        if source_format:
            try:
                fmt = FormatId(source_format)
                window._set_source_format(fmt)
            except ValueError:
                pass

    window.show()
    if owns_app:
        return app.exec()
    return 0


def main() -> int:
    """Entry point for CLI and python -m djcu2 gui."""
    return launch_gui()

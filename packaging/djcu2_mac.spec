# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec building standalone macOS Apple Silicon (arm64) DJCU2-Win.app + djcu2-cli."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
ICON_ICNS = ROOT / "djcu2" / "assets" / "djcu2.icns"
ICON_PNG = ROOT / "djcu2" / "assets" / "djcu2.png"

APP_NAME = "DJCU2-Win"
APP_VERSION = "2.4.0"
BUNDLE_ID = "com.djcu2.win"
TARGET_ARCH = "arm64"

_FFMPEG_DATAS, _FFMPEG_BINARIES, _FFMPEG_HIDDEN = collect_all("imageio_ffmpeg")

HIDDEN_IMPORTS = sorted(
    set(collect_submodules("djcu2"))
    | set(collect_submodules("mutagen"))
    | set(_FFMPEG_HIDDEN)
)

DATAS = [
    (str(ICON_ICNS), "djcu2/assets"),
    (str(ICON_PNG), "djcu2/assets"),
] + list(_FFMPEG_DATAS)
BINARIES = list(_FFMPEG_BINARIES)

EXCLUDES = [
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DAnimation",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtGraphs",
    "PySide6.QtPositioning",
    "PySide6.QtLocation",
    "PySide6.QtSensors",
    "PySide6.QtBluetooth",
    "PySide6.QtRemoteObjects",
    "PySide6.QtVirtualKeyboard",
    "PySide6.QtTextToSpeech",
    "PySide6.QtSpatialAudio",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtTest",
    "PySide6.QtSql",
    "pytest",
    "_pytest",
    "tkinter",
]

gui_a = Analysis(
    [str(ROOT / "packaging" / "entry_gui.py")],
    pathex=[str(ROOT)],
    binaries=BINARIES,
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)
gui_pyz = PYZ(gui_a.pure)
gui_exe = EXE(
    gui_pyz,
    gui_a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=TARGET_ARCH,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_ICNS),
)

cli_a = Analysis(
    [str(ROOT / "packaging" / "entry_cli.py")],
    pathex=[str(ROOT)],
    binaries=BINARIES,
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)
cli_pyz = PYZ(cli_a.pure)
cli_exe = EXE(
    cli_pyz,
    cli_a.scripts,
    [],
    exclude_binaries=True,
    name="djcu2-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=TARGET_ARCH,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_ICNS),
)

coll = COLLECT(
    gui_exe,
    gui_a.binaries,
    gui_a.datas,
    cli_exe,
    cli_a.binaries,
    cli_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)

app = BUNDLE(
    coll,
    name=f"{APP_NAME}.app",
    icon=str(ICON_ICNS),
    bundle_identifier=BUNDLE_ID,
    version=APP_VERSION,
    info_plist={
        "CFBundleName": APP_NAME,
        "CFBundleDisplayName": APP_NAME,
        "CFBundleExecutable": APP_NAME,
        "CFBundleShortVersionString": APP_VERSION,
        "CFBundleVersion": APP_VERSION,
        "LSMinimumSystemVersion": "12.0",
        "LSArchitecturePriority": ["arm64"],
        "NSHighResolutionCapable": True,
        "NSRequiresAquaSystemAppearance": False,
        "NSRemovableVolumesUsageDescription": (
            "DJCU2-Win needs access to removable USB drives under /Volumes "
            "to read and sync Rekordbox and Engine DJ libraries."
        ),
        "NSMusicFolderUsageDescription": (
            "DJCU2-Win reads and converts DJ libraries stored in your Music "
            "folder (Rekordbox, Serato, Engine DJ, Apple Music, djay Pro)."
        ),
        "NSDocumentsFolderUsageDescription": (
            "DJCU2-Win reads Traktor and VirtualDJ libraries stored in your "
            "Documents folder."
        ),
        "CFBundleDocumentTypes": [
            {
                "CFBundleTypeName": "Rekordbox / Apple Music XML Library",
                "CFBundleTypeRole": "Editor",
                "CFBundleTypeExtensions": ["xml"],
                "LSHandlerRank": "Alternate",
            },
            {
                "CFBundleTypeName": "Native Instruments Traktor Collection",
                "CFBundleTypeRole": "Editor",
                "CFBundleTypeExtensions": ["nml"],
                "LSHandlerRank": "Alternate",
            },
            {
                "CFBundleTypeName": "DJCU2 Portable DJ Library Archive",
                "CFBundleTypeRole": "Editor",
                "CFBundleTypeExtensions": ["djcu"],
                "LSHandlerRank": "Owner",
            },
            {
                "CFBundleTypeName": "DJCU2 Set Designer Project",
                "CFBundleTypeRole": "Editor",
                "CFBundleTypeExtensions": ["djset.json", "json"],
                "LSHandlerRank": "Alternate",
            },
        ],
    },
)

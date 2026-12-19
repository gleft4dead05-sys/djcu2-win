"""Tests for cross-platform Linux GUI polish, icons, desktop integration, packaging, and CI."""

from __future__ import annotations

import ast
import configparser
import os
from pathlib import Path
import struct
import tomllib

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from djcu2.core.usb import USBDriveInfo
from djcu2 import __version__
from djcu2.gui import main_window as main_window_mod
from djcu2.gui import theme as theme_mod
from djcu2.gui.usb_panel import DualUSBPanel
from djcu2.gui.widgets import PathRemapDialog

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not app.styleSheet():
        theme_mod.apply_theme(app)
    return app


def test_png_icon_asset_exists_and_is_valid_256x256_png() -> None:
    png_path = REPO_ROOT / "djcu2" / "assets" / "djcu2.png"
    assert png_path.is_file(), "djcu2/assets/djcu2.png must be generated"

    raw = png_path.read_bytes()
    # PNG signature + IHDR chunk dimensions
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    assert raw[12:16] == b"IHDR"
    width, height = struct.unpack(">II", raw[16:24])
    assert (width, height) == (256, 256)

    img = QImage(str(png_path))
    assert not img.isNull()
    assert (img.width(), img.height()) == (256, 256)


def test_resolve_app_icon_path_prefers_png_on_linux_and_ico_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main_window_mod.sys, "frozen", False, raising=False)

    monkeypatch.setattr(main_window_mod.sys, "platform", "linux")
    linux_icon = main_window_mod._resolve_app_icon_path()
    assert linux_icon is not None
    assert linux_icon.name == "djcu2.png"
    assert linux_icon.is_file()

    monkeypatch.setattr(main_window_mod.sys, "platform", "win32")
    win_icon = main_window_mod._resolve_app_icon_path()
    assert win_icon is not None
    assert win_icon.name == "djcu2.ico"
    assert win_icon.is_file()


def test_resolve_app_icon_path_frozen_meipass_and_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assets_dir = tmp_path / "djcu2" / "assets"
    assets_dir.mkdir(parents=True)
    png_file = assets_dir / "djcu2.png"
    ico_file = assets_dir / "djcu2.ico"
    png_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    ico_file.write_bytes(b"\x00\x00\x01\x00")

    monkeypatch.setattr(main_window_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(main_window_mod.sys, "_MEIPASS", str(tmp_path), raising=False)

    monkeypatch.setattr(main_window_mod.sys, "platform", "linux")
    assert main_window_mod._resolve_app_icon_path() == png_file

    monkeypatch.setattr(main_window_mod.sys, "platform", "win32")
    assert main_window_mod._resolve_app_icon_path() == ico_file

    # Fallback on Linux if only .ico exists in _MEIPASS
    png_file.unlink()
    monkeypatch.setattr(main_window_mod.sys, "platform", "linux")
    assert main_window_mod._resolve_app_icon_path() == ico_file


def test_theme_linux_font_fallbacks_and_dark_title_bar_guard(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    css = theme_mod.get_stylesheet()
    for font_name in ('"Segoe UI"', '"Inter"', '"Ubuntu"', '"Noto Sans"', '"DejaVu Sans"'):
        assert font_name in css

    monkeypatch.setattr(theme_mod.sys, "platform", "linux")
    dlg = PathRemapDialog()
    try:
        assert theme_mod.apply_dark_title_bar(dlg) is False
    finally:
        dlg.close()


def test_gui_cross_platform_placeholders_and_linux_fs_badge(
    qapp: QApplication, tmp_path: Path
) -> None:
    panel = DualUSBPanel(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        placeholder = panel.usb_path_edit.placeholderText()
        assert "Windows" in placeholder and "Linux" in placeholder

        ext4_drive = USBDriveInfo(
            root_path="/media/dj/EXT4_USB",
            label="EXT4_USB",
            filesystem="EXT4",
            drive_type="removable",
            total_bytes=32 * 1024**3,
            free_bytes=16 * 1024**3,
            has_rekordbox=False,
            has_engine_dj=False,
            warnings=["EXT4 is not supported by Pioneer CDJ/XDJ standalone players."],
        )
        panel._set_drive_info(ext4_drive)
        assert "EXT4" in panel.fs_badge.text()
        assert panel.fs_badge.property("tone") == "danger"
    finally:
        panel.close()


@pytest.mark.parametrize(
    "rel_path",
    [
        "djcu2.sh",
        "scripts/build_linux.sh",
        "packaging/install_linux_desktop.sh",
        "packaging/djcu2-win.desktop",
    ],
)
def test_linux_scripts_and_desktop_have_unix_lf_line_endings(rel_path: str) -> None:
    path = REPO_ROOT / rel_path
    assert path.is_file(), f"Missing expected file: {rel_path}"
    raw = path.read_bytes()
    assert b"\r\n" not in raw, f"{rel_path} must use Unix LF line endings (found CRLF)"
    assert b"\r" not in raw, f"{rel_path} must not contain CR bytes"


def test_linux_shell_scripts_have_valid_shebang_and_key_commands() -> None:
    launcher = (REPO_ROOT / "djcu2.sh").read_text(encoding="utf-8")
    assert launcher.startswith("#!/usr/bin/env bash\n")
    assert ".venv/bin/python" in launcher
    assert "-m djcu2" in launcher

    build_sh = (REPO_ROOT / "scripts" / "build_linux.sh").read_text(encoding="utf-8")
    assert build_sh.startswith("#!/usr/bin/env bash\n")
    assert "PyInstaller --noconfirm --clean" in build_sh
    assert "packaging/djcu2_linux.spec" in build_sh
    assert "install_linux_desktop.sh" in build_sh
    assert "djcu2-win.desktop" in build_sh
    assert "QUICKSTART.txt" in build_sh
    assert ".tar.gz" in build_sh
    assert "sha256" in build_sh.lower()

    install_sh = (REPO_ROOT / "packaging" / "install_linux_desktop.sh").read_text(encoding="utf-8")
    assert install_sh.startswith("#!/usr/bin/env bash\n")
    assert "icons/hicolor/256x256/apps" in install_sh
    assert "djcu2-win.png" in install_sh
    assert "djcu2-win.desktop" in install_sh
    assert "djcu2-cli" in install_sh


def test_desktop_entry_has_required_freedesktop_keys() -> None:
    desktop_path = REPO_ROOT / "packaging" / "djcu2-win.desktop"
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(desktop_path, encoding="utf-8")

    assert "Desktop Entry" in parser
    entry = parser["Desktop Entry"]
    assert entry["Type"] == "Application"
    assert entry["Name"] == "DJCU2-Win"
    assert "DJ Library Converter" in entry["Comment"]
    assert entry["Categories"] == "AudioVideo;Audio;Music;"
    assert entry["Terminal"] == "false"
    assert entry["Icon"] == "djcu2-win"
    assert "DJCU2-Win" in entry["Exec"]


def test_linux_pyinstaller_spec_parses_cleanly() -> None:
    spec_path = REPO_ROOT / "packaging" / "djcu2_linux.spec"
    assert spec_path.is_file()
    src = spec_path.read_text(encoding="utf-8")

    tree = ast.parse(src, filename=str(spec_path))
    assert isinstance(tree, ast.Module)

    for token in (
        "djcu2.png",
        "djcu2.ico",
        "imageio_ffmpeg",
        "mutagen",
        "DJCU2-Win",
        "djcu2-cli",
        f"DJCU2-Win-v{__version__}-linux-x64",
    ):
        assert token in src


def test_github_actions_workflow_covers_ubuntu_and_windows() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "build.yml"
    assert wf_path.is_file()
    raw = wf_path.read_bytes()
    assert b"\r\n" not in raw

    text = raw.decode("utf-8")
    assert "ubuntu-latest" in text
    assert "windows-latest" in text
    assert "QT_QPA_PLATFORM: offscreen" in text
    assert "apt-get" in text
    assert "pytest" in text
    assert "build_linux.sh" in text
    assert "build_exe.ps1" in text
    assert "linux-x64.tar.gz" in text
    assert "win-x64.zip" in text


def test_pyproject_and_readme_linux_packaging_metadata() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_data = pyproject["tool"]["setuptools"]["package-data"]["djcu2"]
    assert "assets/*.ico" in pkg_data
    assert "assets/*.png" in pkg_data
    assert "Linux" in pyproject["project"]["description"]

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "## Quick Start (Linux)" in readme
    assert "## Standalone Linux Release Packaging" in readme
    assert "./djcu2.sh gui" in readme
    assert "./scripts/build_linux.sh" in readme
    assert "./install_linux_desktop.sh" in readme

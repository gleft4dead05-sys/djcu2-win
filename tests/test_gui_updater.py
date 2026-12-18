"""PySide6 GUI tests for automatic startup update checking and UpdateDialog."""

from __future__ import annotations

import io
import hashlib
import os
from pathlib import Path
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from djcu2 import __version__
from djcu2.core.updater import UpdateSettings, load_update_settings, save_update_settings
from djcu2.gui.main_window import MainWindow
from djcu2.gui.theme import apply_theme
from djcu2.gui.update_dialog import UpdateDialog


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if not app.styleSheet():
        apply_theme(app)
    return app


def _process_until(predicate, timeout_s: float = 8.0) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for async GUI update condition")


class _FakeBinaryResponse:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)
        self.headers = {"Content-Length": str(len(data))}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeBinaryResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def test_mainwindow_default_auto_detect_false_skips_update_check(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    called = False

    def should_not_be_called(url: str, timeout: float):
        nonlocal called
        called = True
        return {}

    win = MainWindow(
        backup_dir=str(tmp_path / "backups"),
        auto_detect=False,
        update_settings_path=str(tmp_path / "update_settings.json"),
        update_http_get_json=should_not_be_called,
    )
    try:
        qapp.processEvents()
        assert win.mode_tabs.count() == 5
        assert f"v{__version__}" in win.version_badge.text()
        assert win.check_updates_btn.text() == "Check Updates"
        assert not win.update_banner.isVisible()
        assert not called
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()


def test_auto_startup_check_banner_skip_and_silent_errors(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    settings_path = tmp_path / "update_settings.json"

    def fake_latest(url: str, timeout: float):
        return {
            "tag_name": "v9.9.0",
            "name": "DJCU2-Win v9.9.0",
            "body": "Big new release!",
            "html_url": "https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v9.9.0",
            "published_at": "2026-12-25T12:00:00Z",
            "prerelease": False,
            "assets": [
                {
                    "name": "DJCU2-Win-v9.9.0-win-x64.zip",
                    "browser_download_url": "https://example.com/DJCU2-Win-v9.9.0-win-x64.zip",
                    "size": 1024,
                }
            ],
        }

    # 1) Auto-check fires via single-shot timer and surfaces the non-intrusive banner
    win = MainWindow(
        backup_dir=str(tmp_path / "backups"),
        auto_detect=False,
        auto_check_updates=True,
        update_settings_path=str(settings_path),
        update_http_get_json=fake_latest,
    )
    try:
        win.show()
        _process_until(lambda: win._last_update_result is not None, timeout_s=8.0)
        qapp.processEvents()

        assert win.update_banner.isVisible()
        assert "v9.9.0" in win.update_banner.message_label.text()
        assert "9.9.0" in win.check_updates_btn.text()

        saved = load_update_settings(settings_path)
        assert saved.last_seen_version == "9.9.0"
        assert saved.last_checked_at is not None

        # Clicking Skip Version hides banner and persists skipped_version
        win.update_banner.skip_btn.click()
        qapp.processEvents()
        assert not win.update_banner.isVisible()
        assert load_update_settings(settings_path).skipped_version == "9.9.0"
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()

    # 2) Subsequent automatic check for skipped version stays silent (banner hidden)
    win2 = MainWindow(
        backup_dir=str(tmp_path / "backups2"),
        auto_detect=False,
        auto_check_updates=True,
        update_settings_path=str(settings_path),
        update_http_get_json=fake_latest,
    )
    try:
        # Reset interval so auto-check runs even immediately
        s = load_update_settings(settings_path)
        s.check_interval_hours = 0.0
        save_update_settings(s, settings_path)
        win2.check_for_updates(manual=False)
        _process_until(lambda: win2._last_update_result is not None, timeout_s=8.0)
        qapp.processEvents()
        assert win2._last_update_result.is_skipped is True
        assert not win2.update_banner.isVisible()
    finally:
        win2.close()
        win2.deleteLater()
        qapp.processEvents()

    # 3) Network error during auto-check fails quietly in status log (no banner / no modal)
    def failing_get(url: str, timeout: float):
        raise ConnectionError("offline")

    win3 = MainWindow(
        backup_dir=str(tmp_path / "backups3"),
        auto_detect=False,
        auto_check_updates=False,
        update_settings_path=str(tmp_path / "err_settings.json"),
        update_http_get_json=failing_get,
    )
    try:
        worker = win3.check_for_updates(manual=False)
        assert worker is not None
        _process_until(lambda: win3._last_update_result is not None, timeout_s=6.0)
        qapp.processEvents()
        assert not win3.update_banner.isVisible()
        assert "Update check failed" in win3.status_log.toPlainText()
    finally:
        win3.close()
        win3.deleteLater()
        qapp.processEvents()


def test_update_dialog_preferences_and_verified_download(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    settings_path = tmp_path / "dlg_settings.json"
    save_update_settings(UpdateSettings(auto_check=True, check_interval_hours=24.0), settings_path)

    payload = b"PK\x03\x04DJCU2_UPDATE_ZIP_BYTES" * 40
    sha = hashlib.sha256(payload).hexdigest()

    def fake_latest(url: str, timeout: float):
        return {
            "tag_name": "v9.5.0",
            "name": "DJCU2-Win 9.5.0",
            "body": "Waveforms + Auto Updater",
            "html_url": "https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v9.5.0",
            "published_at": "2026-12-21T08:00:00Z",
            "prerelease": False,
            "assets": [
                {
                    "name": "DJCU2-Win-v9.5.0-win-x64.zip",
                    "browser_download_url": "https://example.com/DJCU2-Win-v9.5.0-win-x64.zip",
                    "size": len(payload),
                },
                {
                    "name": "DJCU2-Win-v9.5.0-win-x64.zip.sha256",
                    "browser_download_url": "https://example.com/DJCU2-Win-v9.5.0-win-x64.zip.sha256",
                    "size": 80,
                },
            ],
        }

    def fake_opener(url: str, timeout: float):
        if url.endswith(".sha256"):
            return _FakeBinaryResponse(f"{sha}  DJCU2-Win-v9.5.0-win-x64.zip\n".encode("ascii"))
        return _FakeBinaryResponse(payload)

    win = MainWindow(
        backup_dir=str(tmp_path / "backups"),
        auto_detect=False,
        update_settings_path=str(settings_path),
        update_http_get_json=fake_latest,
    )
    try:
        dlg = win.open_update_dialog(auto_trigger_check=True)
        assert isinstance(dlg, UpdateDialog)
        _process_until(lambda: win._last_update_result is not None, timeout_s=6.0)
        qapp.processEvents()

        assert "9.5.0" in dlg.summary_label.text()
        assert "Waveforms + Auto Updater" in dlg.release_notes_edit.toPlainText()
        assert dlg.download_btn.isEnabled()

        # Toggle preferences and ensure JSON updates
        dlg.prerelease_chk.setChecked(True)
        dlg.auto_check_chk.setChecked(False)
        qapp.processEvents()
        saved = load_update_settings(settings_path)
        assert saved.include_prereleases is True
        assert saved.auto_check is False

        # Run verified download into tmp_path
        dl_dir = tmp_path / "downloaded_update"
        dl_worker = dlg.start_download(dest_dir=str(dl_dir), url_opener=fake_opener)
        assert dl_worker is not None
        _process_until(lambda: not dl_worker.isRunning(), timeout_s=6.0)
        qapp.processEvents()

        out_file = dl_dir / "DJCU2-Win-v9.5.0-win-x64.zip"
        assert out_file.is_file()
        assert out_file.read_bytes() == payload
        assert "SHA-256 verified" in dlg.download_status_label.text()
        assert dlg.open_folder_btn.isVisible()
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()

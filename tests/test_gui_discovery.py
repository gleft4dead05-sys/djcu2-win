"""GUI integration tests for MusicDiscoveryPanel, MainWindow Tab 3, and Discover Similar."""

from __future__ import annotations

import math
from pathlib import Path
import struct
import time
import wave

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from djcu2.core.model import BeatGrid, BeatMarker, FormatId, Library, Track
from djcu2.gui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(["djcu2-test"])
    return app


def _process_until(predicate, timeout_s: float = 5.0) -> None:
    app = QApplication.instance()
    assert app is not None
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for async GUI discovery")


def _write_wav(path: Path, seconds: float = 0.5) -> Path:
    sr = 44100
    n_frames = int(sr * seconds)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n_frames):
            val = int(4500 * math.sin(2.0 * math.pi * 440.0 * i / sr))
            frames.extend(struct.pack("<hh", val, val))
        wf.writeframes(bytes(frames))
    return path


def test_music_discovery_tab_local_folder_online_wishlist_and_handoffs(
    qapp: QApplication, tmp_path: Path
) -> None:
    untracked_wav = _write_wav(tmp_path / "dig_folder" / "New Artist - Rooftop Dub.wav", seconds=0.6)

    win = MainWindow(backup_dir=str(tmp_path / "backups"), auto_detect=False)
    try:
        assert win.mode_tabs.count() == 5
        assert win.mode_tabs.tabText(3) == "Music Discovery"

        win.load_demo_library()
        qapp.processEvents()
        disc = win.discovery_panel

        # 1) Discover Similar from Library Converter tab switches to Music Discovery with seed
        win.mode_tabs.setCurrentIndex(0)
        win.track_table.selectRow(0)
        seed_track = win._selected_browser_track()
        assert seed_track is not None
        win.discover_track_btn.click()
        qapp.processEvents()

        assert win.mode_tabs.currentWidget() is disc
        assert disc.seed_strip.isVisibleTo(disc) or disc.seed_strip.isVisible()
        assert seed_track.title in disc.seed_label.text()
        assert disc.results_table.rowCount() >= 5

        # 2) Hidden Gems mode
        next(iter(win._library.tracks.values())).play_count = 0
        gems_idx = disc.mode_combo.findData("hidden_gems")
        disc.mode_combo.setCurrentIndex(gems_idx)
        disc.clear_seed()
        disc.query_edit.clear()
        disc.run_discovery()
        qapp.processEvents()
        assert disc.results_table.rowCount() >= 1

        # 3) Untracked Local Folder scan + Preview + Add to Set Designer
        folder_idx = disc.mode_combo.findData("untracked_folder")
        disc.mode_combo.setCurrentIndex(folder_idx)
        disc.folder_edit.setText(str(tmp_path / "dig_folder"))
        worker_folder = disc.run_discovery()
        assert worker_folder is not None
        _process_until(lambda: not worker_folder.isRunning(), timeout_s=6.0)
        qapp.processEvents()

        assert disc.results_table.rowCount() == 1
        assert disc.results_table.item(0, 1).text() == "Rooftop Dub"
        assert disc.add_to_set_btn.isEnabled()

        disc.preview_selected_result()
        qapp.processEvents()
        disc.add_to_set_btn.click()
        qapp.processEvents()
        assert any(
            win._library.tracks[e.track_id].title == "Rooftop Dub"
            for e in win.set_designer_panel.get_dj_set().entries
        )

        # 4) Discover Similar from Set Designer Inspector switches to Music Discovery
        win.mode_tabs.setCurrentWidget(win.set_designer_panel)
        win.set_designer_panel.set_table.selectRow(0)
        qapp.processEvents()
        win.set_designer_panel.discover_similar_btn.click()
        qapp.processEvents()
        assert win.mode_tabs.currentWidget() is disc
        assert disc.results_table.rowCount() >= 1

        # 5) Online New Tracks async worker with mocked HTTP + Wishlist save/export
        def fake_http(url: str, _timeout: float) -> dict:
            if "api.deezer.com/search" in url:
                return {
                    "data": [
                        {
                            "id": 777,
                            "title": "Afterhours Signal",
                            "artist": {"name": "Solstice"},
                            "album": {"title": "Late Night EP"},
                            "bpm": 124,
                            "duration": 290,
                            "preview": "https://cdn.example/afterhours.mp3",
                            "link": "https://www.deezer.com/track/777",
                        }
                    ]
                }
            return {"data": [], "results": []}

        disc._http_get_json = fake_http
        online_idx = disc.mode_combo.findData("online")
        disc.mode_combo.setCurrentIndex(online_idx)
        disc.query_edit.setText("Solstice")
        worker_online = disc.run_discovery()
        assert worker_online is not None
        _process_until(lambda: not worker_online.isRunning(), timeout_s=6.0)
        qapp.processEvents()

        assert disc.results_table.rowCount() >= 1
        assert disc.results_table.item(0, 1).text() == "Afterhours Signal"
        assert disc.status_badge.text() == "Done"
        assert not disc.add_to_set_btn.isEnabled()  # remote track has no local file yet
        assert disc.add_wishlist_btn.isEnabled()

        disc.add_wishlist_btn.click()
        qapp.processEvents()
        assert disc.wishlist_table.rowCount() == 1
        wl_json = tmp_path / "crate.json"
        disc.get_wishlist().save_json(wl_json)
        assert wl_json.is_file()
    finally:
        win.close()
        win.deleteLater()
        qapp.processEvents()

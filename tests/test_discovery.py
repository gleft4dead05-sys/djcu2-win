"""Tests for djcu2.core.discovery (local crates, untracked folders, online catalogs, wishlists)."""

from __future__ import annotations

import csv
import io
import math
from pathlib import Path
import struct
import wave

import pytest

from djcu2.core.demo import create_demo_library
from djcu2.core.discovery import (
    CrateWishlist,
    DiscoveredTrack,
    DiscoverySource,
    build_store_search_links,
    discover_hidden_gems,
    discover_online_tracks,
    discover_similar_in_library,
    scan_untracked_local_folder,
)
from djcu2.core.model import BeatGrid, BeatMarker, CuePoint, CueType, FormatId, Library, Track


def _write_wav(path: Path, seconds: float = 0.4) -> Path:
    sr = 44100
    n_frames = int(sr * seconds)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n_frames):
            val = int(4000 * math.sin(2.0 * math.pi * 440.0 * i / sr))
            frames.extend(struct.pack("<hh", val, val))
        wf.writeframes(bytes(frames))
    return path


def _mk_track(
    tid: str,
    *,
    title: str,
    artist: str = "Artist",
    genre: str = "Tech House",
    bpm: float = 124.0,
    key: str = "8A",
    play_count: int = 0,
    rating: int = 0,
    file_path: str = "",
) -> Track:
    return Track(
        track_id=tid,
        file_path=file_path or f"C:/Music/{tid}.mp3",
        title=title,
        artist=artist,
        genre=genre,
        bpm=bpm,
        musical_key=key,
        play_count=play_count,
        rating=rating,
        duration_ms=240000.0,
        beatgrid=BeatGrid(markers=[BeatMarker(position_ms=0.0, bpm=bpm)]),
    )


def test_discover_similar_in_library_prefers_harmonic_bpm_genre_and_unplayed() -> None:
    lib = Library(source_format=FormatId.REKORDBOX_XML)
    seed = _mk_track("seed", title="Seed Groover", genre="Melodic House", bpm=124.0, key="8A", play_count=5)
    t_unplayed = _mk_track("g1", title="Fresh Gem", genre="Melodic House", bpm=134.0, key="9B", play_count=0)
    t_played = _mk_track("g2", title="Overplayed Match", genre="Melodic House", bpm=134.0, key="9B", play_count=15)
    t_clash = _mk_track("g3", title="Hard Clash", genre="Drum & Bass", bpm=174.0, key="2A", play_count=0)
    for t in (seed, t_unplayed, t_played, t_clash):
        lib.add_track(t)

    sims = discover_similar_in_library(seed, lib, prefer_unplayed=True)
    assert len(sims) == 3
    assert sims[0].track_id == "g1"
    assert sims[0].match_score > sims[1].match_score > sims[2].match_score
    assert "unplayed gem" in sims[0].reason
    assert sims[-1].track_id == "g3"


def test_discover_hidden_gems_filters() -> None:
    lib = Library(source_format=FormatId.REKORDBOX_XML)
    g1 = _mk_track("1", title="Vault Jewel", genre="Deep House", bpm=122.0, key="8A", play_count=0, rating=5)
    g1.cues.append(CuePoint(position_ms=1000.0, cue_type=CueType.HOT_CUE, slot=0, name="Intro"))
    g2 = _mk_track("2", title="Dusty Dub", genre="Deep House", bpm=123.0, key="9A", play_count=1, rating=3)
    played = _mk_track("3", title="Crowd Anthems", genre="Deep House", bpm=124.0, key="8A", play_count=12, rating=5)
    for t in (g1, g2, played):
        lib.add_track(t)

    gems = discover_hidden_gems(lib, max_play_count=1)
    assert [g.id for g in gems] == ["1", "2"]
    assert "0 plays" in gems[0].reason
    assert "rated 5/5" in gems[0].reason

    filtered = discover_hidden_gems(lib, max_play_count=1, key_filter="8A", bpm_range=(120.0, 123.0))
    assert [g.id for g in filtered] == ["1"]


def test_scan_untracked_local_folder_excludes_library_tracks(tmp_path: Path) -> None:
    known_wav = _write_wav(tmp_path / "crates" / "Known DJ - Track One.wav")
    new_wav = _write_wav(tmp_path / "crates" / "Fresh Producer - Night Drive.wav")
    nested_wav = _write_wav(tmp_path / "crates" / "sub" / "Crate Digger - Bassline Tool.wav")

    lib = Library(source_format=FormatId.REKORDBOX_XML)
    lib.add_track(_mk_track("k1", title="Track One", artist="Known DJ", file_path=str(known_wav)))
    seed = _mk_track("seed", title="Seed", bpm=124.0, key="8A")

    found = scan_untracked_local_folder(tmp_path / "crates", existing_library=lib, seed_track=seed)
    paths = {Path(d.file_path or "").resolve() for d in found}
    assert known_wav.resolve() not in paths
    assert new_wav.resolve() in paths
    assert nested_wav.resolve() in paths
    by_path = {Path(d.file_path or "").resolve(): d for d in found}
    assert by_path[new_wav.resolve()].artist == "Fresh Producer"
    assert by_path[new_wav.resolve()].title == "Night Drive"
    assert by_path[new_wav.resolve()].source == DiscoverySource.LOCAL_UNTRACKED


def test_discover_online_tracks_dedup_exclude_owned_and_error_resilience() -> None:
    demo = create_demo_library()
    # Add an owned track that will appear in mocked Deezer response so we test exclude_owned
    demo.add_track(_mk_track("owned1", title="One More Time", artist="Daft Punk", bpm=123.0, key="8B"))

    def fake_get(url: str, _timeout: float) -> dict:
        if "api.deezer.com/search/artist" in url:
            return {"data": [{"id": 27, "name": "Daft Punk"}]}
        if "api.deezer.com/artist/27/related" in url:
            return {"data": [{"id": 99, "name": "Justice"}]}
        if "api.deezer.com/artist/99/top" in url:
            return {
                "data": [
                    {
                        "id": 5001,
                        "title": "D.A.N.C.E.",
                        "artist": {"name": "Justice"},
                        "album": {"title": "Cross", "cover_medium": "https://img.example/cross.jpg"},
                        "bpm": 113,
                        "duration": 242,
                        "preview": "https://cdn.example/dance.mp3",
                        "link": "https://www.deezer.com/track/5001",
                    }
                ]
            }
        if "api.deezer.com/search?q=" in url:
            return {
                "data": [
                    {
                        "id": 1001,
                        "title": "One More Time",
                        "artist": {"name": "Daft Punk"},
                        "album": {"title": "Discovery"},
                        "bpm": 123,
                        "duration": 320,
                        "preview": "https://cdn.example/omt.mp3",
                        "link": "https://www.deezer.com/track/1001",
                    },
                    {
                        "id": 1002,
                        "title": "Digital Love",
                        "artist": {"name": "Daft Punk"},
                        "album": {"title": "Discovery"},
                        "bpm": 125,
                        "duration": 300,
                        "preview": "https://cdn.example/dl.mp3",
                        "link": "https://www.deezer.com/track/1002",
                    },
                ]
            }
        if "itunes.apple.com/search" in url:
            return {
                "resultCount": 2,
                "results": [
                    {
                        "trackId": 9001,
                        "trackName": "Digital Love",
                        "artistName": "Daft Punk",
                        "collectionName": "Discovery",
                        "primaryGenreName": "Electronic",
                        "trackTimeMillis": 301000,
                        "previewUrl": "https://audio.itunes.example/dl.m4a",
                        "artworkUrl100": "https://img.itunes.example/dl.jpg",
                        "trackViewUrl": "https://music.apple.com/track/9001",
                    },
                    {
                        "trackId": 9002,
                        "trackName": "Music Sounds Better With You",
                        "artistName": "Stardust",
                        "collectionName": "Single",
                        "primaryGenreName": "French House",
                        "trackTimeMillis": 402000,
                        "previewUrl": "https://audio.itunes.example/msbwy.m4a",
                        "trackViewUrl": "https://music.apple.com/track/9002",
                    },
                ],
            }
        return {}

    tracks, warnings = discover_online_tracks(
        query="French House",
        seed_artist="Daft Punk",
        target_bpm=124.0,
        existing_library=demo,
        exclude_owned=True,
        http_get_json=fake_get,
    )
    assert warnings == []
    titles = [t.title for t in tracks]
    # Owned "One More Time" excluded; duplicate "Digital Love" merged keeping Deezer BPM + iTunes Genre
    assert "One More Time" not in titles
    assert titles.count("Digital Love") == 1
    assert "D.A.N.C.E." in titles
    assert "Music Sounds Better With You" in titles

    dl = next(t for t in tracks if t.title == "Digital Love")
    assert dl.bpm == 125.0
    assert dl.genre == "Electronic"
    links = dl.buy_links()
    assert "beatport.com" in links["beatport"]
    assert "bandcamp.com" in links["bandcamp"]

    # Partial failure resilience (Deezer throws, iTunes still returns results + 1 warning)
    def flaky_get(url: str, _timeout: float) -> dict:
        if "api.deezer.com" in url:
            raise OSError("timeout")
        return fake_get(url, _timeout)

    partial_tracks, partial_warns = discover_online_tracks(
        query="Daft Punk", http_get_json=flaky_get
    )
    assert len(partial_tracks) == 2
    assert len(partial_warns) == 1
    assert "Deezer discovery error" in partial_warns[0]


def test_crate_wishlist_roundtrip_and_exports(tmp_path: Path) -> None:
    links = build_store_search_links("Moderat", "Bad Kingdom")
    assert "Moderat" in links["beatport"]

    crate = CrateWishlist(name="Weekend Digging")
    t1 = DiscoveredTrack(
        id="deezer_1",
        title="Bad Kingdom",
        artist="Moderat",
        bpm=126.0,
        musical_key="6A",
        source=DiscoverySource.DEEZER,
        reason="Similar vibe",
        match_score=88.0,
        store_url="https://www.deezer.com/track/1",
    )
    assert crate.add_item(t1) is True
    # Duplicate ignored
    assert crate.add_item(DiscoveredTrack(id="itunes_99", title="Bad Kingdom", artist="Moderat")) is False
    assert len(crate.items) == 1

    json_path = tmp_path / "crate.json"
    crate.save_json(json_path)
    loaded = CrateWishlist.load_json(json_path)
    assert loaded.name == "Weekend Digging"
    assert len(loaded.items) == 1
    assert loaded.items[0].title == "Bad Kingdom"

    md = loaded.export_markdown()
    assert "# Weekend Digging" in md
    assert "Bad Kingdom" in md
    assert "beatport.com" in md

    csv_text = loaded.export_csv()
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert len(rows) == 2
    assert rows[1][0] == "Moderat"
    assert rows[1][1] == "Bad Kingdom"

    assert loaded.remove_item("deezer_1") is True
    assert len(loaded.items) == 0

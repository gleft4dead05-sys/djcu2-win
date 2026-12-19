"""Cross-platform macOS Apple Silicon (arm64) port verification tests for unified DJCU2-Win."""

from __future__ import annotations

import ast
from pathlib import Path
import plistlib
import re
import sys
import tomllib
import xml.etree.ElementTree as ET

import pytest

import djcu2
import djcu2.adapters.base as adapter_base
from djcu2.adapters import get_adapter
from djcu2.adapters.serato import SeratoAdapter, decode_serato_path, encode_serato_path
from djcu2.adapters.traktor_nml import (
    TraktorNMLAdapter,
    path_to_traktor_location,
    traktor_location_to_path,
)
from djcu2.core.backup import default_backup_root
from djcu2.core.model import ConversionOptions, FormatId, Library, Track
from djcu2.core.translate import file_uri_to_path, path_to_file_uri
from djcu2.core.updater import (
    DEFAULT_GITHUB_REPO,
    UpdateAsset,
    default_update_settings_path,
    select_preferred_asset,
    select_preferred_macos_asset,
)
from djcu2.core.usb import (
    detect_usb_drives,
    inspect_usb_target,
    parse_diskutil_plist,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_diskutil_plist(
    *,
    volume_name: str,
    fs_name: str,
    fs_type: str,
    mount_point: str,
    removable: bool = True,
    internal: bool = False,
    bus_protocol: str = "USB",
    total_size: int = 64 * 1024**3,
    free_space: int = 32 * 1024**3,
    apfs_container_free: int | None = None,
) -> bytes:
    payload: dict[str, object] = {
        "VolumeName": volume_name,
        "FilesystemName": fs_name,
        "FilesystemType": fs_type,
        "MountPoint": mount_point,
        "RemovableMediaOrExternalDevice": removable,
        "Removable": removable,
        "Ejectable": removable,
        "Internal": internal,
        "BusProtocol": bus_protocol,
        "TotalSize": total_size,
        "FreeSpace": free_space,
    }
    if apfs_container_free is not None:
        payload["APFSContainerFree"] = apfs_container_free
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML)


# ---------------------------------------------------------------------------
# 1. diskutil plist parsing & USB filesystem warnings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fs_name", "fs_type", "expected_fs", "expect_warning_tokens"),
    [
        ("MS-DOS FAT32", "msdos", "FAT32", ()),
        ("ExFAT", "exfat", "exFAT", ()),
        ("Journaled HFS+", "hfs", "HFS+", ()),
        ("APFS", "apfs", "APFS", ("APFS", "Disk Utility")),
        ("NTFS", "ntfs", "NTFS", ("NTFS", "read-only", "CDJ")),
    ],
)
def test_parse_diskutil_plist_and_filesystem_warnings(
    tmp_path: Path,
    fs_name: str,
    fs_type: str,
    expected_fs: str,
    expect_warning_tokens: tuple[str, ...],
) -> None:
    vol_dir = tmp_path / "DJ_USB"
    vol_dir.mkdir()
    plist_bytes = _make_diskutil_plist(
        volume_name="DJ_USB",
        fs_name=fs_name,
        fs_type=fs_type,
        mount_point=f"/Volumes/{vol_dir.name}",
        removable=True,
        internal=False,
        bus_protocol="USB",
        total_size=128 * 1024**3,
        free_space=64 * 1024**3,
        apfs_container_free=(50 * 1024**3 if expected_fs == "APFS" else None),
    )

    parsed = parse_diskutil_plist(plist_bytes)
    assert parsed["label"] == "DJ_USB"
    assert parsed["filesystem"] == expected_fs
    assert parsed["drive_type"] == "removable"
    assert parsed["mount_point"] == "/Volumes/DJ_USB"
    assert parsed["total_bytes"] == 128 * 1024**3
    expected_free = 50 * 1024**3 if expected_fs == "APFS" else 64 * 1024**3
    assert parsed["free_bytes"] == expected_free

    info = inspect_usb_target(
        str(vol_dir), platform="darwin", diskutil_runner=lambda _mp: plist_bytes
    )
    assert info.label == "DJ_USB"
    assert info.filesystem == expected_fs
    assert info.drive_type == "removable"

    if expect_warning_tokens:
        assert info.warnings, f"Expected warning for {expected_fs}"
        joined = " ".join(info.warnings).lower()
        for token in expect_warning_tokens:
            assert token.lower() in joined, f"Missing {token!r} in warnings: {info.warnings}"
    else:
        assert info.warnings == []


def test_detect_usb_drives_skips_boot_volume_and_hidden_entries(tmp_path: Path) -> None:
    tmp_volumes = tmp_path / "Volumes"
    tmp_volumes.mkdir()

    boot_vol = tmp_volumes / "Macintosh HD"
    boot_vol.mkdir()
    (tmp_volumes / ".Spotlight-V100").mkdir()
    (tmp_volumes / "README.txt").write_text("not a volume", encoding="utf-8")

    usb_rb = tmp_volumes / "CDJ_FAT32"
    (usb_rb / "PIONEER" / "rekordbox").mkdir(parents=True)
    (usb_rb / "PIONEER" / "rekordbox" / "export.pdb").write_bytes(b"pdb")

    usb_eng = tmp_volumes / "PRIME_EXFAT"
    (usb_eng / "Engine Library" / "Database2").mkdir(parents=True)
    (usb_eng / "Engine Library" / "Database2" / "m.db").write_bytes(b"sqlite")

    def fake_diskutil(mount_point: str) -> bytes | None:
        name = Path(mount_point).name
        if name == "Macintosh HD":
            return _make_diskutil_plist(
                volume_name="Macintosh HD",
                fs_name="APFS",
                fs_type="apfs",
                mount_point="/",
                removable=False,
                internal=True,
                bus_protocol="Apple Fabric",
            )
        if name == "CDJ_FAT32":
            return _make_diskutil_plist(
                volume_name="CDJ_FAT32",
                fs_name="MS-DOS FAT32",
                fs_type="msdos",
                mount_point="/Volumes/CDJ_FAT32",
                removable=True,
                internal=False,
                bus_protocol="USB",
            )
        if name == "PRIME_EXFAT":
            return _make_diskutil_plist(
                volume_name="PRIME_EXFAT",
                fs_name="ExFAT",
                fs_type="exfat",
                mount_point="/Volumes/PRIME_EXFAT",
                removable=True,
                internal=False,
                bus_protocol="USB",
            )
        return None

    drives = detect_usb_drives(
        platform="darwin", volumes_root=tmp_volumes, diskutil_runner=fake_diskutil
    )
    labels = [d.label for d in drives]
    assert labels == ["CDJ_FAT32", "PRIME_EXFAT"]
    assert drives[0].filesystem == "FAT32"
    assert drives[0].has_rekordbox is True
    assert drives[0].has_engine_dj is False
    assert drives[1].filesystem == "exFAT"
    assert drives[1].has_engine_dj is True
    assert drives[1].has_rekordbox is False


# ---------------------------------------------------------------------------
# 2. macOS Application Support paths & updater asset selection
# ---------------------------------------------------------------------------


def test_macos_application_support_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DJCU2_BACKUP_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    fake_home = tmp_path / "dj_home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    backup_root = default_backup_root()
    settings_path = default_update_settings_path()

    assert backup_root == fake_home / "Library" / "Application Support" / "DJCU2-Win" / "backups"
    assert (
        settings_path
        == fake_home / "Library" / "Application Support" / "DJCU2-Win" / "update_settings.json"
    )
    assert djcu2.__app_name__ == "DJCU2-Win"
    assert DEFAULT_GITHUB_REPO == "gleft4dead05-sys/djcu2-win"


def test_select_preferred_macos_asset_prefers_arm64_dmg() -> None:
    assets = [
        UpdateAsset(
            name="DJCU2-Win-v2.4.0-macos-arm64.dmg.sha256",
            download_url="https://example.invalid/arm64.dmg.sha256",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.4.0-win-x64.zip",
            download_url="https://example.invalid/win.zip",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.4.0-linux-x64.tar.gz",
            download_url="https://example.invalid/linux.tar.gz",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.4.0-macos-x86_64.dmg",
            download_url="https://example.invalid/x86_64.dmg",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.4.0-macos-arm64.zip",
            download_url="https://example.invalid/arm64.zip",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.4.0-macos-arm64.dmg",
            download_url="https://example.invalid/arm64.dmg",
        ),
        UpdateAsset(
            name="SHA256SUMS.asc",
            download_url="https://example.invalid/SHA256SUMS.asc",
        ),
    ]
    preferred = select_preferred_macos_asset(assets)
    assert preferred is not None
    assert preferred.name == "DJCU2-Win-v2.4.0-macos-arm64.dmg"

    assert select_preferred_asset(assets, platform="darwin") == preferred
    linux_pick = select_preferred_asset(assets, platform="linux")
    assert linux_pick is not None and linux_pick.name == "DJCU2-Win-v2.4.0-linux-x64.tar.gz"
    win_pick = select_preferred_asset(assets, platform="win32")
    assert win_pick is not None and win_pick.name == "DJCU2-Win-v2.4.0-win-x64.zip"


# ---------------------------------------------------------------------------
# 3. macOS POSIX file:// URI, Serato & Traktor NML Macintosh HD round-trips
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("posix_path", "expected_uri"),
    [
        (
            "/Users/dj/Music/Track #1.mp3",
            "file://localhost/Users/dj/Music/Track%20%231.mp3",
        ),
        (
            "/Volumes/DJ USB/Contents/track.mp3",
            "file://localhost/Volumes/DJ%20USB/Contents/track.mp3",
        ),
    ],
)
def test_macos_file_uri_roundtrip(posix_path: str, expected_uri: str) -> None:
    uri = path_to_file_uri(posix_path)
    assert uri == expected_uri
    assert file_uri_to_path(uri) == posix_path


def test_serato_macos_and_volume_path_encoding() -> None:
    serato_usb = Path("/Volumes/DJ_USB/_Serato_")
    assert encode_serato_path("/Users/dj/Music/Track.mp3", serato_usb) == "Users/dj/Music/Track.mp3"
    assert decode_serato_path("Users/dj/Music/Track.mp3", serato_usb) == "/Users/dj/Music/Track.mp3"

    assert encode_serato_path("/Volumes/DJ_USB/CrateAudio/Track.mp3", serato_usb) == "CrateAudio/Track.mp3"
    assert decode_serato_path("CrateAudio/Track.mp3", serato_usb) == "/Volumes/DJ_USB/CrateAudio/Track.mp3"

    assert encode_serato_path(r"C:\Music\Track.mp3", serato_usb) == r"C:\Music\Track.mp3"
    assert decode_serato_path(r"C:\Music\Track.mp3", serato_usb) == r"C:\Music\Track.mp3"

    assert encode_serato_path("/home/dj/Music/Track.mp3", None) == "home/dj/Music/Track.mp3"
    assert decode_serato_path("home/dj/Music/Track.mp3", None) == "/home/dj/Music/Track.mp3"


def test_traktor_nml_macos_macintosh_hd_and_volume_roundtrip(tmp_path: Path) -> None:
    boot_path = "/Users/dj/Music/Club Track.mp3"
    vol, dir_attr, fname = path_to_traktor_location(boot_path)
    assert vol == "Macintosh HD"
    assert dir_attr == "/:Users/:dj/:Music/:"
    assert fname == "Club Track.mp3"
    assert traktor_location_to_path(vol, dir_attr, fname) == boot_path

    usb_path = "/Volumes/DJ USB/Contents/Set Track.aiff"
    u_vol, u_dir, u_fname = path_to_traktor_location(usb_path)
    assert u_vol == "DJ USB"
    assert u_dir == "/:Contents/:"
    assert u_fname == "Set Track.aiff"
    assert traktor_location_to_path(u_vol, u_dir, u_fname) == usb_path

    lib = Library(source_format=FormatId.TRAKTOR_NML)
    lib.add_track(
        Track(
            track_id="1",
            file_path=boot_path,
            title="Club Track",
            artist="Mac DJ",
            bpm=126.0,
            musical_key="8A",
        )
    )
    lib.add_track(
        Track(
            track_id="2",
            file_path=usb_path,
            title="Set Track",
            artist="Mac DJ",
            bpm=128.0,
            musical_key="9A",
        )
    )
    nml_out = tmp_path / "collection.nml"
    adapter = TraktorNMLAdapter()
    result = adapter.write(lib, str(nml_out), ConversionOptions(create_backup=False))
    assert result.success is True

    root = ET.parse(nml_out).getroot()
    locations = [
        (loc.attrib.get("VOLUME"), loc.attrib.get("DIR"), loc.attrib.get("FILE"))
        for loc in root.findall(".//COLLECTION/ENTRY/LOCATION")
    ]
    assert ("Macintosh HD", "/:Users/:dj/:Music/:", "Club Track.mp3") in locations
    assert ("DJ USB", "/:Contents/:", "Set Track.aiff") in locations

    reloaded = adapter.read(str(nml_out))
    reloaded_paths = {t.file_path for t in reloaded.tracks.values()}
    assert boot_path in reloaded_paths
    assert usb_path in reloaded_paths


# ---------------------------------------------------------------------------
# 4. macOS adapter detect_default_paths() checks across all 8 DJ ecosystems
# ---------------------------------------------------------------------------


def test_macos_adapters_detect_default_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    for var in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "OneDrive", "XDG_DATA_HOME"):
        monkeypatch.delenv(var, raising=False)

    fake_home = tmp_path / "Users" / "dj"
    fake_volumes = tmp_path / "Volumes"
    fake_home.mkdir(parents=True)
    fake_volumes.mkdir(parents=True)

    # 1. Rekordbox XML
    rb_xml = fake_home / "Library" / "Pioneer" / "rekordbox7" / "rekordbox.xml"
    rb_xml.parent.mkdir(parents=True)
    rb_xml.write_text("<DJ_PLAYLISTS/>", encoding="utf-8")

    # 2. Rekordbox USB under /Volumes
    rb_usb = fake_volumes / "CDJ_STICK"
    (rb_usb / "PIONEER" / "rekordbox").mkdir(parents=True)
    (rb_usb / "PIONEER" / "rekordbox" / "export.pdb").write_bytes(b"pdb")

    # 3. Traktor NML
    traktor_nml = fake_home / "Documents" / "Native Instruments" / "Traktor 4.1.0" / "collection.nml"
    traktor_nml.parent.mkdir(parents=True)
    traktor_nml.write_text("<NML/>", encoding="utf-8")

    # 4. Serato (home + /Volumes)
    serato_home = fake_home / "Music" / "_Serato_"
    serato_home.mkdir(parents=True)
    serato_usb = fake_volumes / "SERATO_USB" / "_Serato_"
    serato_usb.mkdir(parents=True)

    # 5. VirtualDJ
    vdj_dir = fake_home / "Library" / "Application Support" / "VirtualDJ"
    vdj_dir.mkdir(parents=True)
    (vdj_dir / "database.xml").write_text("<VirtualDJ_Database/>", encoding="utf-8")

    # 6. Engine DJ (home + /Volumes)
    eng_home = fake_home / "Music" / "Engine Library"
    (eng_home / "Database2").mkdir(parents=True)
    (eng_home / "Database2" / "m.db").write_bytes(b"sqlite")
    eng_usb = fake_volumes / "PRIME_USB" / "Engine Library"
    (eng_usb / "Database2").mkdir(parents=True)
    (eng_usb / "Database2" / "m.db").write_bytes(b"sqlite")

    # 7. Algoriddim djay Pro
    djay_bundle = fake_home / "Music" / "djay" / "djay Media Library.djayMediaLibrary"
    djay_bundle.mkdir(parents=True)
    (djay_bundle / "MediaLibrary.db").write_bytes(b"sqlite")

    # 8. Apple Music / iTunes XML
    itunes_xml = fake_home / "Music" / "Music" / "Library.xml"
    itunes_xml.parent.mkdir(parents=True)
    itunes_xml.write_text("<plist/>", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(adapter_base, "DEFAULT_VOLUMES_ROOT", fake_volumes)
    monkeypatch.setattr(
        "djcu2.core.platform_paths.DEFAULT_MACOS_VOLUMES_ROOT", fake_volumes
    )

    assert str(rb_xml) in get_adapter(FormatId.REKORDBOX_XML).detect_default_paths()
    assert str(rb_usb) in get_adapter(FormatId.REKORDBOX_USB).detect_default_paths()
    assert str(traktor_nml) in get_adapter(FormatId.TRAKTOR_NML).detect_default_paths()

    serato_detected = get_adapter(FormatId.SERATO).detect_default_paths()
    assert str(serato_home) in serato_detected
    assert str(serato_usb) in serato_detected

    assert str(vdj_dir) in get_adapter(FormatId.VIRTUALDJ).detect_default_paths()

    eng_detected = get_adapter(FormatId.ENGINE_DJ).detect_default_paths()
    assert str(eng_home) in eng_detected
    assert str(eng_usb) in eng_detected

    djay_detected = get_adapter(FormatId.DJAY_PRO).detect_default_paths()
    assert str(djay_bundle) in djay_detected

    assert str(itunes_xml) in get_adapter(FormatId.ITUNES_XML).detect_default_paths()


# ---------------------------------------------------------------------------
# 5. Packaging, Apple Silicon arm64 icons, spec, build script, and CI checks
# ---------------------------------------------------------------------------


def test_macos_icons_icns_and_png_valid() -> None:
    icns_path = REPO_ROOT / "djcu2" / "assets" / "djcu2.icns"
    png_path = REPO_ROOT / "djcu2" / "assets" / "djcu2.png"

    assert icns_path.is_file(), f"Missing {icns_path}"
    assert png_path.is_file(), f"Missing {png_path}"

    icns_data = icns_path.read_bytes()
    assert icns_data.startswith(b"icns")
    for chunk_id in (b"ic07", b"ic08", b"ic09", b"ic10"):
        assert chunk_id in icns_data, f"Missing icon chunk {chunk_id!r} in djcu2.icns"

    png_data = png_path.read_bytes()
    assert png_data.startswith(b"\x89PNG\r\n\x1a\n")


def test_macos_arm64_spec_build_script_and_unified_ci_workflow() -> None:
    spec_path = REPO_ROOT / "packaging" / "djcu2_mac.spec"
    build_script = REPO_ROOT / "scripts" / "build_macos_arm64.sh"
    ci_workflow = REPO_ROOT / ".github" / "workflows" / "build.yml"

    assert spec_path.is_file()
    assert build_script.is_file()
    assert ci_workflow.is_file()

    assert b"\r" not in build_script.read_bytes(), "build_macos_arm64.sh must use LF endings"
    assert b"\r" not in ci_workflow.read_bytes(), "build.yml must use LF endings"

    spec_src = spec_path.read_text(encoding="utf-8")
    ast.parse(spec_src, filename=str(spec_path))
    assert 'TARGET_ARCH = "arm64"' in spec_src
    assert 'APP_NAME = "DJCU2-Win"' in spec_src
    assert f'APP_VERSION = "{djcu2.__version__}"' in spec_src
    assert "LSArchitecturePriority" in spec_src
    assert '["arm64"]' in spec_src

    script_src = build_script.read_text(encoding="utf-8")
    assert 'APP_NAME="DJCU2-Win"' in script_src
    assert f'APP_VERSION="{djcu2.__version__}"' in script_src
    assert "lipo -archs" in script_src
    assert "codesign" in script_src
    assert "hdiutil create" in script_src

    ci_src = ci_workflow.read_text(encoding="utf-8")
    assert "macos-15" in ci_src
    assert "ubuntu-latest" in ci_src
    assert "windows-latest" in ci_src
    assert "arm64" in ci_src
    assert "build_macos_arm64.sh" in ci_src
    assert "macos-arm64.dmg" in ci_src

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_data = pyproject["tool"]["setuptools"]["package-data"]["djcu2"]
    assert "assets/*.icns" in pkg_data


def test_no_unconditional_creationflags_in_djcu2_package() -> None:
    """Guard against unconditional creationflags= (raises ValueError on macOS/Linux)."""
    pkg_root = REPO_ROOT / "djcu2"
    unconditional_creationflags = re.compile(r"\bcreationflags\s*=")

    for py_file in sorted(pkg_root.rglob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        for lineno, line in enumerate(src.splitlines(), start=1):
            if unconditional_creationflags.search(line):
                pytest.fail(
                    f"Unconditional creationflags= in {py_file}:{lineno} "
                    f"(raises ValueError on macOS/Linux): {line.strip()}"
                )

"""Cross-platform unit tests for Linux & Windows platform paths, USB detection, updater, model, and loudness."""

from __future__ import annotations

import builtins
import os
from pathlib import Path
import sys

import pytest

from djcu2.core import loudness as loudness_mod
from djcu2.core.backup import default_backup_root
from djcu2.core.model import FormatId, Library, Track, canonicalize_path
from djcu2.core.platform_paths import (
    app_config_dir,
    app_data_dir,
    is_linux,
    is_windows,
    iter_mounted_volumes,
    parse_proc_mounts,
)
from djcu2.core.updater import (
    UpdateAsset,
    check_for_updates,
    default_update_settings_path,
    select_preferred_asset,
    select_preferred_windows_asset,
)
from djcu2.core.usb import (
    DRIVE_REMOVABLE,
    DualUSBOptions,
    DualUSBReport,
    DualUSBSyncEngine,
    DualUSBSyncMode,
    USBDriveInfo,
    _decode_udev_label,
    _linux_base_block_device,
    _linux_is_removable,
    _normalize_linux_fstype,
    _normalize_volume_root,
    detect_usb_drives,
    inspect_usb_target,
    is_cdj_compatible_filesystem,
)


# ---------------------------------------------------------------------------
# platform_paths, backup, and updater default directory tests
# ---------------------------------------------------------------------------


def test_platform_helpers_and_app_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_windows("win32") is True
    assert is_windows("linux") is False
    assert is_linux("linux") is True
    assert is_linux("linux2") is True
    assert is_linux("win32") is False

    fake_home = tmp_path / "home" / "dj"

    # Windows with LOCALAPPDATA set and fallback
    win_local = tmp_path / "AppDataLocal"
    assert (
        app_data_dir(platform="win32", env={"LOCALAPPDATA": str(win_local)}, home=fake_home)
        == win_local / "DJCU2-Win"
    )
    assert (
        app_config_dir(platform="win32", env={"LOCALAPPDATA": str(win_local)}, home=fake_home)
        == win_local / "DJCU2-Win"
    )
    assert (
        app_data_dir(platform="win32", env={}, home=fake_home)
        == fake_home / "AppData" / "Local" / "DJCU2-Win"
    )
    assert (
        app_config_dir(platform="win32", env={}, home=fake_home)
        == fake_home / "AppData" / "Local" / "DJCU2-Win"
    )

    # Linux with XDG_DATA_HOME / XDG_CONFIG_HOME set
    xdg_data = tmp_path / "xdg_data"
    xdg_cfg = tmp_path / "xdg_cfg"
    assert (
        app_data_dir(platform="linux", env={"XDG_DATA_HOME": str(xdg_data)}, home=fake_home)
        == xdg_data / "djcu2-win"
    )
    assert (
        app_config_dir(platform="linux", env={"XDG_CONFIG_HOME": str(xdg_cfg)}, home=fake_home)
        == xdg_cfg / "djcu2-win"
    )

    # Linux XDG defaults when env vars are unset
    assert (
        app_data_dir(platform="linux", env={}, home=fake_home)
        == fake_home / ".local" / "share" / "djcu2-win"
    )
    assert (
        app_config_dir(platform="linux", env={}, home=fake_home)
        == fake_home / ".config" / "djcu2-win"
    )

    # default_backup_root and default_update_settings_path follow sys.platform + XDG env
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    assert default_backup_root() == xdg_data / "djcu2-win" / "backups"
    assert default_update_settings_path() == xdg_cfg / "djcu2-win" / "update_settings.json"

    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    assert default_backup_root() == fake_home / ".local" / "share" / "djcu2-win" / "backups"
    assert default_update_settings_path() == fake_home / ".config" / "djcu2-win" / "update_settings.json"

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(win_local))
    assert default_backup_root() == win_local / "DJCU2-Win" / "backups"
    assert default_update_settings_path() == win_local / "DJCU2-Win" / "update_settings.json"


# ---------------------------------------------------------------------------
# /proc/mounts parsing and iter_mounted_volumes tests
# ---------------------------------------------------------------------------


def test_parse_proc_mounts_and_unescaping() -> None:
    sample = "\n".join(
        [
            "# comment line",
            "",
            "proc /proc proc rw,nosuid,nodev,noexec,relatime 0 0",
            r"/dev/sdb1 /media/dj/MY\040DJ\040USB vfat rw,relatime 0 0",
            r"/dev/sdc1 /run/media/dj/Tab\011Name\134Dir\012End exfat rw 0 0",
            r"/dev/sdd1 /mnt/Literal\134040Backslash ext4 rw 0 0",
            "incomplete_line_only_two_cols /mnt/bad",
        ]
    )
    parsed = parse_proc_mounts(sample)
    assert parsed == [
        ("proc", "/proc", "proc"),
        ("/dev/sdb1", "/media/dj/MY DJ USB", "vfat"),
        ("/dev/sdc1", "/run/media/dj/Tab\tName\\Dir\nEnd", "exfat"),
        ("/dev/sdd1", r"/mnt/Literal\040Backslash", "ext4"),
    ]


def test_iter_mounted_volumes_linux_filters_virtual_and_system_mounts(tmp_path: Path) -> None:
    fake_mounts = tmp_path / "proc_mounts"
    fake_mounts.write_text(
        "\n".join(
            [
                "sysfs /sys sysfs rw 0 0",
                "proc /proc proc rw 0 0",
                "udev /dev devtmpfs rw 0 0",
                "tmpfs /run tmpfs rw 0 0",
                "tmpfs /run/user/1000 tmpfs rw 0 0",
                "/dev/nvme0n1p2 / ext4 rw 0 0",
                "/dev/nvme0n1p1 /boot/efi vfat rw 0 0",
                "/dev/nvme0n1p3 /home ext4 rw 0 0",
                "/dev/nvme0n1p4 /var ext4 rw 0 0",
                "/dev/loop0 /snap/core22/100 squashfs ro 0 0",
                "portal /run/user/1000/doc fuse.portal rw 0 0",
                r"/dev/sdb1 /media/dj/CDJ\040STICK vfat rw 0 0",
                "/dev/sdc1 /run/media/dj/ENGINE_EXFAT exfat rw 0 0",
                # Duplicate mount entry should be deduplicated cleanly
                r"/dev/sdb1 /media/dj/CDJ\040STICK vfat rw 0 0",
                "/dev/sdd1 /mnt/gig_drive ext4 rw 0 0",
            ]
        ),
        encoding="utf-8",
    )

    vols = iter_mounted_volumes(platform="linux", proc_mounts_path=fake_mounts)
    posix_vols = [v.as_posix() for v in vols]
    assert "/media/dj/CDJ STICK" in posix_vols
    assert "/run/media/dj/ENGINE_EXFAT" in posix_vols
    assert "/mnt/gig_drive" in posix_vols
    # Deduplicated
    assert posix_vols.count("/media/dj/CDJ STICK") == 1
    # System and pseudo mounts excluded
    for excluded in ("/", "/boot/efi", "/home", "/var", "/proc", "/sys", "/dev", "/run", "/snap/core22/100"):
        assert excluded not in posix_vols


# ---------------------------------------------------------------------------
# Linux USB detection, inspection, block device & CDJ compatibility tests
# ---------------------------------------------------------------------------


def test_linux_block_device_and_fstype_normalization() -> None:
    assert _linux_base_block_device("/dev/sdb1") == "sdb"
    assert _linux_base_block_device("/dev/sdab12") == "sdab"
    assert _linux_base_block_device("/dev/sdb") == "sdb"
    assert _linux_base_block_device("/dev/nvme0n1p1") == "nvme0n1"
    assert _linux_base_block_device("/dev/mmcblk0p1") == "mmcblk0"
    assert _linux_base_block_device("/dev/loop0p1") == "loop0"
    assert _linux_base_block_device("tmpfs") is None

    assert _normalize_linux_fstype("vfat") == "FAT32"
    assert _normalize_linux_fstype("msdos") == "FAT32"
    assert _normalize_linux_fstype("exfat") == "exFAT"
    assert _normalize_linux_fstype("ntfs3") == "NTFS"
    assert _normalize_linux_fstype("fuseblk") == "NTFS"
    assert _normalize_linux_fstype("hfsplus") == "HFS+"
    assert _normalize_linux_fstype("ext4") == "EXT4"
    assert _normalize_linux_fstype("btrfs") == "BTRFS"
    assert _normalize_linux_fstype("xfs") == "XFS"

    assert is_cdj_compatible_filesystem("FAT32") is True
    assert is_cdj_compatible_filesystem("FAT") is True
    assert is_cdj_compatible_filesystem("exFAT") is True
    assert is_cdj_compatible_filesystem("HFS+") is True
    assert is_cdj_compatible_filesystem("NTFS") is False
    assert is_cdj_compatible_filesystem("EXT4") is False
    assert is_cdj_compatible_filesystem("BTRFS") is False
    assert is_cdj_compatible_filesystem("XFS") is False


def test_linux_usb_detect_and_inspect_with_fake_sysfs(tmp_path: Path) -> None:
    # Build real temporary mountpoint directories containing Rekordbox & Engine DBs
    usb_vfat = tmp_path / "mnt_vfat" / "DJ USB"
    usb_exfat = tmp_path / "mnt_exfat" / "DENON_EXFAT"
    usb_ext4 = tmp_path / "mnt_ext4" / "LINUX_STICK"
    fixed_drive = tmp_path / "mnt_fixed" / "DATA_DISK"

    (usb_vfat / "PIONEER" / "rekordbox").mkdir(parents=True)
    (usb_vfat / "PIONEER" / "rekordbox" / "export.pdb").write_bytes(b"PDB")
    (usb_exfat / "Engine Library" / "Database2").mkdir(parents=True)
    (usb_exfat / "Engine Library" / "Database2" / "m.db").write_bytes(b"SQLITE")
    usb_ext4.mkdir(parents=True)
    fixed_drive.mkdir(parents=True)

    # Encode spaces as \040 for /proc/mounts format
    def _esc(p: Path) -> str:
        return p.as_posix().replace(" ", r"\040")

    proc_mounts = tmp_path / "proc_mounts"
    proc_mounts.write_text(
        "\n".join(
            [
                "/dev/nvme0n1p2 / ext4 rw 0 0",
                f"/dev/sda1 {_esc(fixed_drive)} ext4 rw 0 0",
                f"/dev/sdb1 {_esc(usb_vfat)} vfat rw 0 0",
                f"/dev/mmcblk0p1 {_esc(usb_exfat)} exfat rw 0 0",
                f"/dev/sdc1 {_esc(usb_ext4)} ext4 rw 0 0",
                r"/dev/sdd1 /media/dj/VIRTUAL\040HFS hfsplus rw 0 0",
            ]
        ),
        encoding="utf-8",
    )

    sys_block = tmp_path / "sys_block"
    for dev, rem_val in (
        ("sda", "0"),
        ("sdb", "1"),
        ("mmcblk0", "1"),
        ("sdc", "1"),
        ("sdd", "0"),  # mounted under /media/, so still detected as removable
    ):
        d = sys_block / dev
        d.mkdir(parents=True)
        (d / "removable").write_text(f"{rem_val}\n", encoding="utf-8")

    by_label = tmp_path / "by_label"
    by_label.mkdir()
    # Try creating a symlink when OS permits; fall back to label target file in test dir
    label_entries = {
        "CDJ_PRO": "../../sdb1",
        "PRIME_EXFAT": "../../mmcblk0p1",
    }
    for lname, target in label_entries.items():
        lpath = by_label / lname
        try:
            os.symlink(target, lpath)
        except OSError:
            lpath.write_text(target, encoding="utf-8")

    # Verify udev hex escape decoding (e.g. Linux /dev/disk/by-label/CDJ\x20PRO)
    assert _decode_udev_label(r"CDJ\x20PRO") == "CDJ PRO"

    drives = detect_usb_drives(
        platform="linux",
        proc_mounts_path=proc_mounts,
        sys_block_dir=sys_block,
        by_label_dir=by_label,
    )
    by_fs = {d.filesystem: d for d in drives}
    assert set(by_fs.keys()) == {"FAT32", "exFAT", "EXT4", "HFS+"}
    # Fixed internal disk (/dev/sda1 with removable=0 outside /media) excluded
    assert all(d.label != "DATA_DISK" for d in drives)

    fat = by_fs["FAT32"]
    assert fat.label == "CDJ_PRO"
    assert fat.drive_type == "removable"
    assert fat.has_rekordbox is True
    assert fat.has_engine_dj is False
    assert fat.is_cdj_compatible is True
    assert fat.warnings == []

    exfat = by_fs["exFAT"]
    assert exfat.label == "PRIME_EXFAT"
    assert exfat.drive_type == "removable"
    assert exfat.has_engine_dj is True
    assert exfat.is_cdj_compatible is True
    assert exfat.warnings == []

    ext4 = by_fs["EXT4"]
    assert ext4.label == "LINUX_STICK"  # mountpoint basename fallback
    assert ext4.drive_type == "removable"
    assert ext4.is_cdj_compatible is False
    assert any("EXT4" in w and "FAT32" in w for w in ext4.warnings)

    hfs = by_fs["HFS+"]
    assert hfs.root_path == "/media/dj/VIRTUAL HFS"
    assert hfs.label == "VIRTUAL HFS"
    assert hfs.drive_type == "removable"
    assert hfs.is_cdj_compatible is True
    assert hfs.warnings == []

    # Subdirectory inspection resolves nearest mountpoint without appending "\"
    sub_root = _normalize_volume_root(
        "/media/dj/VIRTUAL HFS/Contents/Artist/Track.mp3",
        platform="linux",
        proc_mounts_path=proc_mounts,
    )
    assert sub_root == "/media/dj/VIRTUAL HFS"
    assert "\\" not in sub_root

    # inspect_usb_target on fixed drive reports drive_type="fixed" and EXT4 warning
    fixed_info = inspect_usb_target(
        str(fixed_drive),
        platform="linux",
        proc_mounts_path=proc_mounts,
        sys_block_dir=sys_block,
        by_label_dir=by_label,
    )
    assert fixed_info.drive_type == "fixed"
    assert fixed_info.filesystem == "EXT4"
    assert fixed_info.is_cdj_compatible is False
    assert any("EXT4" in w for w in fixed_info.warnings)


def test_linux_usb_bus_symlink_removable_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # USB SSDs often report removable=0 in sysfs but sit under a /usb bus symlink
    sys_block = tmp_path / "sys_block"
    dev_dir = sys_block / "sde"
    dev_dir.mkdir(parents=True)
    (dev_dir / "removable").write_text("0\n", encoding="utf-8")

    monkeypatch.setattr(
        "djcu2.core.usb.os.path.realpath",
        lambda p: "/sys/devices/pci0000:00/0000:00:14.0/usb2/2-1/2-1:1.0/host0/target0:0:0/0:0:0:0/block/sde",
    )
    assert _linux_is_removable("/dev/sde1", "/mnt/usb_ssd", sys_block_dir=sys_block) is True


def test_inspect_usb_target_forwards_explicit_win32_platform_on_linux_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    seen_roots: list[str] = []

    def _fake_drive_type(vol_root: str) -> int:
        seen_roots.append(vol_root)
        return DRIVE_REMOVABLE

    monkeypatch.setattr("djcu2.core.usb._win32_get_drive_type", _fake_drive_type)
    monkeypatch.setattr("djcu2.core.usb._win32_get_volume_info", lambda r: ("WIN_USB", "FAT32"))

    info = inspect_usb_target("E:\\SubDir", platform="win32")
    assert seen_roots == ["E:\\"]
    assert info.label == "WIN_USB"
    assert info.filesystem == "FAT32"
    assert info.drive_type == "removable"
    assert info.is_cdj_compatible is True


def test_sync_audio_pool_decodes_posix_and_windows_file_uris(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) POSIX file:// URI must decode to '/home/dj/Music/Track One.mp3' without backslash corruption
    seen_posix_paths: list[str] = []

    def _fake_is_file(self: Path) -> bool:
        seen_posix_paths.append(self.as_posix())
        return False

    monkeypatch.setattr(Path, "is_file", _fake_is_file)

    posix_lib = Library(source_format=FormatId.REKORDBOX_XML)
    posix_lib.add_track(
        Track(
            track_id="p1",
            file_path="file://localhost/home/dj/Music/Track%20One.mp3",
            title="POSIX URI Track",
        )
    )
    usb_root = tmp_path / "usb"
    dummy_info = USBDriveInfo(
        root_path=str(usb_root),
        label="USB",
        filesystem="FAT32",
        drive_type="removable",
        total_bytes=1000,
        free_bytes=1000,
        has_rekordbox=False,
        has_engine_dj=False,
    )
    report = DualUSBReport(
        usb_root=str(usb_root),
        mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
        drive_info=dummy_info,
        started_at="2026-01-01T00:00:00Z",
        finished_at="2026-01-01T00:00:00Z",
    )
    DualUSBSyncEngine()._sync_audio_pool(
        library=posix_lib,
        usb_root=usb_root,
        options=DualUSBOptions(),
        report=report,
        manifest_audio={},
    )
    assert "/home/dj/Music/Track One.mp3" in seen_posix_paths

    # 2) Real local audio file referenced via file:// URI copies cleanly
    monkeypatch.undo()
    src_mp3 = tmp_path / "music" / "Track One.mp3"
    src_mp3.parent.mkdir(parents=True)
    src_mp3.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 413)
    real_uri = src_mp3.as_uri()

    real_lib = Library(source_format=FormatId.REKORDBOX_XML)
    real_lib.add_track(
        Track(
            track_id="r1",
            file_path=real_uri,
            title="Real URI Track",
            artist="DJ",
            album="Set",
        )
    )
    report2 = DualUSBReport(
        usb_root=str(usb_root),
        mode=DualUSBSyncMode.DUAL_FROM_SOURCE,
        drive_info=dummy_info,
        started_at="2026-01-01T00:00:00Z",
        finished_at="2026-01-01T00:00:00Z",
    )
    DualUSBSyncEngine()._sync_audio_pool(
        library=real_lib,
        usb_root=usb_root,
        options=DualUSBOptions(),
        report=report2,
        manifest_audio={},
    )
    assert report2.audio_files_copied == 1
    assert report2.audio_files_missing == 0
    assert Path(real_lib.tracks["r1"].file_path).is_file()


# ---------------------------------------------------------------------------
# Updater select_preferred_asset tests
# ---------------------------------------------------------------------------


def test_select_preferred_asset_linux_vs_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    assets = [
        UpdateAsset(
            name="DJCU2-Win-v2.3.0-Setup.exe",
            download_url="https://example.com/DJCU2-Win-v2.3.0-Setup.exe",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.3.0-win-x64.zip",
            download_url="https://example.com/DJCU2-Win-v2.3.0-win-x64.zip",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.3.0-linux-x86_64.tar.gz",
            download_url="https://example.com/DJCU2-Win-v2.3.0-linux-x86_64.tar.gz",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.3.0-linux-arm64.tar.gz",
            download_url="https://example.com/DJCU2-Win-v2.3.0-linux-arm64.tar.gz",
        ),
        UpdateAsset(
            name="DJCU2-Win-v2.3.0-linux-x86_64.tar.gz.sha256",
            download_url="https://example.com/DJCU2-Win-v2.3.0-linux-x86_64.tar.gz.sha256",
        ),
    ]

    linux_best = select_preferred_asset(assets, platform="linux")
    assert linux_best is not None
    assert linux_best.name == "DJCU2-Win-v2.3.0-linux-x86_64.tar.gz"

    win_best = select_preferred_asset(assets, platform="win32")
    assert win_best is not None
    assert win_best.name == "DJCU2-Win-v2.3.0-win-x64.zip"

    # AppImage ranking on Linux
    appimage_assets = [
        UpdateAsset(name="DJCU2-Win-v2.3.0-win-x64.zip", download_url="https://example.com/w.zip"),
        UpdateAsset(
            name="DJCU2-Win-v2.3.0-linux-x64.AppImage",
            download_url="https://example.com/app.AppImage",
        ),
    ]
    assert select_preferred_asset(appimage_assets, platform="linux").name == "DJCU2-Win-v2.3.0-linux-x64.AppImage"

    # Generic fallback rankings on Linux: any linux archive -> .tar.gz -> .zip -> other
    fallback_assets = [
        UpdateAsset(name="DJCU2-Win-v2.3.0-Setup.exe", download_url="https://example.com/s.exe"),
        UpdateAsset(name="DJCU2-Win-v2.3.0-portable.zip", download_url="https://example.com/p.zip"),
        UpdateAsset(name="DJCU2-Win-v2.3.0-src.tar.gz", download_url="https://example.com/src.tar.gz"),
    ]
    assert select_preferred_asset(fallback_assets, platform="linux").name == "DJCU2-Win-v2.3.0-src.tar.gz"

    # Backwards-compatible select_preferred_windows_asset stays Windows-focused even on Linux
    monkeypatch.setattr(sys, "platform", "linux")
    assert select_preferred_windows_asset(assets).name == "DJCU2-Win-v2.3.0-win-x64.zip"

    # check_for_updates uses select_preferred_asset automatically for current platform
    def fake_get(url: str, timeout: float):
        return {
            "tag_name": "v2.3.0",
            "name": "v2.3.0",
            "body": "Linux + Windows release",
            "html_url": "https://github.com/gleft4dead05-sys/djcu2-win/releases/tag/v2.3.0",
            "assets": [
                {
                    "name": "DJCU2-Win-v2.3.0-win-x64.zip",
                    "browser_download_url": "https://example.com/DJCU2-Win-v2.3.0-win-x64.zip",
                },
                {
                    "name": "DJCU2-Win-v2.3.0-linux-x86_64.tar.gz",
                    "browser_download_url": "https://example.com/DJCU2-Win-v2.3.0-linux-x86_64.tar.gz",
                },
            ],
        }

    res_linux = check_for_updates(current_version="2.0.0", http_get_json=fake_get)
    assert res_linux.preferred_asset is not None
    assert res_linux.preferred_asset.name == "DJCU2-Win-v2.3.0-linux-x86_64.tar.gz"


# ---------------------------------------------------------------------------
# POSIX canonicalize_path & Linux find_ffmpeg fallback tests
# ---------------------------------------------------------------------------


def test_canonicalize_path_posix_and_windows() -> None:
    assert canonicalize_path("/home/dj/Music/a.mp3") == "/home/dj/music/a.mp3"
    assert canonicalize_path("/home/dj//Music/./Club/../a.mp3") == "/home/dj/music/a.mp3"
    assert canonicalize_path("file://localhost/home/dj/Music/Track%20One.mp3") == "/home/dj/music/track one.mp3"
    assert canonicalize_path("file:///home/dj/Music/Track%20One.mp3") == "/home/dj/music/track one.mp3"
    assert canonicalize_path("///home/dj/Music/a.mp3") == "/home/dj/music/a.mp3"

    # Windows paths & UNC remain intact
    assert canonicalize_path(r"C:\Music\House\Track A.mp3") == "c:/music/house/track a.mp3"
    assert canonicalize_path("file://localhost/C:/Music/House/Track%20A.mp3") == "c:/music/house/track a.mp3"
    assert canonicalize_path("file:///C:/Music/House/Track%20A.mp3") == "c:/music/house/track a.mp3"
    assert canonicalize_path(r"\\NAS\Audio\Track C.flac") == "//nas/audio/track c.flac"


def test_linux_find_ffmpeg_fallback_and_subprocess_kwargs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_ffmpeg = tmp_path / "ffmpeg"
    fake_ffmpeg.write_text("#!/bin/sh\necho loudnorm\n", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("DJCU2_FFMPEG_PATH", raising=False)
    assert loudness_mod._subprocess_kwargs() == {}
    assert loudness_mod._is_windowsapps_stub(tmp_path / "WindowsApps" / "ffmpeg.exe") is False

    real_import = builtins.__import__

    def _no_imageio(name, *args, **kwargs):
        if name == "imageio_ffmpeg":
            raise ImportError("imageio_ffmpeg not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_imageio)
    monkeypatch.setattr(loudness_mod.shutil, "which", lambda cmd: str(fake_ffmpeg) if cmd == "ffmpeg" else None)
    monkeypatch.setattr(loudness_mod, "_ffmpeg_supports_loudnorm", lambda p: p == fake_ffmpeg)

    found = loudness_mod.find_ffmpeg(refresh=True)
    assert found == fake_ffmpeg
    # Reset cached ffmpeg so subsequent real loudness tests re-discover real binary
    loudness_mod._FFMPEG_CHECKED = None
    loudness_mod._FFMPEG_CHECKED_INIT = False

"""Dual Rekordbox + Engine DJ USB drive detection, inspection, and single-copy sync."""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import ctypes
import hashlib
import json
import os
from pathlib import Path
import plistlib
import posixpath
import re
import shutil
import subprocess
import sys
from typing import Any, Callable, Optional

from djcu2.adapters import get_adapter
from djcu2.adapters.base import file_uri_to_path
from djcu2.core.backup import BackupManager
from djcu2.core.loudness import (
    LoudnessMeasurement,
    LoudnessNormalizer,
    normalize_audio_file,
    write_replaygain_tags,
)
from djcu2.core.mik import MixedInKeyEnricher
from djcu2.core.model import (
    ConversionOptions,
    FormatId,
    Library,
    NormalizationMode,
    TargetResult,
    Track,
    canonicalize_path,
)
from djcu2.core.platform_paths import (
    is_linux_pseudo_filesystem,
    is_linux_system_mount,
    is_macos,
    is_windows,
    parse_proc_mounts,
)
from djcu2.core.translate import prepare_library_for_conversion

ProgressCallback = Callable[[int, int, str], None]

# Win32 GetDriveTypeW constants
DRIVE_UNKNOWN = 0
DRIVE_NO_ROOT_DIR = 1
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
DRIVE_CDROM = 5
DRIVE_RAMDISK = 6

_DRIVE_TYPE_NAMES: dict[int, str] = {
    DRIVE_UNKNOWN: "unknown",
    DRIVE_NO_ROOT_DIR: "no_root",
    DRIVE_REMOVABLE: "removable",
    DRIVE_FIXED: "fixed",
    DRIVE_REMOTE: "network",
    DRIVE_CDROM: "cdrom",
    DRIVE_RAMDISK: "ramdisk",
}

_EXTERNAL_BUS_PROTOCOLS = frozenset({"usb", "sd", "thunderbolt", "firewire"})

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_INVALID_FAT32_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

_CDJ_COMPATIBLE_FILESYSTEMS = frozenset({"FAT32", "FAT", "EXFAT", "HFS+"})

_LINUX_FSTYPE_MAP: dict[str, str] = {
    "vfat": "FAT32",
    "msdos": "FAT32",
    "fat32": "FAT32",
    "fat": "FAT",
    "fat16": "FAT",
    "fat12": "FAT",
    "exfat": "exFAT",
    "fuse.exfat": "exFAT",
    "ntfs": "NTFS",
    "ntfs3": "NTFS",
    "ntfs-3g": "NTFS",
    "fuseblk": "NTFS",
    "hfsplus": "HFS+",
    "hfs": "HFS+",
}

_LINUX_NETWORK_FSTYPES = frozenset({"cifs", "smb3", "nfs", "nfs4", "sshfs", "fuse.sshfs"})
_UDEV_HEX_ESCAPE_RE = re.compile(r"\\x([0-9a-fA-F]{2})")


def is_cdj_compatible_filesystem(filesystem: str) -> bool:
    """Return True if ``filesystem`` is supported by Pioneer CDJ/XDJ standalone players."""
    fs_upper = (filesystem or "").strip().upper()
    return fs_upper in _CDJ_COMPATIBLE_FILESYSTEMS


class DualUSBSyncMode(str, Enum):
    """Supported workflows for building or updating a dual Rekordbox + Engine DJ USB."""

    DUAL_FROM_SOURCE = "dual_from_source"
    ADD_ENGINE_TO_REKORDBOX_USB = "add_engine_to_rekordbox_usb"
    ADD_REKORDBOX_TO_ENGINE_USB = "add_rekordbox_to_engine_usb"


@dataclass
class USBDriveInfo:
    """Metadata and library status for a removable USB drive or target directory."""

    root_path: str
    label: str
    filesystem: str
    drive_type: str
    total_bytes: int
    free_bytes: int
    has_rekordbox: bool
    has_engine_dj: bool
    rekordbox_pdb_path: Optional[str] = None
    engine_db_path: Optional[str] = None
    warnings: list[str] = field(default_factory=list)

    @property
    def is_cdj_compatible(self) -> bool:
        """Return True if the drive filesystem is supported on Pioneer CDJ/XDJ players."""
        return is_cdj_compatible_filesystem(self.filesystem)


@dataclass
class DualUSBOptions:
    """Configuration for DualUSBSyncEngine.sync()."""

    mode: DualUSBSyncMode = DualUSBSyncMode.DUAL_FROM_SOURCE
    audio_subdir: str = "Contents"
    copy_audio_files: bool = True
    verify_audio_hash: bool = False
    conversion_options: ConversionOptions = field(default_factory=ConversionOptions)


@dataclass
class DualUSBReport:
    """Execution summary and statistics produced by DualUSBSyncEngine.sync()."""

    usb_root: str
    mode: DualUSBSyncMode
    drive_info: USBDriveInfo
    started_at: str
    finished_at: str
    tracks_synced: int = 0
    audio_files_copied: int = 0
    audio_files_skipped_existing: int = 0
    audio_files_in_place: int = 0
    audio_files_missing: int = 0
    audio_files_normalized: int = 0
    tracks_normalized_metadata: int = 0
    bytes_copied: int = 0
    bytes_saved_by_sharing: int = 0
    rekordbox_result: Optional[TargetResult] = None
    engine_result: Optional[TargetResult] = None
    manifest_path: Optional[str] = None
    warnings: list[str] = field(default_factory=list)
    success: bool = True
    dry_run: bool = False
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report into JSON-friendly dictionaries."""
        data = asdict(self)
        data["mode"] = self.mode.value
        for key in ("rekordbox_result", "engine_result"):
            res = data.get(key)
            if isinstance(res, dict) and isinstance(res.get("target_format"), FormatId):
                res["target_format"] = res["target_format"].value
        return data

    def to_markdown(self) -> str:
        """Render a human-readable Markdown summary of the dual USB sync."""
        status = (
            "DRY-RUN OK"
            if (self.success and self.dry_run)
            else ("OK" if self.success else f"FAILED: {self.error or 'Unknown error'}")
        )
        saved_mb = self.bytes_saved_by_sharing / (1024.0 * 1024.0)
        copied_mb = self.bytes_copied / (1024.0 * 1024.0)
        free_gb = self.drive_info.free_bytes / (1024.0**3)
        total_gb = self.drive_info.total_bytes / (1024.0**3)
        lines = [
            "# DJCU2-Win Dual USB Sync Report",
            "",
            f"- **USB Root:** `{self.usb_root}`",
            f"- **Mode:** `{self.mode.value}`",
            f"- **Status:** {status}",
            f"- **Drive:** {self.drive_info.label or '(Unlabeled)'} "
            f"(`{self.drive_info.filesystem or 'Unknown FS'}`, `{self.drive_info.drive_type}`)",
            f"- **Capacity:** {free_gb:.2f} GB free / {total_gb:.2f} GB total",
            f"- **Started:** {self.started_at}",
            f"- **Finished:** {self.finished_at}",
            f"- **Tracks Synced:** {self.tracks_synced}",
            f"- **Audio Copied:** {self.audio_files_copied} ({copied_mb:.2f} MB)",
            f"- **Audio Skipped (Existing):** {self.audio_files_skipped_existing}",
            f"- **Audio Reused In-Place:** {self.audio_files_in_place}",
            f"- **Audio Missing/Offline:** {self.audio_files_missing}",
            f"- **Tracks Normalized (Metadata):** {self.tracks_normalized_metadata}",
            f"- **Audio Normalized (Two-Pass LUFS):** {self.audio_files_normalized}",
            f"- **Bytes Saved by Sharing:** {self.bytes_saved_by_sharing} ({saved_mb:.2f} MB)",
        ]
        if self.manifest_path:
            lines.append(f"- **Manifest:** `{self.manifest_path}`")
        lines.extend(
            [
                "",
                "## Database Targets",
                "",
                "| Ecosystem | Target Path | Status | Tracks (Add/Upd) | Playlists | Hot Cues | Mem Cues | Loops | Beatgrids (Dyn) |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for label, res in (
            ("Rekordbox USB", self.rekordbox_result),
            ("Engine DJ", self.engine_result),
        ):
            if res is None:
                lines.append(f"| {label} | — | SKIPPED / READ-ONLY | — | — | — | — | — | — |")
                continue
            r_status = (
                "DRY-RUN OK"
                if (res.success and res.dry_run)
                else ("OK" if res.success else f"FAILED: {res.error or ''}")
            )
            lines.append(
                f"| {label} | `{res.target_path}` | {r_status} | "
                f"{res.tracks_written} ({res.tracks_added}/{res.tracks_updated}) | "
                f"{res.playlists_written} | {res.hot_cues_written} | "
                f"{res.memory_cues_written} | {res.loops_written} | "
                f"{res.beatgrids_written} ({res.dynamic_beatgrids_written}) |"
            )
        if self.warnings:
            lines.extend(["", "## Warnings", ""])
            for w in self.warnings:
                lines.append(f"- {w}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Win32 ctypes drive inspection helpers
# ---------------------------------------------------------------------------


def _win32_get_logical_drives() -> list[str]:
    """Return logical drive roots (e.g. ['C:\\\\', 'E:\\\\']) via Win32 GetLogicalDriveStringsW."""
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return []
    kernel32 = ctypes.windll.kernel32
    buf_len = 512
    while True:
        buf = ctypes.create_unicode_buffer(buf_len)
        needed = int(kernel32.GetLogicalDriveStringsW(buf_len, buf))
        if needed == 0:
            return []
        if needed < buf_len:
            raw = ctypes.wstring_at(buf, needed)
            return [d for d in raw.split("\x00") if d]
        buf_len = needed + 2


def _win32_get_drive_type(root_path: str) -> int:
    """Return Win32 GetDriveTypeW integer code for a drive root."""
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return DRIVE_UNKNOWN
    return int(ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root_path)))


def _win32_get_volume_info(root_path: str) -> tuple[str, str]:
    """Return (volume_label, filesystem_name) via Win32 GetVolumeInformationW."""
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return ("", "")
    kernel32 = ctypes.windll.kernel32
    vol_buf = ctypes.create_unicode_buffer(261)
    fs_buf = ctypes.create_unicode_buffer(261)
    ok = kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root_path),
        vol_buf,
        len(vol_buf),
        None,
        None,
        None,
        fs_buf,
        len(fs_buf),
    )
    if not ok:
        return ("", "")
    return (vol_buf.value.strip(), fs_buf.value.strip())


def _normalize_target_root(path: str) -> Path:
    raw = str(path).strip()
    if len(raw) == 2 and raw[1] == ":" and raw[0].isalpha():
        raw = raw + "\\"
    return Path(raw)


def _normalize_posix_like_path(path: str) -> str:
    raw = str(path).strip().replace("\\", "/")
    if not raw:
        return ""
    norm = posixpath.normpath(raw)
    if norm != "/" and norm.endswith("/"):
        norm = norm.rstrip("/")
    return norm


def _read_proc_mounts(proc_mounts_path: Optional[Path] = None) -> list[tuple[str, str, str]]:
    mounts_file = proc_mounts_path if proc_mounts_path is not None else Path("/proc/mounts")
    try:
        if mounts_file.is_file():
            return parse_proc_mounts(mounts_file.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        pass
    return []


def _find_linux_mount_for_path(
    path: str,
    mounts: list[tuple[str, str, str]],
) -> Optional[tuple[str, str, str]]:
    """Return the nearest (longest-prefix) ``(device, mountpoint, fstype)`` entry for ``path``."""
    target_norm = _normalize_posix_like_path(path)
    if not target_norm:
        return None
    target_cmp = target_norm.lower() if (len(target_norm) >= 2 and target_norm[1] == ":") else target_norm

    best_entry: Optional[tuple[str, str, str]] = None
    best_len = -1
    for entry in mounts:
        _dev, mp, _fs = entry
        mp_norm = _normalize_posix_like_path(mp)
        if not mp_norm:
            continue
        mp_cmp = mp_norm.lower() if (len(mp_norm) >= 2 and mp_norm[1] == ":") else mp_norm
        if mp_cmp == "/":
            matched = target_cmp.startswith("/")
        else:
            matched = target_cmp == mp_cmp or target_cmp.startswith(mp_cmp + "/")
        if matched and len(mp_norm) > best_len:
            best_len = len(mp_norm)
            best_entry = entry
    return best_entry


def _normalize_macos_filesystem(fs_name: str, fs_type: str) -> str:
    """Normalize macOS diskutil FilesystemName/FilesystemType values to canonical labels."""
    name_l = (fs_name or "").strip().lower()
    type_l = (fs_type or "").strip().lower()
    if not name_l and not type_l:
        return ""
    if "exfat" in name_l or type_l == "exfat":
        return "exFAT"
    if "fat32" in name_l or type_l == "msdos" or "ms-dos" in name_l:
        return "FAT32"
    if "hfs" in name_l or type_l in ("hfs", "hfs+", "hfsx"):
        return "HFS+"
    if "apfs" in name_l or type_l == "apfs":
        return "APFS"
    if "ntfs" in name_l or "ntfs" in type_l:
        return "NTFS"
    return (fs_name or fs_type).strip()


def _first_positive_int(data: dict[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        val = data.get(key)
        if val is not None:
            try:
                ival = int(val)
                if ival > 0:
                    return ival
            except (TypeError, ValueError):
                continue
    return 0


def parse_diskutil_plist(plist_bytes: bytes) -> dict[str, Any]:
    """Parse ``diskutil info -plist <mount_point>`` XML/binary plist output into normalized metadata."""
    if not plist_bytes:
        return {
            "label": "",
            "filesystem": "",
            "drive_type": "fixed",
            "mount_point": "",
            "total_bytes": 0,
            "free_bytes": 0,
        }
    raw = plistlib.loads(plist_bytes)
    if not isinstance(raw, dict):
        return {
            "label": "",
            "filesystem": "",
            "drive_type": "fixed",
            "mount_point": "",
            "total_bytes": 0,
            "free_bytes": 0,
        }

    label = str(raw.get("VolumeName") or "").strip()
    filesystem = _normalize_macos_filesystem(
        str(raw.get("FilesystemName") or ""),
        str(raw.get("FilesystemType") or ""),
    )
    bus_proto = str(raw.get("BusProtocol") or "").strip().lower()
    is_removable = bool(
        raw.get("RemovableMediaOrExternalDevice")
        or raw.get("Removable")
        or raw.get("RemovableMedia")
        or raw.get("Ejectable")
        or (raw.get("Internal") is False)
        or (bus_proto in _EXTERNAL_BUS_PROTOCOLS)
    )
    drive_type = "removable" if is_removable else "fixed"
    mount_point = str(raw.get("MountPoint") or "").strip()
    total_bytes = _first_positive_int(raw, ("TotalSize", "VolumeSize", "Size"))
    free_bytes = _first_positive_int(
        raw, ("APFSContainerFree", "FreeSpace", "VolumeFreeSpace")
    )

    return {
        "label": label,
        "filesystem": filesystem,
        "drive_type": drive_type,
        "mount_point": mount_point,
        "total_bytes": total_bytes,
        "free_bytes": free_bytes,
    }


def _default_diskutil_runner(mount_point: str) -> Optional[bytes]:
    """Run ``diskutil info -plist <mount_point>`` on macOS; return None on non-macOS hosts."""
    if not is_macos():
        return None
    try:
        proc = subprocess.run(
            ["diskutil", "info", "-plist", mount_point],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    except Exception:
        pass
    return None


def _extract_macos_volume_root(path_str: str) -> Optional[str]:
    norm = path_str.replace("\\", "/")
    if norm.startswith("/Volumes/"):
        parts = [p for p in norm.split("/") if p]
        if len(parts) >= 2 and parts[0] == "Volumes":
            return f"/Volumes/{parts[1]}"
    return None


def _is_boot_root_symlink(entry: Path) -> bool:
    """Return True if ``entry`` is a symlink pointing to the root filesystem '/'."""
    if not entry.is_symlink():
        return False
    try:
        raw_target = os.readlink(entry)
        if raw_target == "/":
            return True
        if str(entry.resolve()) == "/":
            return True
    except OSError:
        return True
    return False


def _normalize_volume_root(
    path: str,
    *,
    platform: Optional[str] = None,
    proc_mounts_path: Optional[Path] = None,
) -> str:
    """Resolve the volume root for ``path`` on Windows (``E:\\``), macOS (``/Volumes/...``), or Linux."""
    raw = str(path).strip()
    if is_windows(platform):
        if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
            return raw[:2] + "\\"
        target = Path(raw)
        resolved = target.resolve() if target.exists() else Path(os.path.abspath(str(target)))
        drive, _ = os.path.splitdrive(str(resolved))
        if drive:
            return drive + "\\"
        return str(resolved.anchor or resolved)

    if is_macos(platform):
        mac_vol = _extract_macos_volume_root(raw)
        if mac_vol:
            return mac_vol
        target = Path(raw)
        resolved = target.resolve() if target.exists() else Path(os.path.abspath(str(target)))
        mac_vol_resolved = _extract_macos_volume_root(str(resolved))
        if mac_vol_resolved:
            return mac_vol_resolved
        probe = resolved
        while probe != probe.parent:
            if os.path.ismount(str(probe)):
                return str(probe)
            probe = probe.parent
        return _normalize_posix_like_path(str(resolved))

    mounts = _read_proc_mounts(proc_mounts_path)
    matched = _find_linux_mount_for_path(raw, mounts)
    if matched is not None:
        return _normalize_posix_like_path(matched[1])
    return _normalize_posix_like_path(raw)


def _volume_root_for_path(target: Path) -> str:
    return _normalize_volume_root(str(target))


# ---------------------------------------------------------------------------
# Linux sysfs / /proc/mounts / /dev/disk/by-label USB inspection helpers
# ---------------------------------------------------------------------------


def _linux_base_block_device(device: str) -> Optional[str]:
    """Resolve a Linux block device path (e.g. ``/dev/sdb1``, ``/dev/nvme0n1p1``) to its base name."""
    raw = (device or "").strip()
    if not raw.startswith("/dev/"):
        return None
    dev_path = Path(raw)
    try:
        if dev_path.is_symlink():
            raw = str(dev_path.resolve())
    except OSError:
        pass
    name = raw.rsplit("/", 1)[-1]
    if not name:
        return None
    # NVMe (nvme0n1p1 -> nvme0n1), MMC/SD (mmcblk0p1 -> mmcblk0), loop/md (loop0p1 -> loop0)
    m_p = re.match(r"^((?:nvme\d+n\d+|mmcblk\d+|loop\d+|md\d+))p\d+$", name)
    if m_p:
        return m_p.group(1)
    # SCSI/SATA/USB/VirtIO/Xen partitions (sdb1 -> sdb, sda12 -> sda)
    m_sd = re.match(r"^([a-zA-Z]+)\d+$", name)
    if m_sd:
        return m_sd.group(1)
    return name


def _linux_is_usb_bus_device(base_dev: str, sys_block: Path) -> bool:
    """Return True if sysfs symlink paths for ``base_dev`` indicate a USB bus parent."""
    for probe in (sys_block / base_dev, sys_block / base_dev / "device"):
        try:
            if probe.is_symlink():
                link_target = os.readlink(str(probe)).replace("\\", "/").lower()
                if "/usb" in link_target:
                    return True
            if probe.exists():
                real_target = os.path.realpath(str(probe)).replace("\\", "/").lower()
                if "/usb" in real_target:
                    return True
        except OSError:
            continue
    return False


def _linux_is_removable(
    device: str,
    mountpoint: str,
    *,
    sys_block_dir: Optional[Path] = None,
) -> bool:
    """Determine whether a Linux mount represents a removable/USB drive."""
    sys_block = sys_block_dir if sys_block_dir is not None else Path("/sys/block")
    base_dev = _linux_base_block_device(device)
    if base_dev:
        rem_file = sys_block / base_dev / "removable"
        try:
            if rem_file.is_file() and rem_file.read_text(encoding="utf-8", errors="replace").strip() == "1":
                return True
        except OSError:
            pass
        if _linux_is_usb_bus_device(base_dev, sys_block):
            return True

    norm_mp = _normalize_posix_like_path(mountpoint)
    if norm_mp.startswith("/media/") or norm_mp.startswith("/run/media/"):
        return True
    return False


def _normalize_linux_fstype(fstype: str) -> str:
    """Normalize a Linux ``/proc/mounts`` filesystem type into a clean display label."""
    ft = (fstype or "").strip().lower()
    if not ft:
        return ""
    if ft in _LINUX_FSTYPE_MAP:
        return _LINUX_FSTYPE_MAP[ft]
    return ft.upper()


def _decode_udev_label(raw_name: str) -> str:
    return _UDEV_HEX_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), raw_name)


def _linux_get_volume_label(
    device: str,
    mountpoint: str,
    *,
    by_label_dir: Optional[Path] = None,
) -> str:
    """Read volume label from ``/dev/disk/by-label/`` symlink match, falling back to mount basename."""
    label_dir = by_label_dir if by_label_dir is not None else Path("/dev/disk/by-label")
    dev_norm = _normalize_posix_like_path(device)
    dev_name = dev_norm.rsplit("/", 1)[-1] if dev_norm else ""

    if dev_name and label_dir.is_dir():
        try:
            entries = sorted(label_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            target_str = ""
            try:
                if entry.is_symlink():
                    target_str = os.readlink(str(entry))
                elif by_label_dir is not None and entry.is_file():
                    target_str = entry.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0]
            except (OSError, IndexError):
                continue
            if not target_str:
                continue
            target_norm = _normalize_posix_like_path(target_str)
            target_name = target_norm.rsplit("/", 1)[-1]
            if target_norm == dev_norm or (dev_norm.startswith("/dev/") and target_name == dev_name):
                return _decode_udev_label(entry.name)

    mp_norm = _normalize_posix_like_path(mountpoint)
    if mp_norm and mp_norm != "/":
        return mp_norm.rsplit("/", 1)[-1]
    return ""


def _safe_disk_usage(target: Path) -> tuple[int, int]:
    """Return (total_bytes, free_bytes) for target or its nearest existing ancestor."""
    probe = target
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    try:
        usage = shutil.disk_usage(str(probe))
        return (int(usage.total), int(usage.free))
    except OSError:
        return (0, 0)


def inspect_usb_target(
    path: str,
    *,
    platform: Optional[str] = None,
    proc_mounts_path: Optional[Path] = None,
    sys_block_dir: Optional[Path] = None,
    by_label_dir: Optional[Path] = None,
    diskutil_runner: Optional[Callable[[str], Optional[bytes]]] = None,
) -> USBDriveInfo:
    """Inspect a USB drive root or directory for filesystem compatibility and DJ databases."""
    target = _normalize_target_root(path)
    use_win = is_windows(platform) and not (diskutil_runner is not None and platform is None)
    use_macos = (not use_win) and (
        is_macos(platform) or (diskutil_runner is not None and platform is None)
    )

    disk_total, disk_free = _safe_disk_usage(target)
    macos_display_vol: Optional[str] = None

    if use_win:
        vol_root = (
            _volume_root_for_path(target)
            if platform is None
            else _normalize_volume_root(str(target), platform=platform)
        )
        drive_code = _win32_get_drive_type(vol_root)
        drive_type = _DRIVE_TYPE_NAMES.get(drive_code, "unknown")
        label, filesystem = _win32_get_volume_info(vol_root)
        total_bytes, free_bytes = disk_total, disk_free
        root_display = str(target)
    elif use_macos:
        vol_root = _normalize_volume_root(str(target), platform="darwin")
        runner = diskutil_runner or _default_diskutil_runner
        plist_bytes: Optional[bytes] = None
        try:
            plist_bytes = runner(vol_root)
            if not plist_bytes and str(target) != vol_root:
                plist_bytes = runner(str(target))
        except Exception:
            plist_bytes = None

        parsed: Optional[dict[str, Any]] = None
        if plist_bytes:
            try:
                parsed = parse_diskutil_plist(plist_bytes)
            except Exception:
                parsed = None

        if parsed is not None:
            label = parsed.get("label", "")
            filesystem = parsed.get("filesystem", "")
            drive_type = parsed.get("drive_type", "unknown")
            total_bytes = parsed.get("total_bytes") or disk_total
            free_bytes = parsed.get("free_bytes") or disk_free
            macos_display_vol = parsed.get("mount_point") or vol_root
        else:
            label = ""
            filesystem = ""
            drive_type = "unknown"
            total_bytes = disk_total
            free_bytes = disk_free
            macos_display_vol = vol_root
        root_display = str(target)
    else:
        raw_str = str(path).strip()
        mounts = _read_proc_mounts(proc_mounts_path)
        matched = _find_linux_mount_for_path(raw_str, mounts)
        if matched is not None:
            device, mountpoint, raw_fs = matched
            vol_root = _normalize_posix_like_path(mountpoint)
            filesystem = _normalize_linux_fstype(raw_fs)
            if _linux_is_removable(device, mountpoint, sys_block_dir=sys_block_dir):
                drive_type = "removable"
            elif raw_fs.strip().lower() in _LINUX_NETWORK_FSTYPES:
                drive_type = "network"
            else:
                drive_type = "fixed"
            label = _linux_get_volume_label(device, mountpoint, by_label_dir=by_label_dir)
        else:
            vol_root = _normalize_volume_root(
                raw_str, platform=platform or "linux", proc_mounts_path=proc_mounts_path
            )
            filesystem = ""
            drive_type = (
                "removable"
                if _linux_is_removable("", vol_root, sys_block_dir=sys_block_dir)
                else "unknown"
            )
            label = _linux_get_volume_label("", vol_root, by_label_dir=by_label_dir)
        total_bytes, free_bytes = disk_total, disk_free
        root_display = _normalize_posix_like_path(raw_str) if raw_str.startswith("/") else str(target)

    rb_pdb = target / "PIONEER" / "rekordbox" / "export.pdb"
    rb_xml = target / "PIONEER" / "rekordbox" / "rekordbox.xml"
    has_rekordbox = rb_pdb.is_file() or rb_xml.is_file()
    rekordbox_pdb_path = str(rb_pdb) if rb_pdb.is_file() else None

    eng_db = target / "Engine Library" / "Database2" / "m.db"
    has_engine_dj = eng_db.is_file()
    engine_db_path = str(eng_db) if eng_db.is_file() else None

    warnings: list[str] = []
    fs_upper = filesystem.strip().upper()
    if use_macos and fs_upper == "NTFS":
        display = macos_display_vol or vol_root
        warnings.append(
            f"Drive '{display}' uses NTFS filesystem: macOS mounts NTFS read-only and "
            "Pioneer CDJ/XDJ standalone players require FAT32, exFAT, or HFS+ "
            "(reformat in Disk Utility before exporting)."
        )
    elif use_macos and fs_upper == "APFS":
        display = macos_display_vol or vol_root
        warnings.append(
            f"Drive '{display}' uses APFS filesystem: APFS is unsupported on Pioneer CDJ/XDJ "
            "and Engine DJ standalone hardware. Reformat as FAT32, exFAT, or Mac OS Extended "
            "(Journaled / HFS+) in Disk Utility."
        )
    elif fs_upper and not is_cdj_compatible_filesystem(filesystem):
        warnings.append(
            f"Drive '{vol_root}' uses {filesystem} filesystem: Pioneer CDJ/XDJ standalone players "
            f"require FAT32, exFAT, or HFS+ ({filesystem} is not supported on Pioneer hardware)."
        )

    return USBDriveInfo(
        root_path=root_display,
        label=label,
        filesystem=filesystem,
        drive_type=drive_type,
        total_bytes=total_bytes,
        free_bytes=free_bytes,
        has_rekordbox=has_rekordbox,
        has_engine_dj=has_engine_dj,
        rekordbox_pdb_path=rekordbox_pdb_path,
        engine_db_path=engine_db_path,
        warnings=warnings,
    )


def detect_usb_drives(
    *,
    platform: Optional[str] = None,
    proc_mounts_path: Optional[Path] = None,
    sys_block_dir: Optional[Path] = None,
    by_label_dir: Optional[Path] = None,
    volumes_root: Optional[Path] = None,
    diskutil_runner: Optional[Callable[[str], Optional[bytes]]] = None,
) -> list[USBDriveInfo]:
    """Detect mounted removable USB drives on Windows, macOS (/Volumes + diskutil), or Linux (/proc/mounts + sysfs)."""
    explicit_macos_args = (
        volumes_root is not None or diskutil_runner is not None
    ) and platform is None
    use_win = is_windows(platform) and not explicit_macos_args
    use_macos = (not use_win) and (is_macos(platform) or explicit_macos_args)

    if use_win:
        drives: list[USBDriveInfo] = []
        for root in _win32_get_logical_drives():
            if _win32_get_drive_type(root) != DRIVE_REMOVABLE:
                continue
            if not os.path.exists(root):
                continue
            drives.append(inspect_usb_target(root, platform=platform))
        return drives

    if use_macos:
        scan_root = Path(volumes_root) if volumes_root is not None else Path("/Volumes")
        if not scan_root.is_dir():
            return []

        allow_unknown_fallback = (
            volumes_root is not None and diskutil_runner is None and sys.platform != "darwin"
        )
        mac_drives: list[USBDriveInfo] = []
        try:
            entries = sorted(scan_root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return []

        for vol in entries:
            if vol.name.startswith("."):
                continue
            if _is_boot_root_symlink(vol):
                continue
            if not vol.is_dir():
                continue
            info = inspect_usb_target(
                str(vol),
                platform="darwin",
                diskutil_runner=diskutil_runner,
            )
            if info.drive_type == "removable":
                mac_drives.append(info)
            elif allow_unknown_fallback and info.drive_type == "unknown":
                if not info.label:
                    info.label = vol.name
                mac_drives.append(info)
        return mac_drives

    drives = []
    seen_mounts: set[str] = set()
    for device, mountpoint, fstype in _read_proc_mounts(proc_mounts_path):
        if is_linux_pseudo_filesystem(fstype) or is_linux_system_mount(mountpoint):
            continue
        if not _linux_is_removable(device, mountpoint, sys_block_dir=sys_block_dir):
            continue
        mp_key = _normalize_posix_like_path(mountpoint)
        if not mp_key or mp_key in seen_mounts:
            continue
        if proc_mounts_path is None and not os.path.exists(mountpoint):
            continue
        seen_mounts.add(mp_key)
        drives.append(
            inspect_usb_target(
                mountpoint,
                platform=platform or "linux",
                proc_mounts_path=proc_mounts_path,
                sys_block_dir=sys_block_dir,
                by_label_dir=by_label_dir,
            )
        )
    return drives


# ---------------------------------------------------------------------------
# FAT32-safe audio pool sync helpers
# ---------------------------------------------------------------------------


def _sanitize_fat32_segment(name: str, fallback: str = "Unknown", max_len: int = 100) -> str:
    """Sanitize a directory or filename stem for FAT32/exFAT/Windows compatibility."""
    cleaned = _INVALID_FAT32_CHARS_RE.sub("_", (name or "").strip())
    cleaned = cleaned.strip(" .")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        cleaned = fallback
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or fallback


def _sanitize_fat32_filename(filename: str, fallback_stem: str = "track") -> str:
    """Sanitize a filename (stem + extension) for FAT32/exFAT/Windows."""
    p = Path(filename or "")
    stem = _sanitize_fat32_segment(p.stem, fallback=fallback_stem, max_len=110)
    ext = _INVALID_FAT32_CHARS_RE.sub("", p.suffix or "").strip(" .")
    if ext and not ext.startswith("."):
        ext = "." + ext
    return f"{stem}{ext[:16]}"


def _is_within_directory(path: Path, root: Path) -> bool:
    """Return True if path resides inside root (case-insensitive on Windows)."""
    try:
        p_norm = os.path.normcase(str(path.resolve()))
        r_norm = os.path.normcase(str(root.resolve()))
        return os.path.commonpath([p_norm, r_norm]) == r_norm
    except (ValueError, OSError):
        return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _files_match(
    src: Path,
    dest: Path,
    verify_hash: bool,
    manifest_entry: Optional[dict[str, Any]] = None,
) -> bool:
    """Determine if dest already matches src without requiring re-copy."""
    if not dest.is_file():
        return False
    try:
        src_stat = src.stat()
        dest_stat = dest.stat()
    except OSError:
        return False

    if src_stat.st_size != dest_stat.st_size:
        return False

    if verify_hash:
        src_hash = _sha256_file(src)
        cached_hash = (
            manifest_entry.get("sha256")
            if manifest_entry and manifest_entry.get("size") == dest_stat.st_size
            else None
        )
        dest_hash = cached_hash or _sha256_file(dest)
        return src_hash == dest_hash

    # FAT32 stores timestamps at 2-second granularity.
    return abs(src_stat.st_mtime - dest_stat.st_mtime) <= 2.0


def _dedup_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# Dual USB Sync Engine
# ---------------------------------------------------------------------------


class DualUSBSyncEngine:
    """Orchestrates single-copy dual Rekordbox + Engine DJ USB synchronization."""

    MANIFEST_FILENAME = "DJCU2_USB_MANIFEST.json"

    def _load_manifest(self, manifest_file: Path) -> dict[str, Any]:
        if not manifest_file.is_file():
            return {"schema_version": 1, "audio_files": {}}
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("audio_files", {})
                return data
        except (OSError, ValueError):
            pass
        return {"schema_version": 1, "audio_files": {}}

    def _sync_audio_pool(
        self,
        library: Library,
        usb_root: Path,
        options: DualUSBOptions,
        report: DualUSBReport,
        manifest_audio: dict[str, Any],
        progress_cb: Optional[ProgressCallback] = None,
        loudness_measurements: Optional[dict[str, LoudnessMeasurement]] = None,
    ) -> dict[str, Any]:
        """Populate/reuse single-copy audio pool on usb_root and update track.file_path."""
        conv_opts = options.conversion_options
        dry_run = conv_opts.dry_run
        norm_mode = conv_opts.normalization_mode
        normalize_usb_audio = (
            norm_mode in (NormalizationMode.AUDIO, NormalizationMode.BOTH)
            and options.copy_audio_files
        )
        meas_cache = dict(loudness_measurements or {})
        clean_subdir = _sanitize_fat32_segment(
            options.audio_subdir or "Contents", fallback="Contents", max_len=64
        )
        pool_root = usb_root / clean_subdir

        # Map canonical destination -> canonical source path to prevent collisions within a run
        claimed_dest_to_src: dict[str, str] = {}
        # Deduplicate identical source files referenced by multiple Track entries
        src_to_usb_dest: dict[str, Path] = {}
        # Unique USB audio files and their byte sizes for bytes_saved_by_sharing
        shared_file_sizes: dict[str, int] = {}
        updated_manifest_audio: dict[str, Any] = dict(manifest_audio)

        tracks = list(library.tracks.values())
        total_tracks = len(tracks)

        for idx, track in enumerate(tracks):
            if progress_cb and total_tracks:
                progress_cb(idx, total_tracks + 2, f"Syncing audio ({idx + 1}/{total_tracks}): {track.title or track.track_id}")

            raw_path = track.file_path or ""
            local_path_str = (
                file_uri_to_path(raw_path)
                if raw_path.lower().startswith("file://")
                else raw_path
            )
            src_path = Path(local_path_str) if local_path_str else None

            if src_path is None or not local_path_str or not src_path.is_file():
                report.audio_files_missing += 1
                report.warnings.append(
                    f"Missing/offline audio file for track '{track.title or track.track_id}': {raw_path or '(empty)'}"
                )
                continue

            src_resolved = src_path.resolve()
            src_key = canonicalize_path(str(src_resolved))
            src_size = src_resolved.stat().st_size

            # 1) Reuse in-place if the file already resides anywhere under usb_root
            if _is_within_directory(src_resolved, usb_root):
                dest_key = canonicalize_path(str(src_resolved))
                if src_key not in src_to_usb_dest:
                    src_to_usb_dest[src_key] = src_resolved
                    report.audio_files_in_place += 1
                    shared_file_sizes[dest_key] = src_size
                    rel_key = src_resolved.relative_to(usb_root.resolve()).as_posix()
                    updated_manifest_audio[rel_key] = {
                        "source_path": str(src_resolved),
                        "size": src_size,
                        "mtime": src_resolved.stat().st_mtime,
                    }
                track.file_path = str(src_resolved)
                continue

            # 2) If copy_audio_files is disabled, leave external path intact without copying
            if not options.copy_audio_files:
                continue

            # 3) If this exact source file was already mapped in this run, share it
            if src_key in src_to_usb_dest:
                mapped_dest = src_to_usb_dest[src_key]
                track.file_path = str(mapped_dest)
                if normalize_usb_audio:
                    track.loudness_lufs = round(conv_opts.target_lufs, 3)
                    track.true_peak_dbtp = round(conv_opts.true_peak_dbtp, 3)
                    track.gain_db = 0.0
                continue

            artist_dir = _sanitize_fat32_segment(track.artist, fallback="Unknown Artist")
            album_dir = _sanitize_fat32_segment(track.album, fallback="Unknown Album")
            base_name = _sanitize_fat32_filename(src_resolved.name, fallback_stem=f"track_{idx + 1}")
            dest_dir = pool_root / artist_dir / album_dir
            candidate = dest_dir / base_name

            # Handle filename collisions cleanly with _2, _3, ... suffixing
            stem = Path(base_name).stem
            suffix = Path(base_name).suffix
            counter = 2
            while True:
                cand_key = canonicalize_path(str(candidate))
                if cand_key in claimed_dest_to_src and claimed_dest_to_src[cand_key] != src_key:
                    candidate = dest_dir / f"{stem}_{counter}{suffix}"
                    counter += 1
                    continue

                rel_posix = candidate.relative_to(usb_root).as_posix()
                prev_entry = manifest_audio.get(rel_posix)
                if (
                    candidate.exists()
                    and prev_entry is not None
                    and prev_entry.get("source_path")
                    and canonicalize_path(prev_entry["source_path"]) != src_key
                ):
                    candidate = dest_dir / f"{stem}_{counter}{suffix}"
                    counter += 1
                    continue
                break

            cand_key = canonicalize_path(str(candidate))
            claimed_dest_to_src[cand_key] = src_key
            src_to_usb_dest[src_key] = candidate
            rel_posix = candidate.relative_to(usb_root).as_posix()
            prev_entry = manifest_audio.get(rel_posix)

            src_stat = src_resolved.stat()
            already_matched = False
            if normalize_usb_audio:
                if (
                    candidate.is_file()
                    and prev_entry is not None
                    and prev_entry.get("normalized") is True
                    and prev_entry.get("source_path")
                    and canonicalize_path(prev_entry["source_path"]) == src_key
                    and prev_entry.get("source_size") == src_size
                    and abs(float(prev_entry.get("source_mtime", 0.0)) - src_stat.st_mtime) <= 2.0
                    and prev_entry.get("target_lufs") == conv_opts.target_lufs
                    and prev_entry.get("true_peak_dbtp") == conv_opts.true_peak_dbtp
                ):
                    already_matched = True
            else:
                if (
                    not (prev_entry and prev_entry.get("normalized") is True)
                    and _files_match(src_resolved, candidate, options.verify_audio_hash, prev_entry)
                ):
                    already_matched = True

            if already_matched:
                report.audio_files_skipped_existing += 1
                dest_size = candidate.stat().st_size if candidate.is_file() else src_size
                shared_file_sizes[cand_key] = dest_size
                if normalize_usb_audio:
                    track.loudness_lufs = round(conv_opts.target_lufs, 3)
                    track.true_peak_dbtp = round(conv_opts.true_peak_dbtp, 3)
                    track.gain_db = 0.0
                elif options.verify_audio_hash and (not prev_entry or not prev_entry.get("sha256")):
                    updated_manifest_audio[rel_posix] = {
                        "source_path": str(src_resolved),
                        "size": src_size,
                        "mtime": src_stat.st_mtime,
                        "sha256": _sha256_file(src_resolved),
                    }
            else:
                copied_bytes = src_size
                if not dry_run:
                    candidate.parent.mkdir(parents=True, exist_ok=True)
                    normalized_ok = False
                    if normalize_usb_audio:
                        try:
                            normalize_audio_file(
                                src_resolved,
                                candidate,
                                target_lufs=conv_opts.target_lufs,
                                true_peak_dbtp=conv_opts.true_peak_dbtp,
                                measurement=meas_cache.get(str(src_resolved)),
                            )
                            normalized_ok = True
                            if conv_opts.write_replaygain_tags:
                                write_replaygain_tags(
                                    candidate,
                                    gain_db=0.0,
                                    true_peak_dbtp=conv_opts.true_peak_dbtp,
                                    loudness_lufs=conv_opts.target_lufs,
                                )
                        except Exception as exc:
                            report.warnings.append(
                                f"Audio normalization failed for '{track.title or src_resolved.name}', copied unmodified: {exc}"
                            )
                    if not normalized_ok:
                        shutil.copy2(src_resolved, candidate)
                        if conv_opts.write_replaygain_tags and track.gain_db is not None:
                            write_replaygain_tags(
                                candidate,
                                gain_db=track.gain_db,
                                true_peak_dbtp=track.true_peak_dbtp,
                                loudness_lufs=track.loudness_lufs,
                            )
                    dest_stat = candidate.stat()
                    copied_bytes = dest_stat.st_size
                    entry: dict[str, Any] = {
                        "source_path": str(src_resolved),
                        "size": dest_stat.st_size,
                        "mtime": dest_stat.st_mtime,
                        "source_size": src_size,
                        "source_mtime": src_stat.st_mtime,
                        "normalized": normalized_ok,
                    }
                    if normalized_ok:
                        entry["target_lufs"] = conv_opts.target_lufs
                        entry["true_peak_dbtp"] = conv_opts.true_peak_dbtp
                    if options.verify_audio_hash:
                        entry["sha256"] = _sha256_file(candidate)
                    updated_manifest_audio[rel_posix] = entry
                    if normalized_ok:
                        report.audio_files_normalized += 1
                        track.loudness_lufs = round(conv_opts.target_lufs, 3)
                        track.true_peak_dbtp = round(conv_opts.true_peak_dbtp, 3)
                        track.gain_db = 0.0
                elif normalize_usb_audio:
                    report.audio_files_normalized += 1
                    track.loudness_lufs = round(conv_opts.target_lufs, 3)
                    track.true_peak_dbtp = round(conv_opts.true_peak_dbtp, 3)
                    track.gain_db = 0.0
                report.audio_files_copied += 1
                report.bytes_copied += copied_bytes
                shared_file_sizes[cand_key] = copied_bytes

            track.file_path = str(candidate)

        report.bytes_saved_by_sharing = sum(shared_file_sizes.values())
        return updated_manifest_audio

    def sync(
        self,
        usb_root: str,
        options: DualUSBOptions,
        source_library: Optional[Library] = None,
        source_format: Optional[FormatId] = None,
        source_path: Optional[str] = None,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> DualUSBReport:
        """Synchronize a dual Rekordbox + Engine DJ USB stick with single-copy audio."""
        started_at = datetime.now(timezone.utc).isoformat()
        root_path = _normalize_target_root(usb_root)
        conv_opts = options.conversion_options or ConversionOptions()
        dry_run = bool(conv_opts.dry_run)

        if progress_cb:
            progress_cb(0, 4, f"Inspecting USB target {root_path}...")
        drive_info = inspect_usb_target(str(root_path))

        report = DualUSBReport(
            usb_root=str(root_path),
            mode=options.mode,
            drive_info=drive_info,
            started_at=started_at,
            finished_at=started_at,
            dry_run=dry_run,
            warnings=list(drive_info.warnings),
        )

        try:
            # 1) Load or validate source library according to sync mode
            if options.mode == DualUSBSyncMode.DUAL_FROM_SOURCE:
                if source_library is not None:
                    loaded_lib = copy.deepcopy(source_library)
                elif source_format is not None and source_path:
                    if progress_cb:
                        progress_cb(1, 4, f"Reading {source_format.value} source...")
                    loaded_lib = get_adapter(source_format).read(source_path)
                else:
                    raise ValueError(
                        "source_library or (source_format, source_path) is required for dual_from_source mode."
                    )
            elif options.mode == DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB:
                if not drive_info.has_rekordbox:
                    raise FileNotFoundError(
                        f"No existing Rekordbox USB database found under {root_path / 'PIONEER'}"
                    )
                if progress_cb:
                    progress_cb(1, 4, "Reading existing Rekordbox USB (read-only)...")
                loaded_lib = get_adapter(FormatId.REKORDBOX_USB).read(str(root_path))
            elif options.mode == DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB:
                if not drive_info.has_engine_dj:
                    raise FileNotFoundError(
                        f"No existing Engine DJ database found under {root_path / 'Engine Library'}"
                    )
                if progress_cb:
                    progress_cb(1, 4, "Reading existing Engine DJ USB (read-only)...")
                loaded_lib = get_adapter(FormatId.ENGINE_DJ).read(str(root_path / "Engine Library"))
            else:
                raise ValueError(f"Unsupported DualUSBSyncMode: {options.mode!r}")

            report.warnings.extend(loaded_lib.warnings)

            # 2) Playlist filtering, MIK enrichment, and translation preparation
            if conv_opts.selected_playlists is not None:
                working_lib = loaded_lib.filter_by_playlists(set(conv_opts.selected_playlists))
            else:
                working_lib = copy.deepcopy(loaded_lib)

            if conv_opts.enrich_mixed_in_key:
                MixedInKeyEnricher().enrich_library(
                    working_lib,
                    override_key=conv_opts.mik_override_key,
                    import_cues=conv_opts.mik_import_cues,
                )

            prep_opts = copy.copy(conv_opts)
            prep_opts.selected_playlists = None
            prepared_lib = prepare_library_for_conversion(working_lib, prep_opts)
            report.warnings.extend(prepared_lib.warnings)
            report.tracks_synced = len(prepared_lib.tracks)

            loudness_measurements: dict[str, LoudnessMeasurement] = {}
            if conv_opts.normalization_mode != NormalizationMode.OFF:
                normalizer = LoudnessNormalizer()
                if conv_opts.normalization_mode in (
                    NormalizationMode.METADATA,
                    NormalizationMode.BOTH,
                ):
                    if progress_cb:
                        progress_cb(1, 4, "Analyzing library loudness (EBU R128)...")
                    analyzed_cnt, loudness_measurements = normalizer.analyze_library(
                        prepared_lib,
                        target_lufs=conv_opts.target_lufs,
                        true_peak_dbtp=conv_opts.true_peak_dbtp,
                        write_replaygain_tags_to_files=False,
                        dry_run=dry_run,
                    )
                    report.tracks_normalized_metadata = analyzed_cnt

            # 3) Single-copy audio pool sync
            manifest_file = root_path / self.MANIFEST_FILENAME
            manifest_data = self._load_manifest(manifest_file)
            updated_audio_manifest = self._sync_audio_pool(
                library=prepared_lib,
                usb_root=root_path,
                options=options,
                report=report,
                manifest_audio=manifest_data.get("audio_files", {}),
                progress_cb=progress_cb,
                loudness_measurements=loudness_measurements,
            )

            # Avoid applying cue_offset_ms or path_remaps a second time inside adapter.write()
            write_opts = copy.copy(conv_opts)
            write_opts.selected_playlists = None
            write_opts.path_remaps = []
            write_opts.enrich_mixed_in_key = False
            write_opts.cue_offset_ms = 0.0

            backup_mgr = BackupManager(conv_opts.backup_dir)

            # 4) Write target databases (strictly honoring read-only source constraints)
            write_rekordbox = options.mode in (
                DualUSBSyncMode.DUAL_FROM_SOURCE,
                DualUSBSyncMode.ADD_REKORDBOX_TO_ENGINE_USB,
            )
            write_engine = options.mode in (
                DualUSBSyncMode.DUAL_FROM_SOURCE,
                DualUSBSyncMode.ADD_ENGINE_TO_REKORDBOX_USB,
            )

            if write_rekordbox:
                if progress_cb:
                    progress_cb(2, 4, "Writing Rekordbox USB (PIONEER/rekordbox/export.pdb)...")
                rb_backup: Optional[str] = None
                existing_pdb = root_path / "PIONEER" / "rekordbox" / "export.pdb"
                if conv_opts.create_backup and not dry_run and existing_pdb.is_file():
                    rb_backup = backup_mgr.create_backup(
                        str(existing_pdb), FormatId.REKORDBOX_USB
                    )
                try:
                    rb_res = get_adapter(FormatId.REKORDBOX_USB).write(
                        prepared_lib, str(root_path), write_opts
                    )
                    if rb_backup and not rb_res.backup_path:
                        rb_res.backup_path = rb_backup
                    report.rekordbox_result = rb_res
                    report.warnings.extend(rb_res.warnings)
                    if not rb_res.success:
                        report.success = False
                        report.error = rb_res.error or "Rekordbox USB write failed"
                except Exception as exc:
                    report.rekordbox_result = TargetResult(
                        target_format=FormatId.REKORDBOX_USB,
                        target_path=str(existing_pdb),
                        success=False,
                        backup_path=rb_backup,
                        error=str(exc),
                        dry_run=dry_run,
                    )
                    report.success = False
                    report.error = str(exc)

            if write_engine:
                if progress_cb:
                    progress_cb(3, 4, "Writing Engine DJ (Engine Library/Database2/m.db)...")
                eng_backup: Optional[str] = None
                existing_mdb = root_path / "Engine Library" / "Database2" / "m.db"
                if conv_opts.create_backup and not dry_run and existing_mdb.is_file():
                    eng_backup = backup_mgr.create_backup(
                        str(existing_mdb), FormatId.ENGINE_DJ
                    )
                try:
                    eng_res = get_adapter(FormatId.ENGINE_DJ).write(
                        prepared_lib, str(root_path / "Engine Library"), write_opts
                    )
                    if eng_backup and not eng_res.backup_path:
                        eng_res.backup_path = eng_backup
                    report.engine_result = eng_res
                    report.warnings.extend(eng_res.warnings)
                    if not eng_res.success:
                        report.success = False
                        report.error = report.error or eng_res.error or "Engine DJ write failed"
                except Exception as exc:
                    report.engine_result = TargetResult(
                        target_format=FormatId.ENGINE_DJ,
                        target_path=str(existing_mdb),
                        success=False,
                        backup_path=eng_backup,
                        error=str(exc),
                        dry_run=dry_run,
                    )
                    report.success = False
                    report.error = report.error or str(exc)

            report.finished_at = datetime.now(timezone.utc).isoformat()
            report.warnings = _dedup_preserve_order(report.warnings)

            # 5) Write DJCU2_USB_MANIFEST.json (skipped on dry_run)
            if not dry_run:
                root_path.mkdir(parents=True, exist_ok=True)
                report.manifest_path = str(manifest_file)
                payload = {
                    "schema_version": 1,
                    "tool": "DJCU2-Win",
                    "updated_at": report.finished_at,
                    "mode": options.mode.value,
                    "audio_subdir": options.audio_subdir,
                    "tracks_synced": report.tracks_synced,
                    "bytes_saved_by_sharing": report.bytes_saved_by_sharing,
                    "audio_files": updated_audio_manifest,
                    "last_report": report.to_dict(),
                }
                manifest_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

            if progress_cb:
                progress_cb(4, 4, "Dual USB sync finished")
            return report

        except Exception as exc:
            report.finished_at = datetime.now(timezone.utc).isoformat()
            report.success = False
            report.error = str(exc)
            report.warnings = _dedup_preserve_order(report.warnings)
            return report

"""Cross-platform path, XDG/macOS directory, and mounted volume helpers for Windows, Linux, and macOS."""

from __future__ import annotations

import getpass
import os
from pathlib import Path
import re
import string
import sys
from typing import Mapping, Optional

_PROC_MOUNT_ESCAPES: dict[str, str] = {
    "040": " ",
    "011": "\t",
    "012": "\n",
    "134": "\\",
}
_PROC_MOUNT_ESCAPE_RE = re.compile(r"\\(040|011|012|134)")

_LINUX_PSEUDO_FSTYPES: frozenset[str] = frozenset(
    {
        "proc",
        "sysfs",
        "tmpfs",
        "devtmpfs",
        "devpts",
        "cgroup",
        "cgroup2",
        "overlay",
        "squashfs",
        "autofs",
        "securityfs",
        "pstore",
        "efivarfs",
        "tracefs",
        "debugfs",
        "fuse.portal",
        "snap",
        "mqueue",
        "hugetlbfs",
        "configfs",
        "fusectl",
        "binfmt_misc",
        "bpf",
        "ramfs",
        "rpc_pipefs",
        "nsfs",
        "selinuxfs",
        "sockfs",
        "pipefs",
    }
)

_LINUX_SYSTEM_MOUNTS: frozenset[str] = frozenset(
    {
        "/",
        "/boot",
        "/boot/efi",
        "/home",
        "/var",
        "/usr",
        "/etc",
        "/snap",
        "/proc",
        "/sys",
        "/dev",
        "/run",
    }
)

_LINUX_SYSTEM_MOUNT_PREFIXES: tuple[str, ...] = (
    "/snap/",
    "/proc/",
    "/sys/",
    "/dev/",
    "/boot/",
)


def is_windows(platform: Optional[str] = None) -> bool:
    """Return True when running on (or targeting) Windows."""
    plat = (sys.platform if platform is None else platform).lower()
    return plat.startswith("win")


def is_linux(platform: Optional[str] = None) -> bool:
    """Return True when running on (or targeting) Linux."""
    plat = (sys.platform if platform is None else platform).lower()
    return plat.startswith("linux")


def is_macos(platform: Optional[str] = None) -> bool:
    """Return True when running on (or targeting) macOS."""
    plat = (sys.platform if platform is None else platform).lower()
    return plat.startswith("darwin")


DEFAULT_MACOS_VOLUMES_ROOT = Path("/Volumes")


def iter_macos_volumes(volumes_root: Optional[Path] = None) -> list[Path]:
    """Return mounted non-boot subdirectories under /Volumes (read-only).

    Skips hidden ``.`` entries, non-directories, and symlinks pointing to ``/``
    (such as macOS's ``/Volumes/Macintosh HD -> /`` boot symlink).
    """
    root = Path(volumes_root) if volumes_root is not None else DEFAULT_MACOS_VOLUMES_ROOT
    try:
        if not root.is_dir():
            return []
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    volumes: list[Path] = []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_symlink():
                try:
                    link_target = os.readlink(entry)
                    if link_target == "/":
                        continue
                except OSError:
                    pass
                try:
                    if str(entry.resolve()) == "/":
                        continue
                except OSError:
                    continue
            if entry.is_dir():
                volumes.append(entry)
        except OSError:
            continue
    return volumes


def _resolve_home(home: Optional[Path]) -> Path:
    if home is None:
        return Path.home()
    return home if isinstance(home, Path) else Path(home)


def app_data_dir(
    app_name: str = "DJCU2-Win",
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return the platform-native per-user application data directory.

    - Windows: ``%LOCALAPPDATA%\\<app_name>`` (fallback ``~/AppData/Local/<app_name>``).
    - macOS: ``~/Library/Application Support/<app_name>``.
    - Linux/POSIX: ``$XDG_DATA_HOME/<app_name.lower()>`` (fallback ``~/.local/share/<app_name.lower()>``).
    """
    environ = os.environ if env is None else env
    user_home = _resolve_home(home)
    if is_windows(platform):
        local_app_data = (environ.get("LOCALAPPDATA") or "").strip()
        if local_app_data:
            return Path(local_app_data) / app_name
        return user_home / "AppData" / "Local" / app_name
    if is_macos(platform):
        return user_home / "Library" / "Application Support" / app_name

    posix_name = app_name.strip().lower() or "djcu2-win"
    xdg_data = (environ.get("XDG_DATA_HOME") or "").strip()
    if xdg_data:
        return Path(xdg_data) / posix_name
    return user_home / ".local" / "share" / posix_name


def app_config_dir(
    app_name: str = "DJCU2-Win",
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return the platform-native per-user application configuration directory.

    - Windows: ``%LOCALAPPDATA%\\<app_name>`` (fallback ``~/AppData/Local/<app_name>``).
    - macOS: ``~/Library/Application Support/<app_name>``.
    - Linux/POSIX: ``$XDG_CONFIG_HOME/<app_name.lower()>`` (fallback ``~/.config/<app_name.lower()>``).
    """
    environ = os.environ if env is None else env
    user_home = _resolve_home(home)
    if is_windows(platform):
        local_app_data = (environ.get("LOCALAPPDATA") or "").strip()
        if local_app_data:
            return Path(local_app_data) / app_name
        return user_home / "AppData" / "Local" / app_name
    if is_macos(platform):
        return user_home / "Library" / "Application Support" / app_name

    posix_name = app_name.strip().lower() or "djcu2-win"
    xdg_config = (environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg_config:
        return Path(xdg_config) / posix_name
    return user_home / ".config" / posix_name


def _unescape_proc_mount_field(value: str) -> str:
    return _PROC_MOUNT_ESCAPE_RE.sub(
        lambda m: _PROC_MOUNT_ESCAPES[m.group(1)],
        value,
    )


def parse_proc_mounts(mounts_text: str) -> list[tuple[str, str, str]]:
    """Parse ``/proc/mounts`` lines into ``(device, mountpoint, fstype)`` tuples.

    Unescapes kernel octal escape sequences (``\\040``, ``\\011``, ``\\012``, ``\\134``).
    """
    entries: list[tuple[str, str, str]] = []
    for raw_line in (mounts_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        device = _unescape_proc_mount_field(parts[0])
        mountpoint = _unescape_proc_mount_field(parts[1])
        fstype = _unescape_proc_mount_field(parts[2])
        entries.append((device, mountpoint, fstype))
    return entries


def is_linux_pseudo_filesystem(fstype: str) -> bool:
    """Return True if ``fstype`` is a Linux virtual/pseudo filesystem."""
    ft = (fstype or "").strip().lower()
    if not ft:
        return True
    if ft in _LINUX_PSEUDO_FSTYPES:
        return True
    if ft.startswith("fuse.gvfs"):
        return True
    return False


def is_linux_system_mount(mountpoint: str) -> bool:
    """Return True if ``mountpoint`` is an OS/system mount rather than user/removable media."""
    norm = (mountpoint or "").strip().replace("\\", "/")
    if not norm:
        return True
    trimmed = norm.rstrip("/") or "/"
    if trimmed in _LINUX_SYSTEM_MOUNTS:
        return True
    if any(trimmed.startswith(prefix) for prefix in _LINUX_SYSTEM_MOUNT_PREFIXES):
        return True
    if trimmed.startswith("/run/") and not trimmed.startswith("/run/media/"):
        return True
    return False


def _current_username() -> str:
    user = (os.environ.get("USER") or os.environ.get("LOGNAME") or "").strip()
    if user:
        return user
    try:
        return getpass.getuser()
    except Exception:
        return ""


def _volume_dedup_key(path: Path) -> str:
    key = path.as_posix().rstrip("/") or "/"
    return key.lower() if os.name == "nt" else key


def iter_mounted_volumes(
    *,
    platform: Optional[str] = None,
    proc_mounts_path: Optional[Path] = None,
    volumes_root: Optional[Path] = None,
) -> list[Path]:
    """Return mounted user/removable volume roots for the current or requested platform.

    - Windows: existing drive roots ``A:\\``..``Z:\\``.
    - macOS: mounted non-boot subdirectories under ``/Volumes`` (or ``volumes_root``).
    - Linux: user/removable mountpoints from ``/proc/mounts`` (excluding virtual
      pseudo-filesystems and OS system mounts) plus existing subdirectories under
      ``/media/<user>``, ``/run/media/<user>``, and ``/mnt``, deduplicated cleanly.
    """
    if is_windows(platform):
        win_volumes: list[Path] = []
        for letter in string.ascii_uppercase:
            root = Path(f"{letter}:\\")
            try:
                if root.exists():
                    win_volumes.append(root)
            except OSError:
                continue
        return win_volumes

    if is_macos(platform):
        return iter_macos_volumes(volumes_root=volumes_root)

    volumes: list[Path] = []
    seen: set[str] = set()

    def _add(candidate: Path) -> None:
        key = _volume_dedup_key(candidate)
        if key not in seen:
            seen.add(key)
            volumes.append(candidate)

    mounts_file = proc_mounts_path if proc_mounts_path is not None else Path("/proc/mounts")
    try:
        if mounts_file.is_file():
            text = mounts_file.read_text(encoding="utf-8", errors="replace")
            for _device, mountpoint, fstype in parse_proc_mounts(text):
                if is_linux_pseudo_filesystem(fstype):
                    continue
                if is_linux_system_mount(mountpoint):
                    continue
                _add(Path(mountpoint))
    except OSError:
        pass

    user = _current_username()
    scan_parents: list[Path] = []
    if user:
        scan_parents.append(Path("/media") / user)
        scan_parents.append(Path("/run/media") / user)
    scan_parents.append(Path("/mnt"))

    for parent in scan_parents:
        try:
            if not parent.is_dir():
                continue
            for child in sorted(parent.iterdir()):
                try:
                    if child.is_dir():
                        _add(child)
                except OSError:
                    continue
        except OSError:
            continue

    return volumes

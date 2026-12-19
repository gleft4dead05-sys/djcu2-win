"""Abstract base class and capability descriptors for DJ library format adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import os
from pathlib import Path
import sys
from typing import Iterable, Optional
from urllib.parse import quote, unquote

from djcu2.core.model import ConversionOptions, FormatId, Library, TargetResult

_WINE_SKIP_USERS = frozenset({"public", "default", "default user", "all users"})
DEFAULT_VOLUMES_ROOT = Path("/Volumes")


def is_macos_platform() -> bool:
    """Return True when running on macOS (respects runtime sys.platform patching)."""
    return sys.platform.startswith("darwin")


def iter_macos_volumes(volumes_root: Optional[Path] = None) -> list[Path]:
    """Return mounted non-boot subdirectories under /Volumes (read-only)."""
    from djcu2.core import platform_paths

    root = Path(volumes_root) if volumes_root is not None else DEFAULT_VOLUMES_ROOT
    return platform_paths.iter_macos_volumes(volumes_root=root)


def is_linux_platform() -> bool:
    """Return True when running on Linux (respects runtime sys.platform patching)."""
    return sys.platform.startswith("linux")


def is_windows_platform() -> bool:
    """Return True when running on Windows (respects runtime sys.platform patching)."""
    return sys.platform.startswith("win")


def is_windows_drive_path(path: str) -> bool:
    """Return True if path begins with a Windows drive letter (e.g. 'C:\\' or 'C:/')."""
    return len(path) >= 2 and path[0].isalpha() and path[1] == ":"


def is_unc_path(path: str) -> bool:
    """Return True if path is a Windows UNC share path ('\\\\server\\...' or '//server/...')."""
    return path.startswith("\\\\") or path.startswith("//")


def is_posix_abs_path(path: str) -> bool:
    """Return True if path is a POSIX absolute path (starts with single '/', not UNC or '/C:')."""
    if not path.startswith("/") or path.startswith("//"):
        return False
    if len(path) >= 3 and path[1].isalpha() and path[2] == ":":
        return False
    return True


def file_uri_to_path(uri: str) -> str:
    """Convert a file:// URI to a Windows, UNC, or POSIX local path without corrupting slashes."""
    if not uri:
        return ""
    raw = uri.strip()
    if not raw.lower().startswith("file://"):
        return raw

    rest = raw[7:]
    low_rest = rest.lower()
    if low_rest.startswith("localhost/"):
        # Keep the leading '/' after 'localhost' so POSIX paths stay '/home/...'
        rest = rest[len("localhost") :]
    elif low_rest == "localhost":
        rest = ""
    elif not rest.startswith("/"):
        # file://server/share/track.wav -> UNC path
        decoded_unc = unquote(rest)
        return "\\\\" + decoded_unc.lstrip("/").replace("/", "\\")

    decoded = unquote(rest)
    if decoded.startswith("//"):
        return "\\\\" + decoded.lstrip("/").replace("/", "\\")

    # Windows drive URI: /C:/Music/... or C:/Music/...
    if len(decoded) >= 3 and decoded[0] == "/" and decoded[1].isalpha() and decoded[2] == ":":
        return decoded[1:].replace("/", "\\")
    if is_windows_drive_path(decoded):
        return decoded.replace("/", "\\")

    # POSIX path: preserve leading '/' and forward slashes
    if decoded and not decoded.startswith("/"):
        decoded = "/" + decoded
    return decoded


def path_to_file_uri(path: str) -> str:
    """Convert a Windows, UNC, or POSIX path into a Rekordbox/iTunes-compatible file://localhost/ URI."""
    if not path:
        return ""
    stripped = path.strip()
    if stripped.lower().startswith("file://"):
        local = file_uri_to_path(stripped)
        if local:
            stripped = local

    if is_unc_path(stripped):
        unc_body = stripped.replace("\\", "/").lstrip("/")
        encoded = quote(unc_body, safe="/:")
        return f"file://localhost//{encoded}"

    norm = stripped.replace("\\", "/")
    if len(norm) >= 3 and norm[0] == "/" and norm[1].isalpha() and norm[2] == ":":
        norm = norm[1:]
    encoded = quote(norm, safe="/:")
    if not encoded.startswith("/"):
        return f"file://localhost/{encoded}"
    return f"file://localhost{encoded}"


def iter_wine_user_dirs(home: Optional[Path] = None) -> list[Path]:
    """Return existing Wine / Proton drive_c/users/<user> directories on Linux (read-only)."""
    user_home = home if home is not None else Path.home()
    prefixes: list[Path] = []
    wine_env = (os.environ.get("WINEPREFIX") or "").strip()
    if wine_env:
        prefixes.append(Path(wine_env))
    prefixes.append(user_home / ".wine")

    preferred_names = {
        n.lower()
        for n in (os.environ.get("USER") or "", user_home.name)
        if n
    }

    found: list[Path] = []
    seen: set[str] = set()
    for prefix in prefixes:
        users_root = prefix / "drive_c" / "users"
        try:
            if not users_root.is_dir():
                continue
            entries = sorted(users_root.iterdir(), key=lambda p: (p.name.lower() not in preferred_names, p.name.lower()))
            for entry in entries:
                if entry.name.lower() in _WINE_SKIP_USERS:
                    continue
                try:
                    if entry.is_dir():
                        key = str(entry)
                        if key not in seen:
                            seen.add(key)
                            found.append(entry)
                except OSError:
                    continue
        except OSError:
            continue
    return found


def dedup_paths(paths: Iterable[Path | str]) -> list[str]:
    """Deduplicate path strings preserving order (case-insensitive on Windows, case-sensitive on POSIX)."""
    case_fold = is_windows_platform()
    seen: set[str] = set()
    out: list[str] = []
    for item in paths:
        s = str(item)
        key = s.lower() if case_fold else s
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


@dataclass
class AdapterCapabilities:
    """Feature matrix describing what a DJ format adapter supports."""

    can_read: bool = True
    can_write: bool = True
    supports_hot_cues: bool = True
    supports_memory_cues: bool = False
    supports_loops: bool = True
    supports_dynamic_beatgrid: bool = False
    supports_track_colors: bool = True
    supports_cue_colors: bool = True
    supports_nested_playlists: bool = True
    default_extension: str = ""
    is_directory_target: bool = False


class BaseAdapter(ABC):
    """Base interface implemented by all 9 DJ format adapters."""

    format_id: FormatId
    display_name: str = ""
    description: str = ""
    capabilities: AdapterCapabilities = AdapterCapabilities()

    @abstractmethod
    def read(self, source_path: str) -> Library:
        """Read a DJ library from disk (strictly read-only) into canonical Library."""

    @abstractmethod
    def write(
        self,
        library: Library,
        target_path: str,
        options: ConversionOptions,
    ) -> TargetResult:
        """Write canonical Library into the target format at target_path."""

    def detect_default_paths(self) -> list[str]:
        """Return existing default library paths detected on this machine (Windows, Linux, or macOS)."""
        return []

    def default_export_path(self, base_dir: Optional[str] = None) -> str:
        """Return a sensible default export path under base_dir."""
        root = Path(base_dir) if base_dir else (Path.home() / "Music" / "DJCU2-Exports")
        if self.capabilities.is_directory_target:
            return str(root / self.format_id.value)
        ext = self.capabilities.default_extension or ".dat"
        if not ext.startswith("."):
            ext = "." + ext
        return str(root / f"{self.format_id.value}_export{ext}")

"""Abstract base class and capability descriptors for DJ library format adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from djcu2.core.model import ConversionOptions, FormatId, Library, TargetResult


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
    """Base interface implemented by all 8 DJ format adapters."""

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
        """Return existing default library paths detected on this Windows machine."""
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

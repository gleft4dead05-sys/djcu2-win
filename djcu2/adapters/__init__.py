"""Lazy adapter registry for DJCU2-Win."""

from __future__ import annotations

import importlib
from typing import Union

from djcu2.adapters.base import AdapterCapabilities, BaseAdapter, iter_macos_volumes
from djcu2.core.model import FormatId

ADAPTER_SPECS: dict[FormatId, tuple[str, str]] = {
    FormatId.REKORDBOX_XML: ("djcu2.adapters.rekordbox_xml", "RekordboxXMLAdapter"),
    FormatId.REKORDBOX_USB: ("djcu2.adapters.rekordbox_usb", "RekordboxUSBAdapter"),
    FormatId.TRAKTOR_NML: ("djcu2.adapters.traktor_nml", "TraktorNMLAdapter"),
    FormatId.SERATO: ("djcu2.adapters.serato", "SeratoAdapter"),
    FormatId.VIRTUALDJ: ("djcu2.adapters.virtualdj", "VirtualDJAdapter"),
    FormatId.ENGINE_DJ: ("djcu2.adapters.engine_dj", "EngineDJAdapter"),
    FormatId.DJAY_PRO: ("djcu2.adapters.djay_itunes", "DjayProAdapter"),
    FormatId.ITUNES_XML: ("djcu2.adapters.djay_itunes", "ITunesXMLAdapter"),
    FormatId.DJCU_ARCHIVE: ("djcu2.adapters.archive", "DJCUArchiveAdapter"),
}


def _coerce_format_id(fmt: Union[FormatId, str]) -> FormatId:
    if isinstance(fmt, FormatId):
        return fmt
    return FormatId(str(fmt).strip().lower())


def get_adapter(fmt: Union[FormatId, str]) -> BaseAdapter:
    """Dynamically import and instantiate the adapter for fmt."""
    format_id = _coerce_format_id(fmt)
    if format_id not in ADAPTER_SPECS:
        raise KeyError(f"Unsupported format: {fmt!r}")
    module_name, class_name = ADAPTER_SPECS[format_id]
    module = importlib.import_module(module_name)
    cls = getattr(module, class_name)
    return cls()


def list_adapters() -> list[BaseAdapter]:
    """Instantiate and return all currently available registered adapters."""
    adapters: list[BaseAdapter] = []
    for fmt, (module_name, class_name) in ADAPTER_SPECS.items():
        try:
            module = importlib.import_module(module_name)
            cls = getattr(module, class_name)
            adapters.append(cls())
        except ModuleNotFoundError as exc:
            # Skip sibling adapter modules not yet created on disk
            if exc.name == module_name:
                continue
            raise
    return adapters


def detect_all_sources() -> dict[FormatId, list[str]]:
    """Scan default platform locations for all available DJ library adapters (read-only)."""
    detected: dict[FormatId, list[str]] = {}
    for adapter in list_adapters():
        try:
            paths = adapter.detect_default_paths()
        except Exception:
            paths = []
        detected[adapter.format_id] = list(paths)
    return detected


__all__ = [
    "ADAPTER_SPECS",
    "AdapterCapabilities",
    "BaseAdapter",
    "detect_all_sources",
    "get_adapter",
    "iter_macos_volumes",
    "list_adapters",
]

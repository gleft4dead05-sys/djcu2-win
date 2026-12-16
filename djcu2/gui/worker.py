"""Asynchronous QThread workers for non-blocking library scanning and conversion."""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QObject, QThread, Signal

from djcu2.adapters import get_adapter
from djcu2.core.engine import ConversionEngine
from djcu2.core.model import ConversionOptions, FormatId, Library


class ScanWorker(QThread):
    """Background worker that reads a DJ library via its format adapter."""

    progress_message = Signal(str)
    finished_library = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        source_format: FormatId,
        source_path: str,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.source_format = source_format
        self.source_path = source_path

    def run(self) -> None:
        try:
            self.progress_message.emit(
                f"Scanning {self.source_format.value} library at {self.source_path}..."
            )
            adapter = get_adapter(self.source_format)
            library = adapter.read(self.source_path)
            self.finished_library.emit(library)
        except Exception as exc:
            self.failed.emit(str(exc))


class ConvertWorker(QThread):
    """Background worker running ConversionEngine across all selected targets."""

    progress_updated = Signal(int, int, str)
    finished_report = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        source_format: Optional[FormatId],
        source_path: str,
        targets: list[tuple[FormatId, str]],
        options: ConversionOptions,
        source_library: Optional[Library] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.source_format = source_format
        self.source_path = source_path
        self.targets = list(targets)
        self.options = options
        self.source_library = source_library

    def run(self) -> None:
        try:
            engine = ConversionEngine()

            def _cb(current: int, total: int, message: str) -> None:
                self.progress_updated.emit(current, total, message)

            if self.source_library is not None:
                report = engine.convert_library(
                    source_library=self.source_library,
                    targets=self.targets,
                    options=self.options,
                    progress_cb=_cb,
                )
            else:
                if self.source_format is None:
                    raise ValueError("Source format is required when no library is loaded.")
                report = engine.convert(
                    source_format=self.source_format,
                    source_path=self.source_path,
                    targets=self.targets,
                    options=self.options,
                    progress_cb=_cb,
                )
            self.finished_report.emit(report)
        except Exception as exc:
            self.failed.emit(str(exc))

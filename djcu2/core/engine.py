"""Conversion engine orchestrating read, filtering, MIK enrichment, backup, and multi-target writes."""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from djcu2.adapters import get_adapter
from djcu2.core.backup import BackupManager
from djcu2.core.loudness import LoudnessNormalizer, write_replaygain_tags
from djcu2.core.mik import MixedInKeyEnricher
from djcu2.core.model import (
    ConversionOptions,
    ConversionReport,
    FormatId,
    Library,
    NormalizationMode,
    TargetResult,
)
from djcu2.core.translate import prepare_library_for_conversion

ProgressCallback = Callable[[int, int, str], None]


class ConversionEngine:
    """Read-once, backup-first, multi-target DJ library conversion engine."""

    def convert(
        self,
        source_format: FormatId,
        source_path: str,
        targets: list[tuple[FormatId, str]],
        options: Optional[ConversionOptions] = None,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> ConversionReport:
        """Read source library strictly read-only and convert into all requested targets."""
        opts = options or ConversionOptions()
        if progress_cb:
            progress_cb(0, max(1, len(targets)), f"Reading {source_format.value} source...")
        source_adapter = get_adapter(source_format)
        source_library = source_adapter.read(source_path)
        return self.convert_library(
            source_library=source_library,
            targets=targets,
            options=opts,
            progress_cb=progress_cb,
        )

    def convert_library(
        self,
        source_library: Library,
        targets: list[tuple[FormatId, str]],
        options: Optional[ConversionOptions] = None,
        progress_cb: Optional[ProgressCallback] = None,
    ) -> ConversionReport:
        """Convert an already-loaded Library into all requested target formats."""
        opts = options or ConversionOptions()
        started_at = datetime.now(timezone.utc).isoformat()
        total_source_tracks = len(source_library.tracks)

        if opts.selected_playlists is not None:
            working_lib = source_library.filter_by_playlists(set(opts.selected_playlists))
        else:
            working_lib = copy.deepcopy(source_library)

        mik_enriched_tracks = 0
        if opts.enrich_mixed_in_key:
            enricher = MixedInKeyEnricher()
            mik_enriched_tracks = enricher.enrich_library(
                working_lib,
                override_key=opts.mik_override_key,
                import_cues=opts.mik_import_cues,
            )

        # Playlist filtering has already been applied above before MIK enrichment.
        prep_opts = replace(opts, selected_playlists=None)
        prepared_lib = prepare_library_for_conversion(working_lib, prep_opts)
        selected_tracks = len(prepared_lib.tracks)

        tracks_normalized_metadata = 0
        tracks_normalized_audio = 0
        if opts.normalization_mode != NormalizationMode.OFF:
            normalizer = LoudnessNormalizer()
            measurements = {}
            if opts.normalization_mode in (NormalizationMode.METADATA, NormalizationMode.BOTH):
                if progress_cb:
                    progress_cb(0, max(1, len(targets)), "Measuring track loudness...")
                tracks_normalized_metadata, measurements = normalizer.analyze_library(
                    prepared_lib,
                    target_lufs=opts.target_lufs,
                    true_peak_dbtp=opts.true_peak_dbtp,
                    write_replaygain_tags_to_files=(
                        opts.write_replaygain_tags
                        and opts.normalization_mode == NormalizationMode.METADATA
                    ),
                    dry_run=opts.dry_run,
                )

            if opts.normalization_mode in (NormalizationMode.AUDIO, NormalizationMode.BOTH):
                if opts.normalized_audio_dir:
                    norm_out_dir = Path(opts.normalized_audio_dir)
                elif targets:
                    first_target = Path(targets[0][1])
                    base_dir = first_target if first_target.suffix == "" else first_target.parent
                    norm_out_dir = base_dir / "DJCU2_Normalized_Audio"
                else:
                    norm_out_dir = Path("DJCU2_Normalized_Audio")

                if progress_cb:
                    progress_cb(0, max(1, len(targets)), "Normalizing audio files...")
                tracks_normalized_audio = normalizer.normalize_library_audio(
                    prepared_lib,
                    norm_out_dir,
                    target_lufs=opts.target_lufs,
                    true_peak_dbtp=opts.true_peak_dbtp,
                    dry_run=opts.dry_run,
                    measurements=measurements,
                )
                if opts.write_replaygain_tags and not opts.dry_run:
                    for track in prepared_lib.tracks.values():
                        dst_audio = Path(track.file_path) if track.file_path else None
                        if dst_audio and dst_audio.is_file():
                            write_replaygain_tags(
                                dst_audio,
                                gain_db=0.0,
                                true_peak_dbtp=track.true_peak_dbtp,
                                loudness_lufs=track.loudness_lufs,
                            )

        backup_mgr = BackupManager(opts.backup_dir)
        results: list[TargetResult] = []
        total_targets = len(targets)

        for idx, (target_format, target_path) in enumerate(targets):
            if progress_cb:
                progress_cb(idx, max(1, total_targets), f"Writing {target_format.value}...")
            backup_path: Optional[str] = None
            try:
                if opts.create_backup and not opts.dry_run:
                    backup_path = backup_mgr.create_backup(target_path, target_format)
                adapter = get_adapter(target_format)
                res = adapter.write(prepared_lib, target_path, opts)
                if backup_path and not res.backup_path:
                    res.backup_path = backup_path
                results.append(res)
            except Exception as exc:
                results.append(
                    TargetResult(
                        target_format=target_format,
                        target_path=target_path,
                        success=False,
                        backup_path=backup_path,
                        error=str(exc),
                        dry_run=opts.dry_run,
                    )
                )

        if progress_cb:
            progress_cb(max(1, total_targets), max(1, total_targets), "Conversion finished")

        finished_at = datetime.now(timezone.utc).isoformat()
        return ConversionReport(
            source_format=source_library.source_format,
            source_path=source_library.source_path,
            started_at=started_at,
            finished_at=finished_at,
            total_source_tracks=total_source_tracks,
            selected_tracks=selected_tracks,
            mik_enriched_tracks=mik_enriched_tracks,
            tracks_normalized_metadata=tracks_normalized_metadata,
            tracks_normalized_audio=tracks_normalized_audio,
            results=results,
        )

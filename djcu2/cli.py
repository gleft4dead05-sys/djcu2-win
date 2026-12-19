"""Command-line interface for DJCU2-Win."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
from typing import Optional

from djcu2 import __version__
from djcu2.adapters import detect_all_sources, get_adapter
from djcu2.core.backup import BackupManager
from djcu2.core.demo import create_demo_library
from djcu2.core.engine import ConversionEngine
from djcu2.core.mashup_finder import (
    TransitionTechnique,
    export_mashups_csv,
    export_mashups_markdown,
    export_transitions_csv,
    export_transitions_markdown,
    find_mashups,
    find_transitions,
)
from djcu2.core.model import (
    ConversionOptions,
    CueType,
    FormatId,
    Library,
    NormalizationMode,
    PathRemapRule,
)
from djcu2.core.set_designer import (
    DJSet,
    EnergyCurvePreset,
    analyze_set,
    auto_order_set,
    build_set_library,
    design_set_around_playlist,
    export_m3u8,
    export_set_sheet_html,
    export_set_sheet_markdown,
    write_set_to_dj_apps,
)
from djcu2.core.updater import (
    UpdateStatus,
    check_for_updates,
    download_update_asset,
    load_update_settings,
    save_update_settings,
)
from djcu2.core.usb import (
    DualUSBOptions,
    DualUSBSyncEngine,
    DualUSBSyncMode,
    detect_usb_drives,
    inspect_usb_target,
)


def _parse_format(value: str) -> FormatId:
    try:
        return FormatId(value.strip().lower())
    except ValueError as exc:
        valid = ", ".join(f.value for f in FormatId)
        raise argparse.ArgumentTypeError(
            f"Unknown format {value!r}. Valid formats: {valid}"
        ) from exc


def _parse_target_spec(spec: str, out_dir: Optional[str]) -> tuple[FormatId, str]:
    if "=" in spec:
        fmt_str, path_str = spec.split("=", 1)
        fmt = _parse_format(fmt_str)
        return fmt, path_str.strip()
    fmt = _parse_format(spec)
    adapter = get_adapter(fmt)
    return fmt, adapter.default_export_path(out_dir)


def _parse_remap_spec(spec: str) -> PathRemapRule:
    if "=" not in spec:
        raise argparse.ArgumentTypeError(f"Remap rule must be SRC=DST, got {spec!r}")
    src, dst = spec.split("=", 1)
    return PathRemapRule(source_prefix=src, target_prefix=dst)


def _summarize_library(lib: Library) -> dict:
    hot_cues = 0
    memory_cues = 0
    loops = 0
    dynamic_grids = 0
    for t in lib.tracks.values():
        if t.beatgrid.is_dynamic:
            dynamic_grids += 1
        for c in t.cues:
            if c.cue_type == CueType.LOOP or c.is_loop:
                loops += 1
            elif c.cue_type == CueType.MEMORY_CUE:
                memory_cues += 1
            elif c.cue_type == CueType.HOT_CUE:
                hot_cues += 1
    playlists = [{"path": p, "tracks": len(node.track_ids)} for p, node in lib.root_playlist.iter_playlists()]
    return {
        "source_format": lib.source_format.value,
        "source_path": lib.source_path,
        "tracks": len(lib.tracks),
        "playlists": playlists,
        "hot_cues": hot_cues,
        "memory_cues": memory_cues,
        "loops": loops,
        "dynamic_beatgrids": dynamic_grids,
        "warnings": list(lib.warnings),
    }


def _cmd_detect(args: argparse.Namespace) -> int:
    detected = detect_all_sources()
    if args.json:
        print(json.dumps({k.value: v for k, v in detected.items()}, indent=2))
        return 0
    print("Detected DJ libraries:")
    for fmt, paths in detected.items():
        if paths:
            for p in paths:
                print(f"  [{fmt.value}] {p}")
        else:
            print(f"  [{fmt.value}] (none detected)")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    fmt = _parse_format(args.format)
    adapter = get_adapter(fmt)
    lib = adapter.read(args.path)
    summary = _summarize_library(lib)
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    print(f"Format:            {summary['source_format']}")
    print(f"Source Path:       {summary['source_path']}")
    print(f"Tracks:            {summary['tracks']}")
    print(f"Hot Cues:          {summary['hot_cues']}")
    print(f"Memory Cues:       {summary['memory_cues']}")
    print(f"Loops:             {summary['loops']}")
    print(f"Dynamic Beatgrids: {summary['dynamic_beatgrids']}")
    print(f"Playlists ({len(summary['playlists'])}):")
    for pl in summary["playlists"]:
        print(f"  - {pl['path']} ({pl['tracks']} tracks)")
    if summary["warnings"]:
        print("Warnings:")
        for w in summary["warnings"]:
            print(f"  ! {w}")
    return 0


def _build_conversion_options(args: argparse.Namespace) -> ConversionOptions:
    remaps = [_parse_remap_spec(r) for r in (args.remap or [])]
    return ConversionOptions(
        selected_playlists=args.playlist if args.playlist else None,
        incremental_merge=not args.no_merge,
        include_hot_cues=not args.no_hot_cues,
        include_memory_cues=not args.no_memory_cues,
        include_loops=not args.no_loops,
        include_beatgrids=not args.no_beatgrids,
        include_colors=not args.no_colors,
        include_ratings_plays=not args.no_ratings,
        include_playlists=not args.no_playlists,
        key_format=args.key_format,
        enrich_mixed_in_key=args.mik,
        mik_override_key=args.mik_override_key,
        cue_offset_ms=args.cue_offset_ms,
        path_remaps=remaps,
        create_backup=not args.no_backup,
        backup_dir=args.backup_dir,
        dry_run=args.dry_run,
        bundle_audio_in_archive=getattr(args, "bundle_audio", False),
        normalization_mode=NormalizationMode(getattr(args, "normalize", "off")),
        target_lufs=float(getattr(args, "target_lufs", -9.0)),
        true_peak_dbtp=float(getattr(args, "true_peak", -1.0)),
        write_replaygain_tags=bool(getattr(args, "write_replaygain_tags", False)),
        normalized_audio_dir=getattr(args, "normalize_audio_dir", None),
    )


def _output_report(report, args: argparse.Namespace) -> int:
    if getattr(args, "report_json", None):
        Path(args.report_json).write_text(
            json.dumps(report.to_dict(), indent=2), encoding="utf-8"
        )
    if getattr(args, "report_md", None):
        Path(args.report_md).write_text(report.to_markdown(), encoding="utf-8")

    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.to_markdown())

    return 0 if all(r.success for r in report.results) else 1


def _cmd_convert(args: argparse.Namespace) -> int:
    if not args.demo and (not args.source_format or not args.source):
        print("Error: --from and --source are required unless --demo is passed.", file=sys.stderr)
        return 2
    targets = [_parse_target_spec(spec, args.out_dir) for spec in args.to]
    options = _build_conversion_options(args)
    engine = ConversionEngine()
    if args.demo:
        lib = create_demo_library()
        report = engine.convert_library(lib, targets, options)
    else:
        src_fmt = _parse_format(args.source_format)
        report = engine.convert(src_fmt, args.source, targets, options)
    return _output_report(report, args)


def _cmd_demo(args: argparse.Namespace) -> int:
    lib = create_demo_library()
    if not args.to:
        summary = _summarize_library(lib)
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(f"Demo Library: {summary['tracks']} tracks, {len(summary['playlists'])} playlists")
            print(f"Dynamic beatgrids: {summary['dynamic_beatgrids']}, Hot cues: {summary['hot_cues']}, Loops: {summary['loops']}")
            for pl in summary["playlists"]:
                print(f"  - {pl['path']} ({pl['tracks']} tracks)")
        return 0
    targets = [_parse_target_spec(spec, args.out_dir) for spec in args.to]
    options = ConversionOptions(
        key_format=args.key_format,
        dry_run=args.dry_run,
        create_backup=not args.no_backup,
        backup_dir=args.backup_dir,
    )
    report = ConversionEngine().convert_library(lib, targets, options)
    return _output_report(report, args)


def _cmd_backups(args: argparse.Namespace) -> int:
    mgr = BackupManager(args.backup_dir)
    entries = mgr.list_backups()
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "backup_id": e.backup_id,
                        "backup_path": e.backup_path,
                        "original_path": e.original_path,
                        "format_name": e.format_name,
                        "created_at": e.created_at,
                        "is_directory": e.is_directory,
                        "size_bytes": e.size_bytes,
                    }
                    for e in entries
                ],
                indent=2,
            )
        )
        return 0
    if not entries:
        print(f"No backups found in {mgr.backup_root}")
        return 0
    print(f"Backups in {mgr.backup_root}:")
    for e in entries:
        kind = "DIR" if e.is_directory else "FILE"
        print(f"  - [{e.created_at}] ({e.format_name or kind}) {e.original_path} -> {e.backup_path}")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    mgr = BackupManager(args.backup_dir)
    restored = mgr.restore_backup(args.backup_path, restore_to=args.to)
    print(f"Restored backup to: {restored}")
    return 0


def _cmd_gui(args: argparse.Namespace) -> int:
    from djcu2.gui.main_window import launch_gui

    return int(launch_gui() or 0)


def _print_usb_drive_info(info) -> None:
    free_gb = info.free_bytes / (1024.0**3)
    total_gb = info.total_bytes / (1024.0**3)
    print(f"Drive:         {info.root_path}")
    print(f"  Label:       {info.label or '(Unlabeled)'}")
    print(f"  Filesystem:  {info.filesystem or 'Unknown'} ({info.drive_type})")
    print(f"  Capacity:    {free_gb:.2f} GB free / {total_gb:.2f} GB total")
    print(f"  Rekordbox:   {'Yes' if info.has_rekordbox else 'No'}" + (f" ({info.rekordbox_pdb_path})" if info.rekordbox_pdb_path else ""))
    print(f"  Engine DJ:   {'Yes' if info.has_engine_dj else 'No'}" + (f" ({info.engine_db_path})" if info.engine_db_path else ""))
    for w in info.warnings:
        print(f"  ! WARNING: {w}")


def _cmd_usb_drives(args: argparse.Namespace) -> int:
    drives = detect_usb_drives()
    if args.json:
        print(json.dumps([asdict(d) for d in drives], indent=2))
        return 0
    if not drives:
        print("No removable USB drives detected.")
        return 0
    for d in drives:
        _print_usb_drive_info(d)
    return 0


def _cmd_usb_inspect(args: argparse.Namespace) -> int:
    info = inspect_usb_target(args.path)
    if args.json:
        print(json.dumps(asdict(info), indent=2))
        return 0
    _print_usb_drive_info(info)
    return 0


def _cmd_usb_sync(args: argparse.Namespace) -> int:
    usb_root = args.usb_opt or args.usb_root_pos
    if not usb_root:
        print("Error: USB root path is required (pass positional path or --usb PATH).", file=sys.stderr)
        return 2

    mode = DualUSBSyncMode(args.mode)
    source_lib = None
    source_fmt: Optional[FormatId] = None
    source_path: Optional[str] = None

    if mode == DualUSBSyncMode.DUAL_FROM_SOURCE:
        if args.demo:
            source_lib = create_demo_library()
        elif args.source_format and args.source:
            source_fmt = _parse_format(args.source_format)
            source_path = args.source
        else:
            print(
                "Error: --from and --source (or --demo) are required when --mode is dual_from_source.",
                file=sys.stderr,
            )
            return 2

    conv_opts = _build_conversion_options(args)
    usb_opts = DualUSBOptions(
        mode=mode,
        audio_subdir=args.audio_subdir,
        copy_audio_files=not args.no_copy_audio,
        verify_audio_hash=args.verify_hash,
        conversion_options=conv_opts,
    )
    report = DualUSBSyncEngine().sync(
        usb_root=usb_root,
        options=usb_opts,
        source_library=source_lib,
        source_format=source_fmt,
        source_path=source_path,
    )
    if getattr(args, "report_json", None):
        Path(args.report_json).write_text(
            json.dumps(report.to_dict(), indent=2), encoding="utf-8"
        )
    if getattr(args, "report_md", None):
        Path(args.report_md).write_text(report.to_markdown(), encoding="utf-8")

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.to_markdown())
    return 0 if report.success else 1


def _cmd_set_design(args: argparse.Namespace) -> int:
    if args.demo:
        lib = create_demo_library()
    elif args.source_format and args.source:
        src_fmt = _parse_format(args.source_format)
        lib = get_adapter(src_fmt).read(args.source)
    else:
        print("Error: --from and --source are required unless --demo is passed.", file=sys.stderr)
        return 2

    if getattr(args, "around_playlist", None):
        preset = EnergyCurvePreset(args.preset)
        dj_set = design_set_around_playlist(
            lib,
            args.around_playlist,
            mode=args.playlist_mode,
            preset=preset,
            target_duration_min=args.duration_min,
            default_overlap_sec=args.overlap_sec,
            name=args.name,
            max_bridge_tracks=args.max_bridges,
            preserve_anchor_order=bool(args.preserve_playlist_order),
        )
    else:
        if getattr(args, "playlist", None):
            lib = lib.filter_by_playlists(set(args.playlist))

        preset = EnergyCurvePreset(args.preset)
        set_name = args.name or f"Auto-Designed Set ({preset.value})"
        dj_set = auto_order_set(
            list(lib.tracks.values()),
            name=set_name,
            preset=preset,
            start_track_id=args.start_track,
            target_duration_min=args.duration_min,
            default_overlap_sec=args.overlap_sec,
        )
    analysis = analyze_set(dj_set, lib)

    exports: dict = {}
    if args.save_set:
        saved_path = dj_set.save_json(args.save_set)
        exports["set_json"] = str(saved_path)
    if args.export_m3u8:
        m3u_path = export_m3u8(dj_set, lib, args.export_m3u8)
        exports["m3u8"] = str(m3u_path)
    if args.export_sheet_md:
        md_path = Path(args.export_sheet_md)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(export_set_sheet_markdown(dj_set, lib), encoding="utf-8")
        exports["sheet_md"] = str(md_path)
    if args.export_sheet_html:
        html_path = Path(args.export_sheet_html)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(export_set_sheet_html(dj_set, lib), encoding="utf-8")
        exports["sheet_html"] = str(html_path)

    exit_code = 0
    report = None
    if args.to:
        targets = [_parse_target_spec(spec, args.out_dir) for spec in args.to]
        report = write_set_to_dj_apps(
            dj_set,
            lib,
            targets,
            playlist_name=getattr(args, "playlist_name", None),
            folder_path=getattr(args, "folder", None),
            embed_mix_cues=not getattr(args, "no_mix_cues", False),
            incremental_merge=not getattr(args, "no_merge", False),
            ensure_unique_playlist=not getattr(args, "overwrite_playlist", False),
            create_backup=not args.no_backup,
            backup_dir=args.backup_dir,
            dry_run=args.dry_run,
            key_format=args.key_format,
        )
        exports["conversion_report"] = report.to_dict()
        if not all(r.success for r in report.results):
            exit_code = 1

    if args.json:
        print(
            json.dumps(
                {
                    "set": dj_set.to_dict(),
                    "analysis": analysis.to_dict(),
                    "exports": exports,
                },
                indent=2,
            )
        )
    else:
        print(export_set_sheet_markdown(dj_set, lib))
        for label, out_path in exports.items():
            if label != "conversion_report":
                print(f"Exported {label}: {out_path}")
        if report is not None:
            print(report.to_markdown())

    return exit_code


def _cmd_set_write(args: argparse.Namespace) -> int:
    set_path = Path(args.set_file)
    if not set_path.is_file():
        print(f"Error: Set file not found: {set_path}", file=sys.stderr)
        return 2
    dj_set = DJSet.load_json(set_path)

    if args.demo:
        lib = create_demo_library()
    elif args.source_format and args.source:
        src_fmt = _parse_format(args.source_format)
        lib = get_adapter(src_fmt).read(args.source)
    else:
        print("Error: --from and --source are required unless --demo is passed.", file=sys.stderr)
        return 2

    targets: list[tuple[FormatId, str]] = [
        _parse_target_spec(spec, args.out_dir) for spec in (args.to or [])
    ]
    if getattr(args, "all_detected", False):
        seen_targets = {(fmt, str(Path(p))) for fmt, p in targets}
        for fmt, paths in detect_all_sources().items():
            if not paths:
                continue
            adapter = get_adapter(fmt)
            if not adapter.capabilities.can_write:
                continue
            key = (fmt, str(Path(paths[0])))
            if key not in seen_targets:
                targets.append(key)
                seen_targets.add(key)

    if not targets:
        print("Error: Specify at least one --to target or --all-detected.", file=sys.stderr)
        return 2

    report = write_set_to_dj_apps(
        dj_set,
        lib,
        targets,
        playlist_name=args.playlist_name,
        folder_path=args.folder,
        embed_mix_cues=not args.no_mix_cues,
        incremental_merge=not args.no_merge,
        ensure_unique_playlist=not args.overwrite_playlist,
        create_backup=not args.no_backup,
        backup_dir=args.backup_dir,
        dry_run=args.dry_run,
        key_format=args.key_format,
    )
    return _output_report(report, args)


def _safe_print(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:
        fallback = (
            text.replace("\u2192", "->")
            .replace("\u2194", "<->")
            .replace("\u2014", "--")
            .replace("\u2013", "-")
        )
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(fallback.encode(encoding, errors="replace").decode(encoding, errors="replace"))


def _load_cli_library(args: argparse.Namespace) -> Optional[Library]:
    if args.demo:
        return create_demo_library()
    if args.source_format and args.source:
        src_fmt = _parse_format(args.source_format)
        return get_adapter(src_fmt).read(args.source)
    print("Error: --from and --source are required unless --demo is passed.", file=sys.stderr)
    return None


def _cmd_mashup(args: argparse.Namespace) -> int:
    lib = _load_cli_library(args)
    if lib is None:
        return 2

    try:
        candidates = find_mashups(
            lib,
            seed_track_id=args.seed,
            playlist_path=args.playlist,
            min_score=float(args.min_score),
            max_bpm_pct=float(args.max_bpm_pct),
            allow_half_double=not bool(args.no_half_double),
            max_transpose_semitones=int(args.max_transpose),
            role_filter=args.role,
            limit=int(args.limit),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    exports: dict[str, str] = {}
    if args.export_md:
        md_path = Path(args.export_md)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(export_mashups_markdown(candidates), encoding="utf-8")
        exports["markdown"] = str(md_path)
    if args.export_csv:
        csv_path = Path(args.export_csv)
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text(export_mashups_csv(candidates), encoding="utf-8")
        exports["csv"] = str(csv_path)

    if args.json:
        print(
            json.dumps(
                {
                    "mode": "mashup",
                    "count": len(candidates),
                    "candidates": [c.to_dict() for c in candidates],
                    "exports": exports,
                },
                indent=2,
            )
        )
    else:
        _safe_print(export_mashups_markdown(candidates))
        for label, out_path in exports.items():
            _safe_print(f"Exported {label}: {out_path}")
    return 0


def _cmd_transitions(args: argparse.Namespace) -> int:
    lib = _load_cli_library(args)
    if lib is None:
        return 2

    tech = TransitionTechnique(args.technique) if args.technique else None
    try:
        candidates = find_transitions(
            lib,
            seed_track_id=args.seed,
            playlist_path=args.playlist,
            technique_filter=tech,
            min_score=float(args.min_score),
            max_bpm_pct=float(args.max_bpm_pct),
            allow_half_double=not bool(args.no_half_double),
            energy_direction=args.energy,
            limit=int(args.limit),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    exports: dict[str, str] = {}
    if args.export_md:
        md_path = Path(args.export_md)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(export_transitions_markdown(candidates), encoding="utf-8")
        exports["markdown"] = str(md_path)
    if args.export_csv:
        csv_path = Path(args.export_csv)
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text(export_transitions_csv(candidates), encoding="utf-8")
        exports["csv"] = str(csv_path)

    if args.json:
        print(
            json.dumps(
                {
                    "mode": "transitions",
                    "count": len(candidates),
                    "candidates": [c.to_dict() for c in candidates],
                    "exports": exports,
                },
                indent=2,
            )
        )
    else:
        _safe_print(export_transitions_markdown(candidates))
        for label, out_path in exports.items():
            _safe_print(f"Exported {label}: {out_path}")
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    settings = load_update_settings(args.settings_path)
    if args.auto_check is not None:
        settings.auto_check = args.auto_check == "on"
        saved_path = save_update_settings(settings, args.settings_path)
        if args.json:
            print(
                json.dumps(
                    {
                        "auto_check": settings.auto_check,
                        "settings_path": str(saved_path),
                        "settings": settings.to_dict(),
                    },
                    indent=2,
                )
            )
        else:
            state = "enabled" if settings.auto_check else "disabled"
            print(f"Automatic update checks {state} ({saved_path}).")
        return 0

    result = check_for_updates(
        current_version=__version__,
        repo=args.repo or settings.repo,
        manifest_url=args.manifest_url or settings.manifest_url,
        include_prereleases=bool(args.prerelease or settings.include_prereleases),
        skipped_version=settings.skipped_version,
    )
    if result.status != UpdateStatus.ERROR:
        settings.last_checked_at = result.checked_at
        if result.latest_version:
            settings.last_seen_version = result.latest_version
        save_update_settings(settings, args.settings_path)

    payload = result.to_dict()
    downloaded_path: Optional[str] = None
    sha_verified: Optional[bool] = None

    if args.download is not None:
        if not result.update_available:
            if not args.json:
                print(f"No newer update to download (current v{result.current_version}).")
        elif result.preferred_asset is None:
            print("Update found, but no Windows downloadable asset was attached.", file=sys.stderr)
            return 1
        else:
            dest, verified = download_update_asset(
                result.preferred_asset,
                args.download,
                verify_sha256=not args.no_verify,
            )
            downloaded_path = str(dest)
            sha_verified = verified
            payload["downloaded_path"] = downloaded_path
            payload["sha256_verified"] = sha_verified

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0 if result.status != UpdateStatus.ERROR else 1

    if result.status == UpdateStatus.UPDATE_AVAILABLE:
        print(
            f"Update available: DJCU2-Win v{result.latest_version} "
            f"(installed: v{result.current_version})"
        )
        if result.release_url:
            print(f"Release page: {result.release_url}")
        if result.preferred_asset:
            print(f"Package:      {result.preferred_asset.name}")
        if downloaded_path:
            v_str = " (SHA-256 verified)" if sha_verified else ""
            print(f"Downloaded:   {downloaded_path}{v_str}")
        return 0
    if result.status == UpdateStatus.UP_TO_DATE:
        print(f"DJCU2-Win is up to date (v{result.current_version}).")
        return 0
    print(f"Update check failed: {result.error_message}", file=sys.stderr)
    return 1


def _add_common_conversion_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--playlist", action="append", default=None, help="Select playlist path (repeatable)")
    p.add_argument("--no-merge", action="store_true", help="Overwrite target instead of incremental merge")
    p.add_argument("--no-hot-cues", action="store_true")
    p.add_argument("--no-memory-cues", action="store_true")
    p.add_argument("--no-loops", action="store_true")
    p.add_argument("--no-beatgrids", action="store_true")
    p.add_argument("--no-colors", action="store_true")
    p.add_argument("--no-ratings", action="store_true")
    p.add_argument("--no-playlists", action="store_true")
    p.add_argument("--key-format", default="camelot", choices=["camelot", "open_key", "musical", "keep"])
    p.add_argument("--mik", action="store_true", help="Enrich tracks with Mixed In Key tags via mutagen")
    p.add_argument("--mik-override-key", action="store_true")
    p.add_argument("--cue-offset-ms", type=float, default=0.0)
    p.add_argument("--remap", action="append", default=None, help="Path prefix remap SRC=DST")
    p.add_argument("--no-backup", action="store_true")
    p.add_argument("--backup-dir", default=None)
    p.add_argument(
        "--normalize",
        default=NormalizationMode.OFF.value,
        choices=[m.value for m in NormalizationMode],
        help="Volume normalization mode (default: off)",
    )
    p.add_argument(
        "--target-lufs",
        type=float,
        default=-9.0,
        help="Target integrated loudness in LUFS (default: -9.0)",
    )
    p.add_argument(
        "--true-peak",
        type=float,
        default=-1.0,
        help="True peak ceiling in dBTP (default: -1.0)",
    )
    p.add_argument(
        "--write-replaygain-tags",
        action="store_true",
        help="Write ReplayGain 2.0 & DJCU2 loudness tags into audio files",
    )
    p.add_argument(
        "--normalize-audio-dir",
        default=None,
        help="Output directory for normalized audio copies (never modifies source originals)",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--report-json", default=None)
    p.add_argument("--report-md", default=None)
    p.add_argument("--json", action="store_true")


def _add_conversion_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--to", action="append", required=True, help="Target spec FORMAT=PATH or FORMAT")
    p.add_argument("--out-dir", default=None, help="Base output directory when target path is omitted")
    _add_common_conversion_flags(p)
    p.add_argument("--bundle-audio", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="djcu2",
        description="DJCU2-Win: Multi-format DJ library converter for Windows, Linux & macOS",
    )
    parser.add_argument("--version", action="version", version=f"DJCU2-Win {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_detect = sub.add_parser("detect", help="Auto-detect installed DJ libraries on Windows, Linux, or macOS")
    p_detect.add_argument("--json", action="store_true")
    p_detect.set_defaults(func=_cmd_detect)

    p_inspect = sub.add_parser("inspect", help="Inspect a DJ library source read-only")
    p_inspect.add_argument("format", help="Source format ID (e.g. rekordbox_xml, traktor_nml, serato)")
    p_inspect.add_argument("path", help="Path to source file or folder")
    p_inspect.add_argument("--json", action="store_true")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_convert = sub.add_parser("convert", help="Convert a DJ library into one or more target formats")
    p_convert.add_argument("--from", dest="source_format", default=None, help="Source format ID")
    p_convert.add_argument("--source", default=None, help="Source file or directory path")
    p_convert.add_argument("--demo", action="store_true", help="Use built-in 12-track demo library as source")
    _add_conversion_flags(p_convert)
    p_convert.set_defaults(func=_cmd_convert)

    p_demo = sub.add_parser("demo", help="Inspect or export the built-in 12-track demo library")
    p_demo.add_argument("--to", action="append", default=None, help="Target spec FORMAT=PATH or FORMAT")
    p_demo.add_argument("--out-dir", default=None)
    p_demo.add_argument("--key-format", default="camelot", choices=["camelot", "open_key", "musical", "keep"])
    p_demo.add_argument("--no-backup", action="store_true")
    p_demo.add_argument("--backup-dir", default=None)
    p_demo.add_argument("--dry-run", action="store_true")
    p_demo.add_argument("--json", action="store_true")
    p_demo.set_defaults(func=_cmd_demo)

    p_backups = sub.add_parser("backups", help="List timestamped target backups")
    p_backups.add_argument("--backup-dir", default=None)
    p_backups.add_argument("--json", action="store_true")
    p_backups.set_defaults(func=_cmd_backups)

    p_restore = sub.add_parser("restore", help="Restore a timestamped backup")
    p_restore.add_argument("backup_path", help="Backup snapshot directory path")
    p_restore.add_argument("--to", default=None, help="Optional alternate destination path")
    p_restore.add_argument("--backup-dir", default=None)
    p_restore.set_defaults(func=_cmd_restore)

    p_gui = sub.add_parser("gui", help="Launch the PySide6 desktop GUI")
    p_gui.set_defaults(func=_cmd_gui)

    p_usb = sub.add_parser("usb", help="Inspect removable USB drives and sync dual Rekordbox + Engine DJ USBs")
    usb_sub = p_usb.add_subparsers(dest="usb_command")

    p_usb_drives = usb_sub.add_parser("drives", help="Detect mounted removable USB drives")
    p_usb_drives.add_argument("--json", action="store_true")
    p_usb_drives.set_defaults(func=_cmd_usb_drives)

    p_usb_inspect = usb_sub.add_parser("inspect", help="Inspect a USB drive or directory for DJ databases")
    p_usb_inspect.add_argument("path", help="USB drive root or directory path")
    p_usb_inspect.add_argument("--json", action="store_true")
    p_usb_inspect.set_defaults(func=_cmd_usb_inspect)

    p_usb_sync = usb_sub.add_parser("sync", help="Build or update a single-copy Dual Rekordbox + Engine DJ USB")
    p_usb_sync.add_argument("usb_root_pos", nargs="?", default=None, help="Target USB root directory (e.g. E:\\)")
    p_usb_sync.add_argument("--usb", dest="usb_opt", default=None, help="Target USB root directory (alternative to positional)")
    p_usb_sync.add_argument(
        "--mode",
        default=DualUSBSyncMode.DUAL_FROM_SOURCE.value,
        choices=[m.value for m in DualUSBSyncMode],
        help="Dual USB sync workflow mode",
    )
    p_usb_sync.add_argument("--from", dest="source_format", default=None, help="Source format ID (for dual_from_source)")
    p_usb_sync.add_argument("--source", default=None, help="Source library path (for dual_from_source)")
    p_usb_sync.add_argument("--demo", action="store_true", help="Use built-in 12-track demo library as source")
    p_usb_sync.add_argument("--audio-subdir", default="Contents", help="Shared audio subfolder on USB (default: Contents)")
    p_usb_sync.add_argument("--no-copy-audio", action="store_true", help="Skip copying external audio files to USB")
    p_usb_sync.add_argument("--verify-hash", action="store_true", help="Verify SHA-256 hash when checking existing USB audio")
    _add_common_conversion_flags(p_usb_sync)
    p_usb_sync.set_defaults(func=_cmd_usb_sync)

    p_set = sub.add_parser("set", help="Design, analyze, and export harmonic DJ sets")
    parser._set_subparser = p_set  # type: ignore[attr-defined]
    set_sub = p_set.add_subparsers(dest="set_command")

    p_set_design = set_sub.add_parser("design", help="Auto-order and export a DJ set from a library or demo")
    p_set_design.add_argument("--demo", action="store_true", help="Use built-in 12-track demo library")
    p_set_design.add_argument("--from", dest="source_format", default=None, help="Source format ID")
    p_set_design.add_argument("--source", default=None, help="Source file or directory path")
    p_set_design.add_argument("--playlist", action="append", default=None, help="Filter source to playlist path(s)")
    p_set_design.add_argument(
        "--around-playlist",
        default=None,
        help="Design a set around an existing playlist (keeps playlist tracks as anchors and uses the full library for bridges/expansion)",
    )
    p_set_design.add_argument(
        "--playlist-mode",
        default="expand",
        choices=["expand", "reorder_only", "preserve_order"],
        help="Mode when --around-playlist is used (default: expand)",
    )
    p_set_design.add_argument(
        "--max-bridges",
        type=int,
        default=1,
        help="Maximum library bridge tracks inserted per rough transition (default: 1)",
    )
    p_set_design.add_argument(
        "--preserve-playlist-order",
        action="store_true",
        help="Keep anchor playlist tracks in their original relative order when expanding",
    )
    p_set_design.add_argument("--name", default=None, help="Set name")
    p_set_design.add_argument(
        "--preset",
        default=EnergyCurvePreset.WARMUP_PEAK_COOLDOWN.value,
        choices=[p.value for p in EnergyCurvePreset],
        help="Target energy curve preset",
    )
    p_set_design.add_argument("--start-track", default=None, help="Optional starting track_id")
    p_set_design.add_argument("--duration-min", type=float, default=None, help="Optional target duration in minutes")
    p_set_design.add_argument("--overlap-sec", type=float, default=16.0, help="Default transition overlap in seconds")
    p_set_design.add_argument("--save-set", default=None, help="Save designed set to .djset.json path")
    p_set_design.add_argument("--export-m3u8", default=None, help="Export ordered M3U8 playlist")
    p_set_design.add_argument("--export-sheet-md", default=None, help="Export printable Markdown set sheet")
    p_set_design.add_argument("--export-sheet-html", default=None, help="Export printable HTML set sheet")
    p_set_design.add_argument("--to", action="append", default=None, help="Export set to DJ format (FORMAT=PATH or FORMAT)")
    p_set_design.add_argument("--out-dir", default=None, help="Base output directory when target path is omitted")
    p_set_design.add_argument("--playlist-name", default=None, help="Custom playlist name when writing to DJ apps")
    p_set_design.add_argument("--folder", default=None, help="Optional folder path inside target DJ apps")
    p_set_design.add_argument("--overwrite-playlist", action="store_true", help="Overwrite existing playlist name instead of appending (2)")
    p_set_design.add_argument("--no-merge", action="store_true", help="Overwrite target library instead of incremental merge")
    p_set_design.add_argument("--no-mix-cues", action="store_true", help="Do not embed Mix-In / Mix-Out memory cues")
    p_set_design.add_argument("--key-format", default="camelot", choices=["camelot", "open_key", "musical", "keep"])
    p_set_design.add_argument("--no-backup", action="store_true")
    p_set_design.add_argument("--backup-dir", default=None)
    p_set_design.add_argument("--dry-run", action="store_true")
    p_set_design.add_argument("--json", action="store_true")
    p_set_design.set_defaults(func=_cmd_set_design)

    p_set_write = set_sub.add_parser("write", help="Write a saved .djset.json as a new playlist into DJ app libraries")
    p_set_write.add_argument("set_file", help="Path to .djset.json file")
    p_set_write.add_argument("--demo", action="store_true", help="Resolve tracks from built-in 12-track demo library")
    p_set_write.add_argument("--from", dest="source_format", default=None, help="Source format ID")
    p_set_write.add_argument("--source", default=None, help="Source library path")
    p_set_write.add_argument("--to", action="append", default=None, help="Target DJ library FORMAT=PATH or FORMAT")
    p_set_write.add_argument("--out-dir", default=None, help="Base output directory when target path is omitted")
    p_set_write.add_argument("--all-detected", action="store_true", help="Write to all detected writable local DJ libraries")
    p_set_write.add_argument("--playlist-name", default=None, help="New playlist name (default: set name)")
    p_set_write.add_argument("--folder", default=None, help="Optional parent folder path inside DJ apps (e.g. DJCU2 Sets)")
    p_set_write.add_argument("--overwrite-playlist", action="store_true", help="Reuse exact playlist name instead of ensuring unique name")
    p_set_write.add_argument("--no-merge", action="store_true", help="Overwrite target library instead of incremental merge")
    p_set_write.add_argument("--no-mix-cues", action="store_true", help="Do not embed Mix-In / Mix-Out memory cues")
    p_set_write.add_argument("--key-format", default="camelot", choices=["camelot", "open_key", "musical", "keep"])
    p_set_write.add_argument("--no-backup", action="store_true")
    p_set_write.add_argument("--backup-dir", default=None)
    p_set_write.add_argument("--dry-run", action="store_true")
    p_set_write.add_argument("--json", action="store_true")
    p_set_write.set_defaults(func=_cmd_set_write)

    p_update = sub.add_parser(
        "update",
        help="Check for DJCU2-Win updates or configure automatic update checks",
    )
    p_update.add_argument(
        "--prerelease",
        action="store_true",
        help="Include pre-release versions (alpha / beta / rc)",
    )
    p_update.add_argument("--repo", default=None, help="Override GitHub owner/repo slug")
    p_update.add_argument("--manifest-url", default=None, help="Override custom JSON update manifest URL")
    p_update.add_argument(
        "--download",
        nargs="?",
        const=".",
        default=None,
        help="Download preferred Windows release asset to directory (default: current directory)",
    )
    p_update.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip SHA-256 verification when downloading release assets",
    )
    p_update.add_argument(
        "--auto-check",
        choices=["on", "off"],
        default=None,
        help="Enable or disable automatic startup update checks and exit",
    )
    p_update.add_argument(
        "--settings-path",
        default=None,
        help="Optional override path for update_settings.json",
    )
    p_update.add_argument("--json", action="store_true")
    p_update.set_defaults(func=_cmd_update)

    p_mashup = sub.add_parser(
        "mashup",
        help="Find compatible two-track mashup pairings (harmonic, natural vinyl pitch, key-shift, vocal+instrumental)",
    )
    p_mashup.add_argument("--demo", action="store_true", help="Use built-in 12-track demo library")
    p_mashup.add_argument("--from", dest="source_format", default=None, help="Source format ID")
    p_mashup.add_argument("--source", default=None, help="Source file or directory path")
    p_mashup.add_argument("--playlist", default=None, help="Optional playlist path or name to scope search")
    p_mashup.add_argument("--seed", default=None, help="Optional seed track_id (Deck A)")
    p_mashup.add_argument("--min-score", type=float, default=65.0, help="Minimum overall score (default: 65.0)")
    p_mashup.add_argument("--max-bpm-pct", type=float, default=8.0, help="Maximum BPM shift percent (default: 8.0)")
    p_mashup.add_argument(
        "--max-transpose",
        type=int,
        default=2,
        choices=[0, 1, 2],
        help="Maximum key-locked semitone transpose (default: 2)",
    )
    p_mashup.add_argument("--no-half-double", action="store_true", help="Disable half-time / double-time BPM locks")
    p_mashup.add_argument(
        "--role",
        default="all",
        choices=["all", "vocal_inst", "acapella", "instrumental"],
        help="Filter by track role pairing (default: all)",
    )
    p_mashup.add_argument("--limit", type=int, default=60, help="Maximum number of results (default: 60)")
    p_mashup.add_argument("--export-md", default=None, help="Write Markdown report to file path")
    p_mashup.add_argument("--export-csv", default=None, help="Write CSV report to file path")
    p_mashup.add_argument("--json", action="store_true", help="Output JSON to stdout")
    p_mashup.set_defaults(func=_cmd_mashup)

    p_transitions = sub.add_parser(
        "transitions",
        help="Find ranked Mixed In Key-style Deck A -> Deck B transitions with mix blueprints",
    )
    p_transitions.add_argument("--demo", action="store_true", help="Use built-in 12-track demo library")
    p_transitions.add_argument("--from", dest="source_format", default=None, help="Source format ID")
    p_transitions.add_argument("--source", default=None, help="Source file or directory path")
    p_transitions.add_argument("--playlist", default=None, help="Optional playlist path or name to scope search")
    p_transitions.add_argument("--seed", default=None, help="Optional seed track_id (Deck A)")
    p_transitions.add_argument(
        "--technique",
        default=None,
        choices=[t.value for t in TransitionTechnique],
        help="Filter by specific Mixed In Key transition technique",
    )
    p_transitions.add_argument(
        "--energy",
        default="any",
        choices=["any", "build", "cooldown", "peak"],
        help="Filter by energy direction (default: any)",
    )
    p_transitions.add_argument("--min-score", type=float, default=70.0, help="Minimum overall score (default: 70.0)")
    p_transitions.add_argument("--max-bpm-pct", type=float, default=8.0, help="Maximum BPM delta percent (default: 8.0)")
    p_transitions.add_argument("--no-half-double", action="store_true", help="Disable half-time / double-time bridges")
    p_transitions.add_argument("--limit", type=int, default=60, help="Maximum number of results (default: 60)")
    p_transitions.add_argument("--export-md", default=None, help="Write Markdown report to file path")
    p_transitions.add_argument("--export-csv", default=None, help="Write CSV report to file path")
    p_transitions.add_argument("--json", action="store_true", help="Output JSON to stdout")
    p_transitions.set_defaults(func=_cmd_transitions)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        return _cmd_gui(args)
    if args.command == "usb" and not getattr(args, "usb_command", None):
        parser.parse_args(["usb", "--help"])
        return 2
    if args.command == "set" and not getattr(args, "set_command", None):
        p_set = getattr(parser, "_set_subparser", None)
        if p_set is not None:
            p_set.print_help()
        return 2
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
